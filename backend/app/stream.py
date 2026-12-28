"""The event stream: publish in order, consume each event's effects exactly once."""
from datetime import datetime
from itertools import groupby

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from . import config, db, ranker
from .matching import MISSING_SETTLEMENT, Payment, evaluate
from .stream_types import (CAPTURED, FIX_APPROVED, ORDER_PLACED, PAYOUT_HELD, PAYOUT_SENT, RECORDS,
                           REFUNDED, SETTLED, UNMATCHED_CREDIT)

__all__ = ["CAPTURED", "ORDER_PLACED", "PAYOUT_HELD", "PAYOUT_SENT", "RECORDS", "REFUNDED",
           "SETTLED", "UNMATCHED_CREDIT", "check_deadlines", "consume", "publish",
           "wait_to_publish"]

CONSUMER = "reconciler"
BATCH = 500
ARRIVED_LATE = "Payout arrived late"
_PUBLISH_LOCK = 7301


async def wait_to_publish(conn: AsyncConnection) -> None:
    """Call this before adding events. Sequence numbers are handed out before commit, so two
    concurrent publishers could commit out of order and a reader would skip the slower one.
    Publishing one transaction at a time closes that gap."""
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_PUBLISH_LOCK,))


async def publish(conn: AsyncConnection, event_id: str, type_: str, order_id: str,
                  payload: dict, occurred_at: datetime) -> bool:
    """Returns False if this event was already in the stream."""
    await wait_to_publish(conn)
    cur = await conn.execute(
        """INSERT INTO events (event_id, type, order_id, payload, occurred_at)
           VALUES (%s, %s, %s, %s, %s) ON CONFLICT (event_id) DO NOTHING""",
        (event_id, type_, order_id, Jsonb(payload), occurred_at))
    return cur.rowcount == 1


async def consume(conn: AsyncConnection, now: datetime, limit: int = BATCH) -> list[dict]:
    """Apply the next batch. The effects and our position commit together, so a
    crash means the batch is retried from a clean state, never half-applied."""
    async with conn.transaction():
        async with conn.pipeline():
            await conn.execute(
                "INSERT INTO consumer_offsets (consumer) VALUES (%s) ON CONFLICT DO NOTHING",
                (CONSUMER,))
            # Locking the row means only one consumer can work at a time.
            await conn.execute(
                "SELECT FROM consumer_offsets WHERE consumer = %s FOR UPDATE", (CONSUMER,))
            cur = await conn.execute(
                """SELECT * FROM events WHERE seq > (
                     SELECT last_seq FROM consumer_offsets WHERE consumer = %s)
                   ORDER BY seq LIMIT %s""", (CONSUMER, limit))
        events = await cur.fetchall()
        for is_fix, group in groupby(events, lambda e: e["type"] == FIX_APPROVED):
            if is_fix:
                for event in group:
                    await _apply_fix(conn, event, now)
            else:
                await _apply(conn, list(group), now)
        if events:
            await conn.execute(
                "UPDATE consumer_offsets SET last_seq = %s WHERE consumer = %s",
                (events[-1]["seq"], CONSUMER))
    return events


async def _apply(conn: AsyncConnection, events: list[dict], now: datetime) -> None:
    """Read every payment in the batch once, work out what changed in memory, and write it
    once. Every trip to the database costs time, so the number must not grow with the batch."""
    payments = await _load(conn, {e["order_id"] for e in events if e["type"] not in RECORDS})
    records, entries = [], []
    for event in events:
        if event["type"] in RECORDS:
            amount = event["payload"].get("amount_cents")
            records.append({**event, "reference": event["order_id"], "amount_cents": amount,
                            "detail": event["payload"]})
            if event["type"] == UNMATCHED_CREDIT:
                # The money is in our account, so the books must show it before we know why.
                entries.append((event, "Bank credit with unknown reference",
                                {"bank_cash": amount, "suspense": -amount}))
            continue
        payment = payments.setdefault(event["order_id"], {
            "order_id": event["order_id"], "order_cents": None, "source": "simulated",
            "captures": [], "settlements": [], "settle_by": None,
            "first_seen_at": event["occurred_at"]})
        if entry := _report(payment, event):
            entries.append((event, *entry))
        # Judge at the time the event happened. After a pause, a payout may still be queued
        # behind this batch, so today's clock would wrongly call it missing.
        payment["judged_at"] = event["occurred_at"]
    await db.write(conn, "records", "event_id, type, reference, amount_cents, detail, occurred_at",
                   records)
    await _post(conn, entries)
    await _judge(conn, list(payments.values()), now)


def _report(payment: dict, event: dict) -> tuple[str, dict[str, int]] | None:
    """Add what one party reported to a payment. Returns the ledger entry it causes, if any."""
    data = event["payload"]
    if event["type"] == ORDER_PLACED:
        payment["order_cents"] = data["amount_cents"]
        payment["source"] = data.get("source", "simulated")
        return None

    if event["type"] == CAPTURED:
        first = not payment["captures"]
        payment["captures"].append(data)
        payment["settle_by"] = payment["settle_by"] or event["occurred_at"] + config.SETTLEMENT_WINDOW
        amount, fee = data["amount_cents"], data["fee_cents"]
        return "Card charged" if first else "Unexplained extra charge", {
            "processor_receivable": amount - fee,
            "fee_expense": fee,
            "sales" if first else "suspense": -amount,
        }

    if event["type"] == SETTLED:
        payment["settlements"].append(data)
        return "Payout received", {"bank_cash": data["amount_cents"],
                                   "processor_receivable": -data["amount_cents"]}

    raise ValueError(f"unknown event type {event['type']}")


