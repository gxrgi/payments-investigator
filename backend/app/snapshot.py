"""Everything the dashboard shows, read in one consistent transaction."""
from psycopg import AsyncConnection

from . import ranker, stream


async def build(conn: AsyncConnection) -> dict:
    async with conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

        async def rows(sql: str) -> list[dict]:
            return await (await conn.execute(sql)).fetchall()

        counts = {r["status"]: r["n"] for r in await rows(
            "SELECT status, count(*) AS n FROM payments GROUP BY status")}
        ledger = await rows(
            """SELECT account, sum(amount_cents)::bigint AS balance_cents
               FROM postings GROUP BY account ORDER BY account""")
        open_summary = (await rows(
            """SELECT count(*) AS n, COALESCE(sum(impact_cents), 0)::bigint AS impact_cents
               FROM exceptions WHERE resolved_at IS NULL"""))[0]
        # Recently closed cases stay visible, so a visitor can see a late payout clear itself.
        exceptions = await rows(
            """SELECT order_id, e.kind, impact_cents, evidence, opened_at, resolved_at,
                      resolution, ranking, t.cause AS actual_cause
               FROM exceptions e JOIN true_causes t USING (order_id)
               ORDER BY opened_at DESC LIMIT 12""")
        # Failed ones leave after two minutes, so they never crowd out the good ones.
        investigations = await rows(
            """SELECT order_id, symptom, i.impact_cents, status, steps, finding, fix, error,
                      decision, actual_cause,
                      COALESCE(e.kind = i.symptom AND e.resolved_at IS NULL, false) AS open
               FROM investigations i LEFT JOIN exceptions e USING (order_id)
               WHERE status <> 'failed' OR finished_at > now() - interval '2 minutes'
               ORDER BY requested_at DESC LIMIT 5""")
        payments = await rows(
            """SELECT order_id, order_cents, jsonb_array_length(captures) AS captures,
                      jsonb_array_length(settlements) AS settlements, source, first_seen_at,
                      CASE WHEN status = 'exception' AND e.resolved_at IS NOT NULL
                           THEN 'fixed' ELSE status END AS status
               FROM payments LEFT JOIN exceptions e USING (order_id)
               ORDER BY first_seen_at DESC LIMIT 14""")
        score = (await rows(
            """SELECT count(*) AS injected,
                      count(e.order_id) FILTER (WHERE e.kind = COALESCE(f.symptom, f.kind)) AS identified
               FROM injected_faults f LEFT JOIN exceptions e USING (order_id)"""))[0]
        # Did the ranker name the true cause of the faults we planted?
        causes = (await rows(
            f"""SELECT count(*) FILTER (WHERE sure AND right_cause) AS right,
                       count(*) FILTER (WHERE sure AND NOT right_cause) AS wrong,
                       count(*) FILTER (WHERE NOT sure) AS unsure
                FROM (SELECT (e.ranking->0->>'p')::float >= {ranker.ANSWER_FROM} AS sure,
                             e.ranking->0->>'cause' = f.kind AS right_cause
                      FROM injected_faults f JOIN exceptions e USING (order_id)
                      WHERE e.ranking IS NOT NULL) ranked"""))[0]
        ai_causes = (await rows(
            """SELECT count(*) FILTER (WHERE cause = actual_cause) AS right,
                      count(*) FILTER (WHERE cause NOT IN (actual_cause, 'cannot_tell')) AS wrong,
                      count(*) FILTER (WHERE cause = 'cannot_tell') AS unsure
               FROM (SELECT finding->>'cause' AS cause, actual_cause FROM investigations
                     WHERE status = 'done' AND actual_cause IS NOT NULL) scored"""))[0]
        late = (await rows(
            f"SELECT count(*) AS n FROM exceptions WHERE resolution = '{stream.ARRIVED_LATE}'"
        ))[0]["n"]
        stripe = (await rows(
            """SELECT count(*) AS n, count(captured_at) AS captured FROM stripe_orders"""))[0]
        events = (await rows("SELECT count(*) AS n FROM events"))[0]["n"]

    return {
        "counts": {s: counts.get(s, 0) for s in ("pending", "matched", "exception")},
        "events": events,
        "open": open_summary,
        "ledger": ledger,
        "ledger_sum_cents": sum(r["balance_cents"] for r in ledger),
        "exceptions": exceptions,
        "investigations": investigations,
        "answer_from": ranker.ANSWER_FROM,
        "payments": payments,
        "stripe": stripe,
        "score": {**score, "closed_as_late": late, "causes": causes,
                  "ai_causes": ai_causes},
    }
