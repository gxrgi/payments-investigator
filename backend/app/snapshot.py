"""Everything the dashboard shows, read in one consistent transaction."""
from psycopg import AsyncConnection

from . import ranker, stream

QUERIES = {
    "counts": "SELECT status, count(*) AS n FROM payments GROUP BY status",
    "events": "SELECT count(*) AS n FROM events",
    "stripe": "SELECT count(*) AS n, count(captured_at) AS captured FROM stripe_orders",
    "ledger": """
        SELECT account, sum(amount_cents)::bigint AS balance_cents
        FROM postings GROUP BY account ORDER BY account""",
    "open": """
        SELECT count(*) AS n, COALESCE(sum(impact_cents), 0)::bigint AS impact_cents
        FROM exceptions WHERE resolved_at IS NULL""",
    # Recently closed cases stay visible, so a visitor can see a late payout clear itself.
    "exceptions": """
        SELECT order_id, e.kind, impact_cents, evidence, opened_at, resolved_at,
               resolution, ranking, t.cause AS actual_cause
        FROM exceptions e JOIN true_causes t USING (order_id)
        ORDER BY opened_at DESC LIMIT 12""",
    # Failed ones leave after two minutes, so they never crowd out the good ones.
    "investigations": """
        SELECT order_id, symptom, i.impact_cents, status, steps, finding, fix, error,
               decision, actual_cause,
               COALESCE(e.kind = i.symptom AND e.resolved_at IS NULL, false) AS open
        FROM investigations i LEFT JOIN exceptions e USING (order_id)
        WHERE status <> 'failed' OR finished_at > now() - interval '2 minutes'
        ORDER BY requested_at DESC LIMIT 5""",
    "payments": """
        SELECT order_id, order_cents, jsonb_array_length(captures) AS captures,
               jsonb_array_length(settlements) AS settlements, source, first_seen_at,
               CASE WHEN status = 'exception' AND e.resolved_at IS NOT NULL
                    THEN 'fixed' ELSE status END AS status
        FROM payments LEFT JOIN exceptions e USING (order_id)
        ORDER BY first_seen_at DESC LIMIT 14""",
    "score": """
        SELECT count(*) AS injected,
               count(e.order_id) FILTER (WHERE e.kind = COALESCE(f.symptom, f.kind)) AS identified
        FROM injected_faults f LEFT JOIN exceptions e USING (order_id)""",
    "late": f"SELECT count(*) AS n FROM exceptions WHERE resolution = '{stream.ARRIVED_LATE}'",
    # Did the ranker name the true cause of the faults we planted?
    "causes": f"""
        SELECT count(*) FILTER (WHERE sure AND right_cause) AS right,
               count(*) FILTER (WHERE sure AND NOT right_cause) AS wrong,
               count(*) FILTER (WHERE NOT sure) AS unsure
        FROM (SELECT (e.ranking->0->>'p')::float >= {ranker.ANSWER_FROM} AS sure,
                     e.ranking->0->>'cause' = f.kind AS right_cause
              FROM injected_faults f JOIN exceptions e USING (order_id)
              WHERE e.ranking IS NOT NULL) ranked""",
    "ai_causes": """
        SELECT count(*) FILTER (WHERE cause = actual_cause) AS right,
               count(*) FILTER (WHERE cause NOT IN (actual_cause, 'cannot_tell')) AS wrong,
               count(*) FILTER (WHERE cause = 'cannot_tell') AS unsure
        FROM (SELECT finding->>'cause' AS cause, actual_cause FROM investigations
              WHERE status = 'done' AND actual_cause IS NOT NULL) scored""",
}


async def build(conn: AsyncConnection) -> dict:
    # Ask everything at once, so we wait for the database only one time.
    async with conn.pipeline(), conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        answers = {name: await conn.execute(sql) for name, sql in QUERIES.items()}
    rows = {name: await answer.fetchall() for name, answer in answers.items()}

    counts = {r["status"]: r["n"] for r in rows["counts"]}
    return {
        "counts": {s: counts.get(s, 0) for s in ("pending", "matched", "exception")},
        "events": rows["events"][0]["n"],
        "open": rows["open"][0],
        "ledger": rows["ledger"],
        "ledger_sum_cents": sum(r["balance_cents"] for r in rows["ledger"]),
        "exceptions": rows["exceptions"],
        "investigations": rows["investigations"],
        "answer_from": ranker.ANSWER_FROM,
        "payments": rows["payments"],
        "stripe": rows["stripe"][0],
        "score": {**rows["score"][0], "closed_as_late": rows["late"][0]["n"],
                  "causes": rows["causes"][0], "ai_causes": rows["ai_causes"][0]},
    }


async def ai_record(conn: AsyncConnection) -> dict:
    """How the AI has done on every case that visitors gave it, once we knew the answer."""
    cur = await conn.execute(
        """SELECT count(*) AS cases,
                  count(*) FILTER (WHERE finding->>'cause' = actual_cause) AS right,
                  count(*) FILTER (WHERE finding->>'cause' = 'cannot_tell') AS unsure,
                  count(*) FILTER (WHERE finding->>'cause' NOT IN (actual_cause, 'cannot_tell')) AS wrong,
                  percentile_cont(0.5) WITHIN GROUP (
                      ORDER BY EXTRACT(EPOCH FROM finished_at - started_at))::float AS typical_seconds,
                  (SELECT avg(tokens)::int FROM (
                      SELECT sum(tokens) AS tokens FROM ai_requests GROUP BY order_id) used) AS tokens_per_case
           FROM investigations WHERE status = 'done' AND actual_cause IS NOT NULL""")
    return await cur.fetchone()
