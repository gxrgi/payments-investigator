"""Decides whether the shop, processor and bank agree about one payment.

This is a pure function: no database and no clock. Arrival order cannot matter,
because it only looks at what has been reported so far.
"""
from dataclasses import dataclass, field
from datetime import datetime

DUPLICATE_CHARGE = "duplicate_charge"
WRONG_FEE = "wrong_fee"
WRONG_AMOUNT = "wrong_amount"
MISSING_SETTLEMENT = "missing_settlement"
SETTLEMENT_MISMATCH = "settlement_mismatch"


def contract_fee(amount_cents: int) -> int:
    """2.9% + $0.30, rounded half up, in whole cents."""
    return (amount_cents * 29 + 500) // 1000 + 30


def foreign_card_fee(amount_cents: int) -> int:
    """The contract adds 1.5% for cards issued abroad: 4.4% + $0.30."""
    return (amount_cents * 44 + 500) // 1000 + 30


@dataclass(frozen=True)
class Payment:
    order_cents: int | None
    captures: list[dict]       # {"amount_cents", "fee_cents", "ref"}
    settlements: list[dict]    # {"amount_cents", "ref"}
    settle_by: datetime | None


@dataclass(frozen=True)
class Verdict:
    status: str                # pending | matched | exception
    kind: str | None = None
    impact_cents: int = 0
    evidence: list[str] = field(default_factory=list)


def usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def evaluate(p: Payment, now: datetime) -> Verdict:
    if p.order_cents is None or not p.captures:
        return Verdict("pending")

    if len(p.captures) > 1:
        extra = sum(c["amount_cents"] for c in p.captures[1:])
        return Verdict("exception", DUPLICATE_CHARGE, extra, [
            f"Shop: one order for {usd(p.order_cents)}",
            f"Processor: {len(p.captures)} charges ("
            + ", ".join(c["ref"] for c in p.captures) + ")",
            f"Charged beyond the order: {usd(extra)}",
        ])

    capture = p.captures[0]
    if capture["amount_cents"] != p.order_cents:
        diff = capture["amount_cents"] - p.order_cents
        return Verdict("exception", WRONG_AMOUNT, abs(diff), [
            f"Shop: order for {usd(p.order_cents)}",
            f"Processor: charged {usd(capture['amount_cents'])}",
            f"{'Overcharged' if diff > 0 else 'Undercharged'} by {usd(abs(diff))}",
        ])

    expected_fee = contract_fee(capture["amount_cents"])
    if capture["fee_cents"] != expected_fee:
        diff = capture["fee_cents"] - expected_fee
        return Verdict("exception", WRONG_FEE, abs(diff), [
            f"Contract: standard fee is {usd(expected_fee)}",
            f"Processor: took {usd(capture['fee_cents'])}",
            f"That is {usd(abs(diff))} {'more' if diff > 0 else 'less'} than standard",
        ])

    expected_payout = capture["amount_cents"] - capture["fee_cents"]
    if not p.settlements:
        if p.settle_by is not None and now > p.settle_by:
            return Verdict("exception", MISSING_SETTLEMENT, expected_payout, [
                f"Processor: charged {usd(capture['amount_cents'])}",
                f"Bank: no payout received, expected {usd(expected_payout)}",
                "The settlement window has passed",
            ])
        return Verdict("pending")

    received = sum(s["amount_cents"] for s in p.settlements)
    if received != expected_payout:
        return Verdict("exception", SETTLEMENT_MISMATCH, abs(received - expected_payout), [
            f"Processor: payout should be {usd(expected_payout)}",
            f"Bank: received {usd(received)}",
        ])
    return Verdict("matched")
