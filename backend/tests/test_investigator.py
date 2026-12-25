"""The investigator with a scripted stand-in for the AI, so these need no key and cost nothing."""
import json
from contextlib import asynccontextmanager

import pytest

from app import ai, config, db, faults, investigator, review, simulator, snapshot, stream
from app.investigator import CANNOT_TELL
from tests.test_pipeline import SEC, one, run, url  # noqa: F401

NOW = 20  # seconds after the order. By then even a late payout has arrived.

PROCESSOR = ("read_processor", {})
FEES = ("read_fee_agreement", {})


def answer(cause, *evidence, text="The records show it."):
    return "submit_finding", {"cause": cause, "evidence": list(evidence), "explanation": text}


class Script:
    """Plays the AI. Each turn is a tool call, some text, or an error to raise."""
    model = "scripted"

    def __init__(self, *turns):
        self.turns, self.seen, self.offered = list(turns), [], []

    async def ask(self, order_id, messages, tools, on_wait):
        self.seen = messages
        self.offered.append([t["function"]["name"] for t in tools])
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        if isinstance(turn, str):
            return {"content": turn}
        name, args = turn
        return {"content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}]}

    async def cases_left(self, conn, now):
        return await ai.cases_left(conn, now)

    @property
    def replies(self):
        return [m["content"] for m in self.seen if m["role"] == "tool"]


async def play(conn, start, end):
    for s in range(start, end + 1):
        await simulator.emit_due(conn, SEC(s))
        await stream.consume(conn, SEC(s))
        await stream.check_deadlines(conn, SEC(s))


async def broken_payment(conn, cause, clue_hidden=False):
    order_id = await simulator.create_payment(conn, SEC(0), cause, clue_hidden=clue_hidden)
    await play(conn, 0, NOW)
    return order_id


async def investigate(conn, order_id, script, at=NOW):
    @asynccontextmanager
    async def connect():
        yield conn
    await review.request(conn, order_id, SEC(at))
    await investigator.run(connect, script, order_id, clock=lambda: SEC(at))
    await review.score(conn)
    return await one(conn, "SELECT * FROM investigations")


async def expected_payout(conn):
    charge = (await one(conn, "SELECT captures->0 AS c FROM payments"))["c"]
    return (charge["amount_cents"] - charge["fee_cents"]) / 100


async def balances(conn):
    rows = await (await conn.execute(
        "SELECT account, sum(amount_cents)::int AS n FROM postings GROUP BY account")).fetchall()
    return {r["account"]: r["n"] for r in rows if r["n"]}


# What each cause leaves in the books once its fix is approved and the money has moved.
FIXED = {
    faults.CHARGE_RETRIED: "Refunded",
    faults.SECOND_PURCHASE: "Lost order added",
    faults.FEE_OVERCHARGED: "Claimed",
    faults.FOREIGN_CARD: "Fee accepted as agreed",
    faults.PAYOUT_LOST: "Payout sent again by the processor",
    faults.PAYOUT_MISDIRECTED: "Payout found under a mistyped reference",
    faults.PAYOUT_HELD: "Payout released by the processor",
    faults.UNREPORTED_REFUND: "Refund of",
    faults.BANK_FEE: "Bank fee of",
}


@pytest.mark.parametrize("cause", faults.CAUSES)
def test_every_cause_from_finding_to_closed_books(run, cause):  # noqa: F811
    async def scenario(conn):
        order_id = await broken_payment(conn, cause)
        bank = ("search_bank", {"amount": await expected_payout(conn)})
        found = await investigate(conn, order_id, Script(PROCESSOR, bank, FEES, answer(cause, "R2")))
        await review.decide(conn, order_id, True, SEC(NOW + 1))
        await play(conn, NOW + 1, NOW + 6)
        return found, await one(conn, "SELECT * FROM exceptions"), await balances(conn), (
            await snapshot.build(conn))
    found, case, books, snap = run(scenario)
    assert found["status"] == "done" and found["finding"]["cause"] == cause
    assert found["actual_cause"] == cause
    assert found["finding"]["evidence"][0]["party"] == "Processor"
    assert len(found["steps"]) == 3
    assert case["resolved_at"] and case["resolution"].startswith(FIXED[cause])
    # Nothing is left unexplained, and only a claim on the processor is still owed.
    assert "suspense" not in books
    assert ("processor_receivable" in books) == (cause == faults.FEE_OVERCHARGED)
    assert sum(books.values()) == 0
    assert snap["payments"][0]["status"] in ("fixed", "matched")
    assert snap["score"]["ai_causes"] == {"right": 1, "wrong": 0, "unsure": 0}
    assert snap["score"]["closed_as_late"] == 0


@pytest.mark.parametrize("cause", [
    faults.CHARGE_RETRIED, faults.SECOND_PURCHASE, faults.PAYOUT_LOST, faults.PAYOUT_HELD,
    faults.UNREPORTED_REFUND, faults.BANK_FEE])
def test_without_the_deciding_record_no_cause_is_accepted(run, cause, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "AI_REQUESTS_PER_CASE", 10)
    guesses = investigator.causes_of(faults.SYMPTOM_OF[cause])

    async def scenario(conn):
        order_id = await broken_payment(conn, cause, clue_hidden=True)
        script = Script(PROCESSOR, ("search_bank", {"amount": await expected_payout(conn)}),
                        *(answer(g, "R1") for g in guesses), answer(CANNOT_TELL))
        return await investigate(conn, order_id, script), script
    found, script = run(scenario)
    assert len(script.replies) == 2 + len(guesses)
    assert all(r.startswith("Rejected.") for r in script.replies[2:])
    assert found["finding"]["cause"] == CANNOT_TELL and found["fix"] is None


def test_giving_up_is_not_accepted_before_reading_everything(run):  # noqa: F811
    async def scenario(conn):
        order_id = await broken_payment(conn, faults.FEE_OVERCHARGED)
        script = Script(answer(CANNOT_TELL), PROCESSOR, answer(CANNOT_TELL), FEES,
                        answer(faults.FEE_OVERCHARGED, "R2", "R3", text="Too much (R2, R3)."))
        return await investigate(conn, order_id, script), script
    found, script = run(scenario)
    assert "The processor's records had not been looked at" in script.replies[0]
    assert "The fee agreement had not been looked at" in script.replies[2]
    assert found["finding"]["cause"] == faults.FEE_OVERCHARGED
    assert found["finding"]["explanation"] == "Too much."


@pytest.mark.parametrize("cause", faults.CAUSES)
def test_wrong_causes_are_sent_back(run, cause):  # noqa: F811
    wrong = [c for c in investigator.causes_of(faults.SYMPTOM_OF[cause]) if c != cause]

    async def scenario(conn):
        order_id = await broken_payment(conn, cause)
        script = Script(*(answer(w, "R1") for w in wrong), answer(cause, "R1"))
        return await investigate(conn, order_id, script), script
    found, script = run(scenario)
    assert all(r.startswith("Rejected.") for r in script.replies) and len(found["steps"]) == len(wrong)
    assert found["finding"]["cause"] == cause


@pytest.mark.parametrize("bad, reason", [
    (answer(faults.CHARGE_RETRIED, "R9"), "No record called R9"),
    (answer(faults.CHARGE_RETRIED), "No record was cited"),
    (answer(faults.CHARGE_RETRIED, "R1", text="They lost $1,234,567.89."), "$1234567.89 does not"),
    (answer(faults.BANK_FEE, "R1"), "not one of the possible causes"),
    (answer(faults.CHARGE_RETRIED, "R1", text=""), "one or two short sentences"),
], ids=["record it never saw", "no proof", "invented amount", "impossible cause", "no explanation"])
def test_answers_that_break_the_rules_are_sent_back(run, bad, reason):  # noqa: F811
    async def scenario(conn):
        order_id = await broken_payment(conn, faults.CHARGE_RETRIED)
        script = Script(PROCESSOR, bad, answer(faults.CHARGE_RETRIED, "R2", "R3"))
        return await investigate(conn, order_id, script), script
    found, script = run(scenario)
    assert reason in script.replies[1]
    assert [e["id"] for e in found["finding"]["evidence"]] == ["R2", "R3"]


def test_it_works_without_the_answer_key(run):  # noqa: F811
    """The strongest proof that the AI never reads the answers: hide them, and nothing breaks."""
    async def scenario(conn):
        order_id = await broken_payment(conn, faults.PAYOUT_MISDIRECTED)
        bank = ("search_bank", {"amount": await expected_payout(conn)})
        script = Script(PROCESSOR, bank, answer(faults.PAYOUT_MISDIRECTED, "R4"))
        await conn.execute("ALTER TABLE injected_faults RENAME TO gone; "
                           "ALTER VIEW true_causes RENAME TO gone_too")
        try:
            await review.request(conn, order_id, SEC(NOW))

            @asynccontextmanager
            async def connect():
                yield conn
            await investigator.run(connect, script, order_id, clock=lambda: SEC(NOW))
        finally:
            await conn.execute("ALTER TABLE gone RENAME TO injected_faults; "
                               "ALTER VIEW gone_too RENAME TO true_causes")
        return await one(conn, "SELECT * FROM investigations"), script
    found, script = run(scenario)
    assert found["finding"]["cause"] == faults.PAYOUT_MISDIRECTED and found["actual_cause"] is None
    assert "injected" not in json.dumps(script.seen)


def test_mistakes_are_explained_and_the_case_goes_on(run):  # noqa: F811
    async def scenario(conn):
        order_id = await broken_payment(conn, faults.PAYOUT_HELD)
        script = Script(ai.Garbled(), "I think it is held.", ("search_bank", {"amount": "lots"}),
                        ("read_minds", {}), ("read_processor", "{oops"),
                        answer(faults.PAYOUT_HELD, "R1"))
        return await investigate(conn, order_id, script), script
    found, script = run(scenario)
    assert found["finding"]["cause"] == faults.PAYOUT_HELD
    assert script.replies == ["Give the amount as a number of dollars.",
                              "There is no tool called read_minds.",
                              "The arguments must be a JSON object."]
    # With one request left, answering is the only thing it can do.
    assert script.offered[-1] == ["submit_finding"] and len(script.offered[-2]) == 4


def test_running_out_of_tries_is_reported_as_not_knowing(run):  # noqa: F811
    async def scenario(conn):
        order_id = await broken_payment(conn, faults.PAYOUT_HELD)
        return await investigate(conn, order_id, Script(*[PROCESSOR] * config.AI_REQUESTS_PER_CASE))
    found = run(scenario)
    assert found["status"] == "done" and found["finding"]["cause"] == CANNOT_TELL


def test_a_payout_that_is_only_late_needs_no_fix(run):  # noqa: F811
    async def scenario(conn):
        order_id = await simulator.create_payment(conn, SEC(0), late=True)
        await play(conn, 0, 9)
        found = await investigate(conn, order_id, Script(answer(faults.PAYOUT_LATE, "R1")), at=9)
        with pytest.raises(review.Refused, match="no suggested fix"):
            await review.decide(conn, order_id, True, SEC(9))
        await play(conn, 10, NOW)
        await review.score(conn)
        return found, await one(conn, "SELECT * FROM investigations"), await snapshot.build(conn)
    early, later, snap = run(scenario)
    assert early["fix"] is None and early["actual_cause"] is None
    assert later["actual_cause"] == faults.PAYOUT_LATE
    assert snap["score"]["closed_as_late"] == 1 and snap["exceptions"][0]["actual_cause"] == "payout_late"


@pytest.mark.parametrize("cause, at, reason", [
    (faults.PAYOUT_LOST, NOW, "always arrived by now"),
    (faults.PAYOUT_LOST, 10, "had enough time to reach the bank"),
    (faults.PAYOUT_HELD, 10, "recorded holding this payout"),
])
def test_late_is_no_excuse_when_the_records_say_otherwise(run, cause, at, reason):  # noqa: F811
    async def scenario(conn):
        order_id = await simulator.create_payment(conn, SEC(0), cause)
        await play(conn, 0, at)
        script = Script(answer(faults.PAYOUT_LATE, "R1"), PROCESSOR, answer(cause, "R2"))
        return await investigate(conn, order_id, script, at=at), script
    found, script = run(scenario)
    assert reason in script.replies[0] and found["finding"]["cause"] == cause


def test_a_payout_sent_a_moment_ago_is_not_called_lost(run):  # noqa: F811
    async def scenario(conn):
        order_id = await simulator.create_payment(conn, SEC(0), late=True)
        await play(conn, 0, 10)
        charge = (await one(conn, "SELECT captures->0 AS c FROM payments"))["c"]
        await stream.publish(conn, "sent", stream.PAYOUT_SENT, order_id, {
            "amount_cents": charge["amount_cents"] - charge["fee_cents"], "ref": "po_1"}, SEC(10))
        await stream.consume(conn, SEC(10))
        script = Script(answer(faults.PAYOUT_LOST, "R1"), answer(faults.PAYOUT_LATE, "R1"))
        return await investigate(conn, order_id, script, at=10), script
    found, script = run(scenario)
    assert "may still arrive" in script.replies[0]
    assert found["finding"]["cause"] == faults.PAYOUT_LATE


@pytest.mark.parametrize("problem, shown", [
    (ai.AiError("Today's free AI allowance is used up."), "Today's free AI allowance is used up."),
    (RuntimeError("password=hunter2"), "Something went wrong on our side."),
], ids=["limit reached", "a bug"])
def test_failures_are_shown_and_can_be_tried_again(run, problem, shown):  # noqa: F811
    async def scenario(conn):
        order_id = await broken_payment(conn, faults.PAYOUT_HELD)
        failed = await investigate(conn, order_id, Script(problem))
        retried = await investigate(
            conn, order_id, Script(PROCESSOR, answer(faults.PAYOUT_HELD, "R3")))
        return failed, retried
    failed, retried = run(scenario)
    assert (failed["status"], failed["error"]) == ("failed", shown)
    assert (retried["status"], retried["error"], len(retried["steps"])) == ("done", None, 1)


# What a person can and cannot do with a finished investigation.

async def solved(conn, cause=faults.CHARGE_RETRIED):
    order_id = await broken_payment(conn, cause)
    await investigate(conn, order_id, Script(PROCESSOR, answer(cause, "R2")))
    return order_id


def test_approving_twice_moves_money_once(run):  # noqa: F811
    async def scenario(conn):
        order_id = await solved(conn)
        before = await one(conn, "SELECT count(*) AS n FROM journal_entries")
        await review.decide(conn, order_id, True, SEC(NOW))
        with pytest.raises(review.Refused, match="already been decided"):
            await review.decide(conn, order_id, True, SEC(NOW))
        for _ in range(3):
            await stream.consume(conn, SEC(NOW))
        with pytest.raises(review.Refused, match="already closed"):
            await review.decide(conn, order_id, True, SEC(NOW))
        return (await one(conn, "SELECT count(*) AS n FROM journal_entries"))["n"] - before["n"]
    assert run(scenario) == 1


def test_a_rejected_fix_changes_nothing(run):  # noqa: F811
    async def scenario(conn):
        order_id = await solved(conn)
        before = await balances(conn)
        await review.decide(conn, order_id, False, SEC(NOW))
        await stream.consume(conn, SEC(NOW))
        return before == await balances(conn), await snapshot.build(conn)
    same, snap = run(scenario)
    assert same and snap["open"]["n"] == 1
    assert snap["investigations"][0]["decision"] == "rejected" and snap["investigations"][0]["open"]


@pytest.mark.parametrize("same_checkout", [True, False],
                         ids=["the amount grew", "the cause changed"])
def test_a_fix_that_new_records_overtook_is_not_applied(run, same_checkout):  # noqa: F811
    async def scenario(conn):
        order_id = await solved(conn)
        first = (await one(conn, "SELECT captures->0->>'checkout' AS checkout FROM payments"))
        await stream.publish(conn, "third", stream.CAPTURED, order_id, {
            "amount_cents": 500, "fee_cents": 45, "ref": "ch_3",
            "checkout": first["checkout"] if same_checkout else "chk_other"}, SEC(NOW))
        await stream.consume(conn, SEC(NOW))
        before = await balances(conn)
        with pytest.raises(review.Refused, match="Investigate it again"):
            await review.decide(conn, order_id, True, SEC(NOW))
        await stream.consume(conn, SEC(NOW))
        unchanged = before == await balances(conn)
        await review.request(conn, order_id, SEC(NOW))
        return unchanged, await one(conn, "SELECT * FROM investigations")
    unchanged, again = run(scenario)
    assert unchanged and again["status"] == "queued"


def test_asking_the_processor_does_not_close_the_case_until_the_money_arrives(run):  # noqa: F811
    async def scenario(conn):
        order_id = await solved(conn, faults.PAYOUT_LOST)
        await review.decide(conn, order_id, True, SEC(NOW))
        await stream.consume(conn, SEC(NOW))
        waiting = await snapshot.build(conn)
        await play(conn, NOW + 1, NOW + 4)
        return waiting, await snapshot.build(conn)
    waiting, paid = run(scenario)
    assert waiting["open"]["n"] == 1 and waiting["investigations"][0]["open"]
    assert paid["open"]["n"] == 0 and paid["payments"][0]["status"] == "matched"


def test_a_stray_credit_can_only_be_claimed_once(run):  # noqa: F811
    async def scenario(conn):
        order_id = await solved(conn, faults.PAYOUT_MISDIRECTED)
        await review.decide(conn, order_id, True, SEC(NOW))
        await stream.consume(conn, SEC(NOW))
        return order_id, await one(conn, "SELECT claimed_by FROM records WHERE claimed_by IS NOT NULL")
    order_id, record = run(scenario)
    assert record["claimed_by"] == order_id


def test_a_payout_already_on_its_way_is_not_sent_twice(run):  # noqa: F811
    async def scenario(conn):
        order_id = await simulator.create_payment(conn, SEC(0), late=True)
        await play(conn, 0, 9)
        await simulator.processor_sends_payout(conn, SEC(9), order_id)
        await play(conn, 10, NOW)
        return await one(conn, "SELECT jsonb_array_length(settlements) AS n, status FROM payments")
    assert run(scenario) == {"n": 1, "status": "matched"}


def test_a_case_is_investigated_once_and_only_while_open(run):  # noqa: F811
    async def scenario(conn):
        order_id = await broken_payment(conn, faults.CHARGE_RETRIED)
        await review.request(conn, order_id, SEC(NOW))
        with pytest.raises(review.Refused, match="already been investigated"):
            await review.request(conn, order_id, SEC(NOW))
        with pytest.raises(review.Refused, match="already closed"):
            await review.request(conn, "ord_nothing", SEC(NOW))
        await review.recover(conn)
        return await one(conn, "SELECT status, error FROM investigations")
    assert run(scenario) == {"status": "failed", "error": "The server restarted."}


def test_failed_cases_never_crowd_out_the_good_ones(run):  # noqa: F811
    async def scenario(conn):
        good = await solved(conn)
        await conn.execute(
            """INSERT INTO investigations (order_id, symptom, mismatch, impact_cents, status,
                                           requested_at, finished_at)
               SELECT 'ord_failed_' || n, 'wrong_fee', '[]', 1, 'failed',
                      now(), now() - n * interval '1 minute' FROM generate_series(1, 9) n""")
        return good, [i["order_id"] for i in (await snapshot.build(conn))["investigations"]]
    good, shown = run(scenario)
    assert shown == ["ord_failed_1", good]


def test_past_investigations_survive_a_clear_out(run):  # noqa: F811
    async def scenario(conn):
        await solved(conn)
        await ai.reserve(conn, "ord_1", 10, SEC(NOW))
        await db.clear_demo_data(conn)
        return await snapshot.build(conn), await ai.used(conn, SEC(NOW + 1))
    snap, used = run(scenario)
    saved = snap["investigations"][0]
    assert saved["finding"]["cause"] == saved["actual_cause"] == faults.CHARGE_RETRIED
    assert not saved["open"] and snap["payments"] == []
    assert used["requests"] == 1
