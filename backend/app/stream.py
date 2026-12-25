"""The event stream: publish in order, consume each event's effects exactly once."""
from datetime import datetime

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from . import config, ranker
from .matching import MISSING_SETTLEMENT, Payment, evaluate
from .stream_types import (CAPTURED, FIX_APPROVED, ORDER_PLACED, PAYOUT_HELD, PAYOUT_SENT, RECORDS,
                           REFUNDED, SETTLED, UNMATCHED_CREDIT)

__all__ = ["CAPTURED", "ORDER_PLACED", "PAYOUT_HELD", "PAYOUT_SENT", "RECORDS", "REFUNDED",
           "SETTLED", "UNMATCHED_CREDIT", "check_deadlines", "consume", "publish", "reconcile"]

CONSUMER = "reconciler"
ARRIVED_LATE = "Payout arrived late"
_PUBLISH_LOCK = 7301


async def publish(conn: AsyncConnection, event_id: str, type_: str, order_id: str,
                  payload: dict, occurred_at: datetime) -> bool:
    """Returns False if this event was already in the stream."""
    # Sequence numbers are handed out before commit, so two concurrent publishers
    # could commit out of order and a reader would skip the slower one. Publishing
    # one transaction at a time closes that gap.
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_PUBLISH_LOCK,))
    cur = await conn.execute(
        """INSERT INTO events (event_id, type, order_id, payload, occurred_at)
           VALUES (%s, %s, %s, %s, %s) ON CONFLICT (event_id) DO NOTHING""",
        (event_id, type_, order_id, Jsonb(payload), occurred_at))
    return cur.rowcount == 1


async def consume(conn: AsyncConnection, now: datetime, limit: int = 200) -> int:
    """Apply the next batch. The effects and our position commit together, so a
    crash means the batch is retried from a clean state, never half-applied."""
    async with conn.transaction():
        await conn.execute(
            "INSERT INTO consumer_offsets (consumer) VALUES (%s) ON CONFLICT DO NOTHING",
            (CONSUMER,))
        # Locking the row means only one consumer can work at a time.
        cur = await conn.execute(
            "SELECT last_seq FROM consumer_offsets WHERE consumer = %s FOR UPDATE", (CONSUMER,))
        last_seq = (await cur.fetchone())["last_seq"]
        cur = await conn.execute(
            "SELECT * FROM events WHERE seq > %s ORDER BY seq LIMIT %s", (last_seq, limit))
        events = await cur.fetchall()
        for event in events:
            if event["type"] in RECORDS:
                await _keep_record(conn, event)
                continue
            if event["type"] == FIX_APPROVED:
                await _apply_fix(conn, event, now)
                continue
            await _apply(conn, event)
            # Judge at the time the event happened. After a pause, a payout may still be
            # queued behind this event, so today's clock would wrongly call it missing.
            await reconcile(conn, event["order_id"], event["occurred_at"], now)
        if events:
            await conn.execute(
                "UPDATE consumer_offsets SET last_seq = %s WHERE consumer = %s",
                (events[-1]["seq"], CONSUMER))
    return len(events)


