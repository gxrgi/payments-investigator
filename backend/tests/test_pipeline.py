"""Runs the real SQL against a real Postgres."""
import asyncio
import itertools
from datetime import datetime, timedelta, timezone

import pgserver
import psycopg
import pytest
from psycopg.rows import dict_row

from app import db, faults, ranker, simulator, snapshot, stream

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SEC = lambda s: T0 + timedelta(seconds=s)  # noqa: E731

ORDER = ("e1", stream.ORDER_PLACED, {"amount_cents": 10_000})
CHARGE = ("e2", stream.CAPTURED, {"amount_cents": 10_000, "fee_cents": 320, "ref": "ch"})
PAYOUT = ("e3", stream.SETTLED, {"amount_cents": 9_680, "ref": "po"})


@pytest.fixture(scope="session")
def url(tmp_path_factory):
    server = pgserver.get_server(tmp_path_factory.mktemp("pg"))
    yield server.get_uri()
    server.cleanup()


@pytest.fixture
def run(url):
    def _run(scenario):
        async def go():
            async with await psycopg.AsyncConnection.connect(
                    url, row_factory=dict_row, autocommit=True) as conn:
                await db.migrate(conn)
                await db.clear_demo_data(conn)
                await conn.execute("TRUNCATE investigations, ai_requests")
                return await scenario(conn)
        return asyncio.run(go())
    return _run


async def send(conn, *events, order="o1"):
    for event_id, type_, data in events:
        await stream.publish(conn, event_id, type_, order, data, T0)


async def one(conn, sql):
    return await (await conn.execute(sql)).fetchone()


@pytest.mark.parametrize("arrival", list(itertools.permutations([ORDER, CHARGE, PAYOUT])))
def test_any_arrival_order_matches(run, arrival):
    async def scenario(conn):
        await send(conn, *arrival)
        await stream.consume(conn, SEC(1))
        return await snapshot.build(conn)
    snap = run(scenario)
    assert snap["counts"] == {"pending": 0, "matched": 1, "exception": 0}
    assert {r["account"]: r["balance_cents"] for r in snap["ledger"]} == {
        "bank_cash": 9_680, "fee_expense": 320, "sales": -10_000, "processor_receivable": 0}


def test_redelivered_events_move_money_once(run):
    async def scenario(conn):
        for _ in range(3):
            await send(conn, ORDER, CHARGE, PAYOUT)
            await stream.consume(conn, SEC(1))
        return await one(conn, "SELECT count(*) AS n FROM journal_entries")
    assert run(scenario)["n"] == 2


def test_crash_mid_batch_leaves_nothing_behind_then_recovers(run, monkeypatch):
    async def scenario(conn):
        await send(conn, ORDER, CHARGE, PAYOUT)
        real, calls = stream._apply, 0

        async def flaky(c, event):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise ConnectionError("crash")
            await real(c, event)

        monkeypatch.setattr(stream, "_apply", flaky)
        with pytest.raises(ConnectionError):
            await stream.consume(conn, SEC(1))
        after_crash = await one(conn, "SELECT count(*) AS n FROM journal_entries")
        monkeypatch.setattr(stream, "_apply", real)
        await stream.consume(conn, SEC(1))
        return after_crash["n"], (await snapshot.build(conn))["counts"]["matched"]
    assert run(scenario) == (0, 1)


def test_missing_payout_is_flagged_then_closes_if_it_arrives(run):
    async def scenario(conn):
        await send(conn, ORDER, CHARGE)
        await stream.consume(conn, SEC(1))
        early = await stream.check_deadlines(conn, SEC(7))
        await stream.check_deadlines(conn, SEC(9))
        flagged = await one(conn, "SELECT * FROM exceptions")
        await send(conn, PAYOUT)
        await stream.consume(conn, SEC(12))
        return early, flagged, await one(conn, "SELECT * FROM exceptions")
    early, flagged, closed = run(scenario)
    assert early == 0
    assert flagged["kind"] == "missing_settlement" and flagged["resolved_at"] is None
    assert closed["resolution"] == "Payout arrived late"


@pytest.mark.parametrize("clue_hidden", [False, True])
@pytest.mark.parametrize("cause", faults.CAUSES)
def test_every_cause_shows_its_symptom_and_books_balance(run, cause, clue_hidden):
    async def scenario(conn):
        order_id = await simulator.create_payment(conn, T0, cause, clue_hidden=clue_hidden)
        for s in range(0, 20):
            await simulator.emit_due(conn, SEC(s))
            await stream.consume(conn, SEC(s))
            await stream.check_deadlines(conn, SEC(s))
        return order_id, await snapshot.build(conn)
    order_id, snap = run(scenario)
    assert [(e["order_id"], e["kind"]) for e in snap["exceptions"]] == [
        (order_id, faults.SYMPTOM_OF[cause])]
    assert snap["score"]["identified"] == 1
    top = snap["exceptions"][0]["ranking"][0]
    if not clue_hidden:
        assert top["cause"] == cause and top["p"] >= ranker.ANSWER_FROM
    elif faults.SYMPTOM_OF[cause] == "duplicate_charge":
        assert top["p"] < ranker.ANSWER_FROM and snap["score"]["causes"]["unsure"] == 1
    assert snap["ledger_sum_cents"] == 0


def test_second_look_stops_blaming_lateness(run):
    async def scenario(conn):
        await send(conn, ORDER, CHARGE)  # No record of the payout at all.
        await stream.consume(conn, SEC(1))
        tops = []
        for s in (9, 17, 19):
            await stream.check_deadlines(conn, SEC(s))
            tops.append((await one(conn, "SELECT ranking->0 AS top FROM exceptions"))["top"])
        return tops
    first, before, second = run(scenario)
    assert first["cause"] == faults.PAYOUT_LATE and first["p"] > ranker.ANSWER_FROM
    assert before == first
    assert second["cause"] != faults.PAYOUT_LATE and second["p"] < ranker.ANSWER_FROM


def test_healthy_payments_raise_no_alarms(run):
    async def scenario(conn):
        for _ in range(100):
            await simulator.create_payment(conn, T0)
        for s in range(0, 20):
            await simulator.emit_due(conn, SEC(s))
            await stream.consume(conn, SEC(s))
            await stream.check_deadlines(conn, SEC(s))
        return await snapshot.build(conn)
    snap = run(scenario)
    assert snap["counts"] == {"pending": 0, "matched": 100, "exception": 0}
    assert snap["exceptions"] == []


def test_pause_does_not_look_like_missing_money(run):
    async def scenario(conn):
        await simulator.create_payment(conn, T0)
        await simulator.emit_due(conn, SEC(3600))
        await stream.consume(conn, SEC(3600))
        await stream.check_deadlines(conn, SEC(3600))
        return await snapshot.build(conn)
    snap = run(scenario)
    assert snap["counts"]["matched"] == 1 and snap["exceptions"] == []


def test_database_rejects_unbalanced_entry(run):
    async def scenario(conn):
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO journal_entries (event_id, order_id, description) VALUES ('x','o','x')")
            await conn.execute(
                "INSERT INTO postings SELECT id, 'sales', 100 FROM journal_entries")
    with pytest.raises(psycopg.errors.RaiseException, match="does not balance"):
        run(scenario)


def test_database_rejects_ledger_edits(run):
    async def scenario(conn):
        await send(conn, ORDER, CHARGE)
        await stream.consume(conn, SEC(1))
        await conn.execute("UPDATE postings SET amount_cents = 1")
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        run(scenario)
