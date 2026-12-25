"""How each cause is fixed, and the proof we insist on first.

The AI only names a cause. Whether the records prove it, and every amount, is worked out
here by ordinary code. A person still has to approve the result.
"""
from dataclasses import dataclass, field
from datetime import datetime

from psycopg import AsyncConnection

from . import config, faults
from .matching import contract_fee, foreign_card_fee, usd
from .ranker import looks_like
from .stream_types import PAYOUT_HELD, PAYOUT_SENT, REFUNDED, UNMATCHED_CREDIT


class NotProven(Exception):
    """The records don't back this cause up. The message says why."""


@dataclass(frozen=True)
class Fix:
    do: str                        # what the person approves
    done: str                      # how the case reads once it closes
    lines: dict[str, int] = field(default_factory=dict)  # ledger postings
    credit: str | None = None      # a stray bank credit that is this order's payout
    ask_processor: bool = False    # the case closes only when the payout arrives


@dataclass(frozen=True)
class Case:
    captures: list[dict]
    settlements: list[dict]
    refunded: int                  # cents, from the processor's own records
    sent: list[dict]               # payouts the processor says it sent
    travelling: bool               # the last of them was sent only a moment ago
    held: bool
    credits: list[dict]            # unclaimed bank credits for exactly the missing amount
    order_id: str
    overdue: float                 # seconds since the payout was due


async def load(conn: AsyncConnection, order_id: str, now: datetime) -> Case:
    payment = await (await conn.execute(
        "SELECT * FROM payments WHERE order_id = %s", (order_id,))).fetchone()
    records = await (await conn.execute(
        "SELECT type, detail, occurred_at FROM records WHERE reference = %s AND type <> %s",
        (order_id, UNMATCHED_CREDIT))).fetchall()
    first = payment["captures"][0]
    credits = await (await conn.execute(
        """SELECT event_id, reference, detail->>'ref' AS ref FROM records
           WHERE type = %s AND amount_cents = %s AND claimed_by IS NULL ORDER BY occurred_at""",
        (UNMATCHED_CREDIT, first["amount_cents"] - first["fee_cents"]))).fetchall()
    return Case(
        captures=payment["captures"], settlements=payment["settlements"],
        refunded=sum(r["detail"]["amount_cents"] for r in records if r["type"] == REFUNDED),
        sent=[r["detail"] for r in records if r["type"] == PAYOUT_SENT],
        travelling=any(r["type"] == PAYOUT_SENT
                       and now - r["occurred_at"] <= config.PAYOUT_TRAVELS_FOR for r in records),
        held=any(r["type"] == PAYOUT_HELD for r in records),
        credits=credits, order_id=order_id,
        overdue=(now - payment["settle_by"]).total_seconds())


def plan(case: Case, cause: str) -> Fix | None:
    """The fix for this cause, or None if there is nothing to do but wait."""
    if case.settlements and cause in _NEVER_ARRIVED:
        raise NotProven("The bank has received this payout.")
    fix = _PLANS[cause](case)
    if fix and sum(fix.lines.values()) != 0:
        raise AssertionError(f"the fix for {cause} does not balance")
    return fix


def _second_charge(case: Case) -> tuple[int, bool]:
    checkouts = {c.get("checkout") for c in case.captures}
    if None in checkouts:
        raise NotProven("The checkout behind each charge was not recorded, so a retry and a "
                        "second purchase look the same.")
    return sum(c["amount_cents"] for c in case.captures[1:]), len(checkouts) == 1


def _charge_retried(case: Case) -> Fix:
    extra, one_checkout = _second_charge(case)
    if not one_checkout:
        raise NotProven("The charges came from different checkouts, so this was not a retry.")
    return Fix(f"Refund {usd(extra)} to the customer", f"Refunded {usd(extra)} to the customer",
               {"suspense": extra, "bank_cash": -extra})


def _second_purchase(case: Case) -> Fix:
    extra, one_checkout = _second_charge(case)
    if one_checkout:
        raise NotProven("Every charge came from the same checkout, so the customer bought once.")
    return Fix(f"Add the order the shop lost, and count its {usd(extra)} as a sale",
               f"Lost order added, {usd(extra)} counted as a sale",
               {"suspense": extra, "sales": -extra})


def _fee(case: Case) -> tuple[int, int, int, str | None]:
    charge = case.captures[0]
    amount = charge["amount_cents"]
    return (charge["fee_cents"], contract_fee(amount), foreign_card_fee(amount),
            charge.get("card_country"))


def _fee_overcharged(case: Case) -> Fix:
    fee, standard, foreign, country = _fee(case)
    if country is None and fee == foreign:
        raise NotProven("This is exactly the agreed fee for a foreign card, and the card's "
                        "country was not recorded.")
    # With no country on record, the standard fee applies until the processor shows otherwise.
    agreed = standard if country in (None, "US") else foreign
    if fee <= agreed:
        raise NotProven(f"The agreement allows {usd(agreed)} for this card, so {usd(fee)} is "
                        "not too much.")
    return Fix(f"Claim {usd(fee - agreed)} back from the processor",
               f"Claimed {usd(fee - agreed)} back from the processor",
               {"processor_receivable": fee - agreed, "fee_expense": agreed - fee})


