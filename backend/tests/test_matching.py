from datetime import datetime, timedelta, timezone

import pytest

from app.matching import Payment, contract_fee, evaluate

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
LATER = NOW + timedelta(seconds=8)


def payment(order=10_000, fees=(320,), payouts=(9_680,)):
    return Payment(order, [{"amount_cents": 10_000, "fee_cents": f, "ref": "ch"} for f in fees],
                   [{"amount_cents": a, "ref": "po"} for a in payouts], LATER)


def test_contract_fee_on_100_dollars():
    assert contract_fee(10_000) == 320


@pytest.mark.parametrize("amount", [1, 17, 999, 12_345, 24_999])
def test_fee_rounds_half_up_in_whole_cents(amount):
    from decimal import ROUND_HALF_UP, Decimal
    exact = (Decimal(amount) * Decimal("0.029")).quantize(Decimal(1), ROUND_HALF_UP)
    assert contract_fee(amount) == int(exact) + 30


@pytest.mark.parametrize("p, now, status, kind, impact", [
    (payment(), NOW, "matched", None, 0),
    (payment(order=None), NOW, "pending", None, 0),
    (payment(fees=()), NOW, "pending", None, 0),
    (payment(payouts=()), NOW, "pending", None, 0),
    (payment(payouts=()), LATER, "pending", None, 0),
    (payment(payouts=()), LATER + timedelta(seconds=1), "exception", "missing_settlement", 9_680),
    (payment(fees=(320, 320)), NOW, "exception", "duplicate_charge", 10_000),
    (payment(fees=(500,), payouts=(9_500,)), NOW, "exception", "wrong_fee", 180),
    (payment(order=9_000), NOW, "exception", "wrong_amount", 1_000),
    (payment(payouts=(9_000,)), NOW, "exception", "settlement_mismatch", 680),
])
def test_verdicts(p, now, status, kind, impact):
    v = evaluate(p, now)
    assert (v.status, v.kind, v.impact_cents) == (status, kind, impact)
