"""The faults must be fair: solvable from the records, unless the clue is missing."""
import pytest

from app import faults, stream
from app.matching import foreign_card_fee
from app.simulator import mistype, plan
from tests.test_pipeline import SEC, T0, run, url  # noqa: F401

ORDER = "ord_12345678"


def facts(cause, hidden=False):
    events = plan(ORDER, 10_000, cause, clue_hidden=hidden)
    charges = [d for _, t, _, d in events if t == stream.CAPTURED]
    return {
        "same_checkout": len({c.get("checkout") for c in charges}) == 1,
        "checkout_known": all("checkout" in c for c in charges),
        "country": charges[0].get("card_country"),
        "fee": charges[0]["fee_cents"],
        "types": {t for _, t, _, _ in events} & set(stream.RECORDS),
        "sent": [d["amount_cents"] for _, t, _, d in events if t == stream.PAYOUT_SENT],
        "received": [d["amount_cents"] for _, t, _, d in events if t == stream.SETTLED],
    }


def test_clues_tell_causes_apart():
    assert facts(faults.CHARGE_RETRIED)["same_checkout"]
    assert not facts(faults.SECOND_PURCHASE)["same_checkout"]

    assert facts(faults.FEE_OVERCHARGED)["country"] == "US"
    abroad = facts(faults.FOREIGN_CARD)
    assert abroad["country"] != "US" and abroad["fee"] == foreign_card_fee(10_000)

    assert facts(faults.PAYOUT_LOST)["types"] == {stream.PAYOUT_SENT}
    assert facts(faults.PAYOUT_HELD)["types"] == {stream.PAYOUT_HELD}
    assert facts(faults.PAYOUT_MISDIRECTED)["types"] == {
        stream.PAYOUT_SENT, stream.UNMATCHED_CREDIT}

    refund, bank = facts(faults.UNREPORTED_REFUND), facts(faults.BANK_FEE)
    assert stream.REFUNDED in refund["types"] and refund["sent"] == refund["received"]
    assert stream.REFUNDED not in bank["types"] and bank["sent"] > bank["received"]


def test_hidden_clues_leave_causes_looking_alike():
    lost, held = facts(faults.PAYOUT_LOST, True), facts(faults.PAYOUT_HELD, True)
    assert lost["types"] == held["types"] == set()
    assert facts(faults.PAYOUT_MISDIRECTED, True)["types"] == facts(faults.PAYOUT_LOST)["types"]
    for cause in (faults.CHARGE_RETRIED, faults.SECOND_PURCHASE):
        assert not facts(cause, True)["checkout_known"]
    for cause in (faults.FEE_OVERCHARGED, faults.FOREIGN_CARD):
        assert facts(cause, True)["country"] is None


@pytest.mark.parametrize("ref", [ORDER, "ord_11111111", "ord_aaaaaaab"])
def test_mistyped_reference_is_never_the_real_one(ref):
    assert all(mistype(ref) != ref for _ in range(50))


def test_unmatched_credit_is_booked_once_and_creates_no_payment(run):  # noqa: F811
    async def scenario(conn):
        for _ in range(2):
            await stream.publish(conn, "e1", stream.UNMATCHED_CREDIT, "ord_x",
                                 {"amount_cents": 500, "ref": "po"}, T0)
            await stream.consume(conn, SEC(1))

        async def rows(sql):
            return await (await conn.execute(sql)).fetchall()
        return (await rows("SELECT account, amount_cents FROM postings ORDER BY account"),
                await rows("SELECT reference FROM records"),
                await rows("SELECT * FROM payments"))
    postings, records, payments = run(scenario)
    assert [tuple(p.values()) for p in postings] == [("bank_cash", 500), ("suspense", -500)]
    assert records == [{"reference": "ord_x"}] and payments == []
