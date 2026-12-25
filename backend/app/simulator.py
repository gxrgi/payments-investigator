"""Plays the shop, the processor and the bank, including their mistakes."""
import random
import uuid
from datetime import datetime, timedelta

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from . import config, faults
from .matching import contract_fee, foreign_card_fee
from .stream import (CAPTURED, ORDER_PLACED, PAYOUT_HELD, PAYOUT_SENT, REFUNDED, SETTLED,
                     UNMATCHED_CREDIT, publish)


def new_ref(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def mistype(ref: str) -> str:
    """Swap two neighbouring characters, the way a person would."""
    spots = [i for i in range(4, len(ref) - 1) if ref[i] != ref[i + 1]]
    if not spots:
        return ref[:-1]
    i = random.choice(spots)
    return ref[:i] + ref[i + 1] + ref[i] + ref[i + 2:]


def plan(order_id: str, amount: int, cause: str | None = None, late: bool = False,
         clue_hidden: bool = False) -> list[tuple[float, str, str, dict]]:
    """Everything the three parties will report: (seconds from now, type, order_id, data).

    With clue_hidden, the record that would settle the cause was never written.
    """
    fee = contract_fee(amount)
    country = "US"
    if cause == faults.FEE_OVERCHARGED:
        fee += random.randint(50, 400)
    elif cause == faults.FOREIGN_CARD:
        fee, country = foreign_card_fee(amount), random.choice(["CA", "DE", "GB", "IN", "JP"])

    checkouts = [new_ref("chk")]
    if cause == faults.CHARGE_RETRIED:
        checkouts *= 2
    elif cause == faults.SECOND_PURCHASE:
        checkouts.append(new_ref("chk"))

    out = [(0.0, ORDER_PLACED, order_id, {"amount_cents": amount})]
    charged_at = 0.6
    for checkout in checkouts:
        charge = {"amount_cents": amount, "fee_cents": fee, "ref": new_ref("ch"),
                  "checkout": checkout, "card_country": country}
        if clue_hidden and faults.SYMPTOM_OF[cause] == faults.DUPLICATE_CHARGE:
            del charge["checkout"]
        if clue_hidden and faults.SYMPTOM_OF[cause] == faults.WRONG_FEE:
            del charge["card_country"]
        out.append((charged_at, CAPTURED, order_id, charge))
        out += _payout(order_id, amount - fee, charged_at, cause, late, clue_hidden)
        charged_at += random.uniform(0.8, 2.5)
    return out


def _payout(order_id: str, net: int, charged_at: float, cause: str | None, late: bool,
            clue_hidden: bool) -> list[tuple[float, str, str, dict]]:
    window = config.SETTLEMENT_WINDOW.total_seconds()
    arrives = charged_at + (window + random.uniform(3, 8) if late else random.uniform(1.5, 5))
    sent_at = arrives - 0.5
    ref = new_ref("po")
    sent = (sent_at, PAYOUT_SENT, order_id, {"amount_cents": net, "ref": ref})
    held = (charged_at + 0.4, PAYOUT_HELD, order_id, {"reason": "Routine review"})

    if cause == faults.PAYOUT_HELD:
        return [] if clue_hidden else [held]
    if cause == faults.PAYOUT_LOST:
        return [] if clue_hidden else [sent]
    if cause == faults.PAYOUT_MISDIRECTED:
        # Without the bank's record this looks the same as a lost payout.
        credit = (arrives, UNMATCHED_CREDIT, mistype(order_id), {"amount_cents": net, "ref": ref})
        return [sent] if clue_hidden else [sent, credit]

    received = net
    extra = []
    if cause == faults.UNREPORTED_REFUND:
        refund = random.randint(net // 10, net // 2)
        received -= refund
        sent[3]["amount_cents"] = received
        if not clue_hidden:
            extra = [(charged_at + 0.5, REFUNDED, order_id,
                      {"amount_cents": refund, "ref": new_ref("re")})]
    elif cause == faults.BANK_FEE:
        received -= random.randint(100, 500)
        if clue_hidden:
            sent = None
    elif cause is None and random.random() < config.RELEASED_HOLD_RATE:
        extra = [held]  # Held, then released: a hold alone does not prove a problem.
    return extra + ([sent] if sent else []) + [
        (arrives, SETTLED, order_id, {"amount_cents": received, "ref": ref})]


async def create_payment(conn: AsyncConnection, now: datetime, cause: str | None = None,
                         by_visitor: bool = False, late: bool = False,
                         clue_hidden: bool = False) -> str:
    """Schedule everything the three parties will report about one new payment."""
    if cause is not None and cause not in faults.CAUSES:
        raise ValueError(f"unknown cause {cause}")
    order_id = new_ref("ord")
    timeline = plan(order_id, random.randint(800, 25_000), cause, late, clue_hidden)
    async with conn.transaction():
        if cause:
            await conn.execute(
                """INSERT INTO injected_faults
                     (order_id, kind, symptom, clue_hidden, by_visitor, injected_at)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (order_id, cause, faults.SYMPTOM_OF[cause], clue_hidden, by_visitor, now))
        await _schedule(conn, now, timeline)
    return order_id


async def _schedule(conn: AsyncConnection, now: datetime,
                    timeline: list[tuple[float, str, str, dict]]) -> None:
    async with conn.cursor() as cur:
        await cur.executemany(
            """INSERT INTO scheduled_events (event_id, type, order_id, payload, due_at)
               VALUES (%s, %s, %s, %s, %s)""",
            [(new_ref("evt"), type_, order_id, Jsonb(data), now + timedelta(seconds=after))
             for after, type_, order_id, data in timeline])


async def processor_sends_payout(conn: AsyncConnection, now: datetime, order_id: str) -> None:
    """The processor's answer when we ask about a missing payout: the money, soon after."""
    cur = await conn.execute(
        "SELECT 1 FROM scheduled_events WHERE order_id = %s AND type = %s", (order_id, SETTLED))
    if await cur.fetchone():
        return  # The first payout is still on its way, and sending another would pay twice.
    cur = await conn.execute("SELECT captures FROM payments WHERE order_id = %s", (order_id,))
    charge = (await cur.fetchone())["captures"][0]
    payout = {"amount_cents": charge["amount_cents"] - charge["fee_cents"], "ref": new_ref("po")}
    await _schedule(conn, now, [(2.0, PAYOUT_SENT, order_id, payout),
                                (2.5, SETTLED, order_id, payout)])


def hide_clue() -> bool:
    return random.random() < config.HIDDEN_CLUE_RATE


async def background_traffic(conn: AsyncConnection, now: datetime) -> None:
    expected = config.PAYMENTS_PER_SECOND * config.TICK_SECONDS
    count = int(expected) + (random.random() < expected % 1)
    for _ in range(count):
        roll = random.random()
        cause = random.choice(faults.CAUSES) if roll < config.BACKGROUND_FAULT_RATE else None
        late = cause is None and roll > 1 - config.LATE_SETTLEMENT_RATE
        await create_payment(conn, now, cause, late=late,
                             clue_hidden=cause is not None and hide_clue())
    if random.random() < config.UNRELATED_CREDITS_PER_SECOND * config.TICK_SECONDS:
        # Money that has nothing to do with our orders, so not every stray credit is a clue.
        await _schedule(conn, now, [(0.0, UNMATCHED_CREDIT, new_ref("inv"), {
            "amount_cents": random.randint(800, 25_000), "ref": new_ref("po")})])


async def emit_due(conn: AsyncConnection, now: datetime) -> int:
    """Move events whose time has come into the stream, in one transaction."""
    async with conn.transaction():
        cur = await conn.execute(
            """DELETE FROM scheduled_events WHERE due_at <= %s
               RETURNING event_id, type, order_id, payload, due_at""", (now,))
        due = sorted(await cur.fetchall(), key=lambda e: e["due_at"])
        for e in due:
            await publish(conn, e["event_id"], e["type"], e["order_id"], e["payload"], e["due_at"])
    return len(due)