async def _apply_fix(conn: AsyncConnection, event: dict, now: datetime) -> None:
    order_id, fix = event["order_id"], event["payload"]
    if fix["lines"]:
        await _post(conn, [(event, fix["done"], fix["lines"])])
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
        await _judge_again(conn, [order_id], event["occurred_at"], now)


async def _post(conn: AsyncConnection, entries: list[tuple[dict, str, dict[str, int]]]) -> None:
    """Write ledger entries. The database refuses any that don't balance."""
    if not entries:
        return
    await conn.execute(
        """WITH entry AS (
             INSERT INTO journal_entries (event_id, order_id, description)
             SELECT event_id, order_id, description
             FROM jsonb_populate_recordset(NULL::journal_entries, %s) RETURNING id, event_id)
           INSERT INTO postings (entry_id, account, amount_cents)
           SELECT entry.id, line.account, line.amount_cents FROM entry
           JOIN jsonb_to_recordset(%s) AS line (event_id TEXT, account TEXT, amount_cents BIGINT)
             USING (event_id)""",
        (Jsonb([{"event_id": event["event_id"], "order_id": event["order_id"],
                 "description": description} for event, description, _ in entries]),
         Jsonb([{"event_id": event["event_id"], "account": account, "amount_cents": cents}
                for event, _, lines in entries for account, cents in lines.items() if cents])))


async def _load(conn: AsyncConnection, order_ids: set[str] | list[str]) -> dict[str, dict]:
    """Payments by order, locked until we are done with them. Always in the same order, so two
    servers can't each hold a payment the other one is waiting for."""
    if not order_ids:
        return {}
    cur = await conn.execute(
        "SELECT * FROM payments WHERE order_id = ANY(%s) ORDER BY order_id FOR UPDATE",
        (list(order_ids),))
    return {p["order_id"]: p for p in await cur.fetchall()}


async def _judge_again(conn: AsyncConnection, order_ids: list[str], judged_at: datetime,
                       now: datetime) -> None:
    payments = (await _load(conn, order_ids)).values()
    await _judge(conn, [{**p, "judged_at": judged_at} for p in payments], now)


async def _judge(conn: AsyncConnection, payments: list[dict], now: datetime) -> None:
    """Compare each payment's three records and open, update or close its exception."""
    if not payments:
        return
    wrong, matched = [], []
    for p in payments:
        verdict = evaluate(Payment(p["order_cents"], p["captures"], p["settlements"],
                                   p["settle_by"]), p["judged_at"])
        p["status"] = verdict.status
        if verdict.status == "exception":
            wrong.append({"order_id": p["order_id"], "kind": verdict.kind, "opened_at": now,
                          "impact_cents": verdict.impact_cents, "evidence": verdict.evidence,
                          "ranking": await ranker.investigate(conn, verdict.kind, p, now)})
        elif verdict.status == "matched":
            matched.append(p["order_id"])

    await db.write(
        conn, "payments",
        "order_id, order_cents, captures, settlements, settle_by, status, first_seen_at, source",
        payments,
        """ON CONFLICT (order_id) DO UPDATE SET order_cents = EXCLUDED.order_cents,
               captures = EXCLUDED.captures, settlements = EXCLUDED.settlements,
               settle_by = EXCLUDED.settle_by, status = EXCLUDED.status,
               source = EXCLUDED.source""")
    await db.write(
        conn, "exceptions", "order_id, kind, impact_cents, evidence, opened_at, ranking", wrong,
        """ON CONFLICT (order_id) DO UPDATE SET kind = EXCLUDED.kind,
               impact_cents = EXCLUDED.impact_cents, evidence = EXCLUDED.evidence,
               ranking = EXCLUDED.ranking,
               -- A closed case that goes wrong in a new way opens again.
               resolved_at = CASE WHEN exceptions.kind = EXCLUDED.kind
                                  THEN exceptions.resolved_at END,
               resolution = CASE WHEN exceptions.kind = EXCLUDED.kind
                                 THEN exceptions.resolution END""")
    if matched:
        await conn.execute(
            """UPDATE exceptions SET resolved_at = %s, resolution = COALESCE(resolution, %s)
               WHERE order_id = ANY(%s) AND resolved_at IS NULL""", (now, ARRIVED_LATE, matched))


async def check_deadlines(conn: AsyncConnection, now: datetime) -> int:
    """A missing payout sends no event, so silence has to be looked for."""
    async with conn.transaction():
        async with conn.pipeline():
            overdue = await conn.execute(
                """SELECT order_id FROM payments
                   WHERE status = 'pending' AND settle_by < %s ORDER BY settle_by LIMIT 200""",
                (now,))
            # Judge open cases once more when a payout that was only late would have arrived.
            waited = await conn.execute(
                """UPDATE exceptions e SET second_look = true FROM payments p
                   WHERE p.order_id = e.order_id AND e.kind = %s AND e.resolved_at IS NULL
                     AND NOT e.second_look AND p.settle_by < %s RETURNING e.order_id""",
                (MISSING_SETTLEMENT, now - config.SECOND_LOOK_AFTER))
        overdue = [r["order_id"] for r in await overdue.fetchall()]
        waited = [r["order_id"] for r in await waited.fetchall()]
        await _judge_again(conn, overdue + waited, now, now)
    return len(overdue)
