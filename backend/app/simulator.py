"""Plays the shop, the processor and the bank, including their mistakes."""
import random
import uuid
from datetime import datetime, timedelta

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from . import config
from .matching import DUPLICATE_CHARGE, MISSING_SETTLEMENT, WRONG_FEE, contract_fee
from .stream import CAPTURED, ORDER_PLACED, SETTLED, publish

FAULTS = (DUPLICATE_CHARGE, MISSING_SETTLEMENT, WRONG_FEE)


def new_ref(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


async def create_payment(conn: AsyncConnection, now: datetime, fault: str | None = None,
                         by_visitor: bool = False, late: bool = False) -> str:
    """Schedule everything the three parties will report about one new payment."""
    if fault is not None and fault not in FAULTS:
        raise ValueError(f"unknown fault {fault}")
    order_id = new_ref("ord")
    amount = random.randint(800, 25_000)
    fee = contract_fee(amount)
    if fault == WRONG_FEE:
        fee += random.randint(50, 400)

    timeline = [(0.0, ORDER_PLACED, {"amount_cents": amount})]
    charges = 2 if fault == DUPLICATE_CHARGE else 1
    for i in range(charges):
        charged_at = 0.6 + i * 0.8
        timeline.append((charged_at, CAPTURED,
                         {"amount_cents": amount, "fee_cents": fee, "ref": new_ref("ch")}))
        if fault != MISSING_SETTLEMENT:
            window = config.SETTLEMENT_WINDOW.total_seconds()
            delay = window + random.uniform(3, 8) if late else random.uniform(1.5, 5)
            timeline.append((charged_at + delay, SETTLED,
                             {"amount_cents": amount - fee, "ref": new_ref("po")}))

    async with conn.transaction():
        if fault:
            await conn.execute(
                """INSERT INTO injected_faults (order_id, kind, by_visitor, injected_at)
                   VALUES (%s, %s, %s, %s)""", (order_id, fault, by_visitor, now))
        async with conn.cursor() as cur:
            await cur.executemany(
                """INSERT INTO scheduled_events (event_id, type, order_id, payload, due_at)
                   VALUES (%s, %s, %s, %s, %s)""",
                [(new_ref("evt"), type_, order_id, Jsonb(data), now + timedelta(seconds=after))
                 for after, type_, data in timeline])
    return order_id


async def background_traffic(conn: AsyncConnection, now: datetime) -> None:
    expected = config.PAYMENTS_PER_SECOND * config.TICK_SECONDS
    count = int(expected) + (random.random() < expected % 1)
    for _ in range(count):
        roll = random.random()
        fault = random.choice(FAULTS) if roll < config.BACKGROUND_FAULT_RATE else None
        late = fault is None and roll > 1 - config.LATE_SETTLEMENT_RATE
        await create_payment(conn, now, fault, late=late)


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
