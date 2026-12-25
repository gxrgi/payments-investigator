"""The life of an investigation: a visitor asks for it, and a person decides on the fix."""
from dataclasses import asdict
from datetime import datetime

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from . import fixes, investigator, simulator
from .stream import publish
from .stream_types import FIX_APPROVED

OUTDATED = "New records changed this case. Investigate it again."


class Refused(Exception):
    """This can't be done now. The message tells the visitor why."""


async def request(conn: AsyncConnection, order_id: str, now: datetime) -> None:
    """Queue a case. One that failed can be asked for again; a finished one is reused."""
    case = await (await conn.execute(
        "SELECT * FROM exceptions WHERE order_id = %s", (order_id,))).fetchone()
    if case is None or case["resolved_at"]:
        raise Refused("This case is already closed.")
    if not investigator.causes_of(case["kind"]):
        raise Refused("The AI has no known causes for this kind of mismatch.")
    cur = await conn.execute(
        """INSERT INTO investigations
             (order_id, symptom, mismatch, impact_cents, status, requested_at)
           VALUES (%s, %s, %s, %s, 'queued', %s)
           ON CONFLICT (order_id) DO UPDATE SET symptom = EXCLUDED.symptom,
               mismatch = EXCLUDED.mismatch, impact_cents = EXCLUDED.impact_cents,
               status = 'queued', requested_at = EXCLUDED.requested_at, steps = '[]',
               finding = NULL, fix = NULL, error = NULL, decision = NULL, actual_cause = NULL
             WHERE investigations.status = 'failed'
                OR (investigations.status = 'done' AND investigations.symptom <> EXCLUDED.symptom)""",
        (order_id, case["kind"], Jsonb(case["evidence"]), case["impact_cents"], now))
    if cur.rowcount == 0:
        raise Refused("This case has already been investigated.")


async def decide(conn: AsyncConnection, order_id: str, approve: bool, now: datetime) -> None:
    """Record a person's decision. An approval goes into the event stream, which applies it
    exactly once, like everything else that touches the books."""
    async with conn.transaction():
        case = await (await conn.execute(
            "SELECT * FROM exceptions WHERE order_id = %s FOR UPDATE", (order_id,))).fetchone()
        if case is None or case["resolved_at"]:
            raise Refused("This case is already closed.")
        found = await (await conn.execute(
            "SELECT * FROM investigations WHERE order_id = %s FOR UPDATE", (order_id,))).fetchone()
        if found is None or not found["fix"] or found["symptom"] != case["kind"]:
            raise Refused("There is no suggested fix to decide on.")
        if found["decision"]:
            raise Refused("This fix has already been decided.")

        fix = await _still_right(conn, found, now) if approve else None
        outdated = approve and fix is None
        if outdated:
            await conn.execute(
                """UPDATE investigations SET status = 'failed', finding = NULL, fix = NULL,
                          error = %s, finished_at = %s WHERE order_id = %s""",
                (OUTDATED, now, order_id))
        else:
            await conn.execute(
                "UPDATE investigations SET decision = %s, decided_at = %s WHERE order_id = %s",
                ("approved" if approve else "rejected", now, order_id))
        if fix:
            if fix.credit:
                await conn.execute("UPDATE records SET claimed_by = %s WHERE event_id = %s",
                                   (order_id, fix.credit))
            await publish(conn, f"fix_{order_id}_{case['kind']}", FIX_APPROVED, order_id,
                          asdict(fix), now)
            if fix.ask_processor:
                await simulator.processor_sends_payout(conn, now, order_id)
    if outdated:
        raise Refused(OUTDATED)


async def _still_right(conn: AsyncConnection, found: dict, now: datetime) -> fixes.Fix | None:
    """Work the fix out again. If new records changed it, the person approved something that
    is no longer right."""
    try:
        fix = fixes.plan(await fixes.load(conn, found["order_id"], now), found["finding"]["cause"])
    except fixes.NotProven:
        return None
    return fix if fix and asdict(fix) == found["fix"] else None


async def score(conn: AsyncConnection) -> None:
    """Write the true cause next to finished answers. The AI is done with them by then."""
    await conn.execute(
        """UPDATE investigations i SET actual_cause = t.cause FROM true_causes t
           WHERE t.order_id = i.order_id AND t.cause IS NOT NULL
             AND i.status = 'done' AND i.actual_cause IS NULL""")


async def recover(conn: AsyncConnection) -> None:
    """After a restart, nobody is working on these any more."""
    await conn.execute(
        """UPDATE investigations SET status = 'failed', error = 'The server restarted.',
                  finished_at = now()
           WHERE status IN ('queued', 'running')""")