def _foreign_card(case: Case) -> Fix:
    fee, _, foreign, country = _fee(case)
    if country == "US":
        raise NotProven("The card was issued in the US, so the foreign-card fee does not apply.")
    if fee != foreign:
        raise NotProven(f"The agreed fee for a foreign card is {usd(foreign)}, not {usd(fee)}.")
    return Fix("Accept the fee, because the agreement allows it", "Fee accepted as agreed")


def _payout_late(case: Case) -> None:
    if case.settlements:
        return None
    if case.overdue > config.LATE_PAYOUTS_ARRIVE_WITHIN.total_seconds():
        raise NotProven("Payouts that are only late have always arrived by now.")
    if case.sent and not case.travelling:
        raise NotProven("This payout was sent, and had enough time to reach the bank.")
    if case.held and not case.sent:
        raise NotProven("The processor recorded holding this payout.")
    return None  # The case closes itself when the money arrives.


def _payout_held(case: Case) -> Fix:
    if not case.held:
        raise NotProven("The processor has no record of holding this payout.")
    if case.sent:
        raise NotProven("The processor recorded sending this payout, so it is not being held.")
    return Fix("Send the processor what it needs to release the payout",
               "Payout released by the processor", ask_processor=True)


def _stray_payout(case: Case) -> dict | None:
    """A bank credit for the exact amount that carries this payout's id or a near-miss of
    this order's reference."""
    if not case.sent:
        raise NotProven("The processor has no record of sending this payout.")
    ids = {p["ref"] for p in case.sent}
    return next((c for c in case.credits
                 if c["ref"] in ids or looks_like(case.order_id, c["reference"])), None)


def _payout_misdirected(case: Case) -> Fix:
    credit = _stray_payout(case)
    if credit is None:
        raise NotProven("The bank has no unclaimed credit that fits this payout.")
    amount = case.captures[0]["amount_cents"] - case.captures[0]["fee_cents"]
    return Fix(f"Match the bank's stray {usd(amount)} credit to this order",
               "Payout found under a mistyped reference",
               {"suspense": amount, "processor_receivable": -amount}, credit=credit["event_id"])


def _payout_lost(case: Case) -> Fix:
    if _stray_payout(case):
        raise NotProven("The bank holds a stray credit that fits this payout, so it did arrive.")
    if case.travelling:
        raise NotProven("This payout was sent only a moment ago, so it may still arrive.")
    return Fix("Ask the processor to trace the payout and send it again",
               "Payout sent again by the processor", ask_processor=True)


def _shortfall(case: Case) -> tuple[int, int]:
    first = case.captures[0]
    received = sum(s["amount_cents"] for s in case.settlements)
    short = first["amount_cents"] - first["fee_cents"] - received
    if short <= 0:
        raise NotProven("The bank did not receive less than expected.")
    return short, received


def _unreported_refund(case: Case) -> Fix:
    short, _ = _shortfall(case)
    if case.refunded != short:
        raise NotProven(f"The processor has no record of refunding {usd(short)}.")
    return Fix(f"Record the {usd(short)} refund", f"Refund of {usd(short)} recorded",
               {"sales": short, "processor_receivable": -short})


def _bank_fee(case: Case) -> Fix:
    short, received = _shortfall(case)
    if case.refunded:
        raise NotProven("The processor recorded a refund, which explains the smaller payout.")
    if not case.sent:
        raise NotProven("The processor's record of what it sent is missing, so we can't tell "
                        "who kept the difference.")
    if sum(p["amount_cents"] for p in case.sent) != received + short:
        raise NotProven("The bank received what the processor sent, so the bank kept nothing.")
    return Fix(f"Record the bank's {usd(short)} fee as a cost", f"Bank fee of {usd(short)} recorded",
               {"fee_expense": short, "processor_receivable": -short})


_NEVER_ARRIVED = (faults.PAYOUT_LOST, faults.PAYOUT_MISDIRECTED, faults.PAYOUT_HELD)
_PLANS = {
    faults.CHARGE_RETRIED: _charge_retried,
    faults.SECOND_PURCHASE: _second_purchase,
    faults.FEE_OVERCHARGED: _fee_overcharged,
    faults.FOREIGN_CARD: _foreign_card,
    faults.PAYOUT_LATE: _payout_late,
    faults.PAYOUT_HELD: _payout_held,
    faults.PAYOUT_LOST: _payout_lost,
    faults.PAYOUT_MISDIRECTED: _payout_misdirected,
    faults.UNREPORTED_REFUND: _unreported_refund,
    faults.BANK_FEE: _bank_fee,
}