async def _keep_record(conn: AsyncConnection, event: dict) -> None:
    await conn.execute(
        """INSERT INTO records (event_id, type, reference, amount_cents, detail, occurred_at)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (event["event_id"], event["type"], event["order_id"],
         event["payload"].get("amount_cents"), Jsonb(event["payload"]), event["occurred_at"]))
    if event["type"] == UNMATCHED_CREDIT:
        # The money is in our account, so the books must show it before we know why.
        amount = event["payload"]["amount_cents"]
        await _post(conn, event, "Bank credit with unknown reference",
                    {"bank_cash": amount, "suspense": -amount})


async def _apply(conn: AsyncConnection, event: dict) -> None:
    order_id, data, at = event["order_id"], event["payload"], event["occurred_at"]
    await conn.execute(
        "INSERT INTO payments (order_id, first_seen_at) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (order_id, at))

    if event["type"] == ORDER_PLACED:
        await conn.execute("UPDATE payments SET order_cents = %s, source = %s WHERE order_id = %s",
                           (data["amount_cents"], data.get("source", "simulated"), order_id))

    elif event["type"] == CAPTURED:
        cur = await conn.execute(
            """UPDATE payments SET captures = captures || %s,
                      settle_by = COALESCE(settle_by, %s)
               WHERE order_id = %s RETURNING jsonb_array_length(captures) AS n""",
            (Jsonb([data]), at + config.SETTLEMENT_WINDOW, order_id))
        first = (await cur.fetchone())["n"] == 1
        amount, fee = data["amount_cents"], data["fee_cents"]
        await _post(conn, event, "Card charged" if first else "Unexplained extra charge", {
            "processor_receivable": amount - fee,
            "fee_expense": fee,
            "sales" if first else "suspense": -amount,
        })

    elif event["type"] == SETTLED:
        await conn.execute(
            "UPDATE payments SET settlements = settlements || %s WHERE order_id = %s",
            (Jsonb([data]), order_id))
        await _post(conn, event, "Payout received", {
            "bank_cash": data["amount_cents"],
            "processor_receivable": -data["amount_cents"],
        })

    else:
        raise ValueError(f"unknown event type {event['type']}")


async def _apply_fix(conn: AsyncConnection, event: dict, now: datetime) -> None:
    order_id, fix = event["order_id"], event["payload"]
    if fix["lines"]:
        await _post(conn, event, fix["done"], fix["lines"])
    # When we only asked the processor, the case stays open until the payout arrives.
    await conn.execute(
        """UPDATE exceptions SET resolution = %s, resolved_at = %s
           WHERE order_id = %s AND resolved_at IS NULL""",
        (fix["done"], None if fix["ask_processor"] else now, order_id))
    if fix["credit"]:
        # The stray credit was this order's payout, so now all three parties agree.
        await conn.execute(
            """UPDATE payments SET settlements = settlements || r.detail FROM records r
               WHERE payments.order_id = %s AND r.event_id = %s""", (order_id, fix["credit"]))
        await reconcile(conn, order_id, event["occurred_at"], now)


async def _post(conn: AsyncConnection, event: dict, description: str,
                lines: dict[str, int]) -> None:
    cur = await conn.execute(
        """INSERT INTO journal_entries (event_id, order_id, description)
           VALUES (%s, %s, %s) RETURNING id""",
        (event["event_id"], event["order_id"], description))
    entry_id = (await cur.fetchone())["id"]
    async with conn.cursor() as c:
        await c.executemany(
            "INSERT INTO postings (entry_id, account, amount_cents) VALUES (%s, %s, %s)",
            [(entry_id, account, cents) for account, cents in lines.items() if cents])


async def reconcile(conn: AsyncConnection, order_id: str, judged_at: datetime,
                    now: datetime) -> None:
    """Re-judge one payment and open, update or close its exception."""
    cur = await conn.execute(
        "SELECT * FROM payments WHERE order_id = %s FOR UPDATE", (order_id,))
    row = await cur.fetchone()
    verdict = evaluate(Payment(row["order_cents"], row["captures"], row["settlements"],
                               row["settle_by"]), judged_at)
    await conn.execute("UPDATE payments SET status = %s WHERE order_id = %s",
                       (verdict.status, order_id))
    if verdict.status == "exception":
        ranking = await ranker.investigate(conn, verdict.kind, row, now)
        await conn.execute(
            """INSERT INTO exceptions
                 (order_id, kind, impact_cents, evidence, opened_at, ranking)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (order_id) DO UPDATE SET kind = EXCLUDED.kind,
                   impact_cents = EXCLUDED.impact_cents, evidence = EXCLUDED.evidence,
                   ranking = EXCLUDED.ranking,
                   -- A closed case that goes wrong in a new way opens again.
                   resolved_at = CASE WHEN exceptions.kind = EXCLUDED.kind
                                      THEN exceptions.resolved_at END,
                   resolution = CASE WHEN exceptions.kind = EXCLUDED.kind
                                     THEN exceptions.resolution END""",
            (order_id, verdict.kind, verdict.impact_cents, Jsonb(verdict.evidence), now,
             Jsonb(ranking) if ranking else None))
    elif verdict.status == "matched":
        await conn.execute(
            """UPDATE exceptions SET resolved_at = %s, resolution = COALESCE(resolution, %s)
               WHERE order_id = %s AND resolved_at IS NULL""", (now, ARRIVED_LATE, order_id))


async def check_deadlines(conn: AsyncConnection, now: datetime) -> int:
    """A missing payout sends no event, so silence has to be looked for."""
    async with conn.transaction():
        cur = await conn.execute(
            """SELECT order_id FROM payments
               WHERE status = 'pending' AND settle_by < %s ORDER BY settle_by LIMIT 200""", (now,))
        overdue = await cur.fetchall()
        for row in overdue:
            await reconcile(conn, row["order_id"], now, now)
        # Judge open cases once more when a payout that was only late would have arrived.
        cur = await conn.execute(
            """UPDATE exceptions e SET second_look = true FROM payments p
               WHERE p.order_id = e.order_id AND e.kind = %s AND e.resolved_at IS NULL
                 AND NOT e.second_look AND p.settle_by < %s RETURNING e.order_id""",
            (MISSING_SETTLEMENT, now - config.SECOND_LOOK_AFTER))
        for row in await cur.fetchall():
            await reconcile(conn, row["order_id"], now, now)
    return len(overdue)
