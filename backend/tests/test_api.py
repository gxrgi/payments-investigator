"""The whole path a visitor takes, through the real server. Only the AI is a stand-in."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import config, faults, main
from tests.test_investigator import PROCESSOR, Script, answer
from tests.test_pipeline import run, url  # noqa: F401


@pytest.fixture
def script(url, run, monkeypatch):  # noqa: F811
    """Settings for a quick test server. Returns the stand-in for the AI."""
    async def nothing(_):
        pass
    run(nothing)  # Start from empty tables.
    monkeypatch.setattr(config, "DATABASE_URL", url)
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-key")
    monkeypatch.setattr(config, "STRIPE_SECRET_KEY", "")
    monkeypatch.setattr(config, "TICK_SECONDS", 0.05)
    monkeypatch.setattr(config, "BACKGROUND_FAULT_RATE", 0)
    monkeypatch.setattr(config, "LATE_SETTLEMENT_RATE", 0)
    script = Script()

    async def close():
        pass
    script.close = close
    monkeypatch.setattr(main.ai, "Assistant", lambda *_: script)
    return script


@pytest.fixture
def site(script):
    with TestClient(main.app) as client:
        client.script = script
        yield client


def open_dashboard(site):
    site.portal.call(main.app.state.feed.watched.set)
    wait_for(lambda snap: True)


def wait_for(ready, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        snap = json.loads(main.app.state.feed.latest or "null")
        if snap and (found := ready(snap)):
            return found
        time.sleep(0.05)
    raise AssertionError("it never happened")


def break_payment(site):
    order_id = site.post("/api/faults", json={"kind": "duplicate_charge"}).json()["order_id"]
    wait_for(lambda s: any(e["order_id"] == order_id for e in s["exceptions"]))
    return order_id


def ask(site, order_id):
    return site.post("/api/investigations", json={"order_id": order_id})


def test_from_broken_payment_to_approved_fix(site):
    open_dashboard(site)
    order_id = break_payment(site)
    site.script.turns = [PROCESSOR, answer(faults.CHARGE_RETRIED, "R2", "R3")]
    assert ask(site, order_id).status_code == 202
    case = wait_for(lambda s: next((i for i in s["investigations"] if i["status"] == "done"), None))
    assert case["order_id"] == order_id and case["open"] and case["fix"]["do"].startswith("Refund $")
    assert ask(site, order_id).status_code == 409

    decision = site.post(f"/api/investigations/{order_id}/decision", json={"approve": True})
    assert decision.status_code == 200
    closed = wait_for(lambda s: next((e for e in s["exceptions"] if e["resolved_at"]), None))
    assert closed["resolution"].startswith("Refunded $")
    snap = wait_for(lambda s: s if s["score"]["ai_causes"]["right"] else None)
    assert snap["ai"]["model"] == "scripted" and snap["ledger_sum_cents"] == 0

    live = site.get("/api/scorecard").json()
    assert live["ai"] | {"typical_seconds": None} == {
        "cases": 1, "right": 1, "unsure": 0, "wrong": 0, "typical_seconds": None,
        "tokens_per_case": None}
    assert 0 <= live["ai"]["typical_seconds"] < 5


def test_the_scorecard_works_before_anyone_opens_the_dashboard(site):
    live = site.get("/api/scorecard")
    assert live.status_code == 200 and live.json()["waits"] is None
    assert live.json()["ai"]["cases"] == 0


def test_health_says_which_version_is_running(site):
    """Render once showed "Live" while the old version was still running."""
    assert site.get("/health").json() == {"ok": True, "version": config.VERSION}


def test_limits_turn_visitors_away_without_queueing_anything(site, monkeypatch):
    open_dashboard(site)
    order_id = break_payment(site)
    monkeypatch.setattr(config, "AI_CASES_PER_DAY_PER_VISITOR", 0)
    mine = ask(site, order_id)
    monkeypatch.setattr(config, "AI_REQUESTS_PER_DAY", config.AI_REQUESTS_PER_CASE - 1)
    everyone = ask(site, order_id)
    assert (mine.status_code, everyone.status_code) == (429, 429)
    assert "for today" in mine.json()["detail"] and "allowance" in everyone.json()["detail"]
    snap = wait_for(lambda s: s if s["ai"]["cases_left"] == 0 else None)
    assert snap["investigations"] == []


def test_refusals(site):
    assert ask(site, "ord_1").json()["detail"] == "Open the dashboard first"
    open_dashboard(site)
    assert ask(site, "ord_1").json()["detail"] == "This case is already closed."
    assert site.post("/api/investigations/ord_1/decision", json={"approve": True}).status_code == 409
    main.app.state.ai = None
    assert ask(site, "ord_1").status_code == 404
