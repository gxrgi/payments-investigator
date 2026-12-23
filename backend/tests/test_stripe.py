"""Stripe is replaced by a small local server, so these need no account."""
import asyncio
import hashlib
import hmac
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

import pytest
from fastapi import HTTPException

from app import simulator, snapshot, stream
from app import stripe_processor as sp

from .test_pipeline import SEC, T0, one, run, url  # noqa: F401  (fixtures)

SECRET = "whsec_test"


class FakeGateway:
    def __init__(self, fee_ready=True):
        self.fee_ready, self.charges = fee_ready, {}

    async def charge(self, order_id, amount_cents):
        self.charges.setdefault(f"ch_{order_id}", {
            "id": f"ch_{order_id}", "paid": True, "amount": amount_cents,
            "metadata": {"order_id": order_id}})
        return f"ch_{order_id}"

    async def get_charge(self, charge_id):
        return {**self.charges[charge_id], "balance_transaction": "txn" if self.fee_ready else None}

    async def fee(self, _):
        amount = next(iter(self.charges.values()))["amount"]
        return simulator.contract_fee(amount)


async def settle(conn, start):
    for s in range(start, start + 8):
        await simulator.emit_due(conn, SEC(s))
        await stream.consume(conn, SEC(s))
        await stream.check_deadlines(conn, SEC(s))


def test_lost_webhook_is_recovered_by_lookup(run):  # noqa: F811
    async def scenario(conn):
        gw = FakeGateway()
        await sp.place_order(conn, T0)
        await sp.advance(conn, gw, SEC(1))
        await sp.advance(conn, gw, SEC(6))
        await settle(conn, 6)
        return await snapshot.build(conn)
    snap = run(scenario)
    assert snap["counts"]["matched"] == 1 and snap["ledger_sum_cents"] == 0
    assert snap["payments"][0]["source"] == "stripe"


def test_webhook_and_lookup_together_count_once(run):  # noqa: F811
    async def scenario(conn):
        gw = FakeGateway()
        order_id = await sp.place_order(conn, T0)
        await sp.advance(conn, gw, SEC(1))
        charge = await gw.get_charge(f"ch_{order_id}")
        results = [await sp.record_charge(conn, gw, charge, SEC(2)) for _ in range(3)]
        await sp.advance(conn, gw, SEC(7))
        await settle(conn, 2)
        return results, await snapshot.build(conn)
    results, snap = run(scenario)
    assert results == [True, False, False]
    assert snap["counts"] == {"pending": 0, "matched": 1, "exception": 0}


def test_waits_until_stripe_knows_the_fee(run):  # noqa: F811
    async def scenario(conn):
        gw = FakeGateway(fee_ready=False)
        await sp.place_order(conn, T0)
        await sp.advance(conn, gw, SEC(1))
        await sp.advance(conn, gw, SEC(6))
        before = await one(conn, "SELECT count(*) AS n FROM events")
        gw.fee_ready = True
        await sp.advance(conn, gw, SEC(9))
        return before["n"], (await one(conn, "SELECT count(*) AS n FROM events"))["n"]
    assert run(scenario) == (1, 2)


def test_ignores_charges_from_another_copy_of_the_app(run):  # noqa: F811
    async def scenario(conn):
        charge = {"id": "ch_x", "paid": True, "amount": 1000, "balance_transaction": "txn",
                  "metadata": {"order_id": "ord_elsewhere"}}
        return await sp.record_charge(conn, FakeGateway(), charge, T0)
    assert run(scenario) is False


def signed(event, secret=SECRET, at=None):
    body, at = json.dumps(event).encode(), at or int(time.time())
    mac = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256).hexdigest()
    return body, f"t={at},v1={mac}"


def event(type_="charge.updated", livemode=False):
    return {"id": "evt_1", "object": "event", "type": type_, "livemode": livemode,
            "data": {"object": {"id": "ch_1", "object": "charge", "amount": 1000}}}


def test_genuine_webhook_is_accepted():
    assert sp.verified_charge(*signed(event()), SECRET)["id"] == "ch_1"


@pytest.mark.parametrize("body, header", [
    signed(event(), secret="whsec_wrong"),
    signed(event(), at=int(time.time()) - 3600),
    (signed(event())[0] + b" ", signed(event())[1]),
    (b"{}", None),
], ids=["wrong secret", "replayed an hour later", "body changed", "no signature"])
def test_forged_webhook_is_rejected(body, header):
    with pytest.raises(HTTPException) as e:
        sp.verified_charge(body, header, SECRET)
    assert e.value.status_code == 400


@pytest.mark.parametrize("e", [event("customer.created"), event(livemode=True)])
def test_other_and_live_events_are_ignored(e):
    assert sp.verified_charge(*signed(e), SECRET) is None


@pytest.mark.parametrize("key", ["sk_live_abc", "rk_live_abc", "pk_test_abc", "nonsense"])
def test_only_test_keys_are_allowed(key):
    with pytest.raises(RuntimeError, match="test key"):
        sp.StripeGateway(key)


def test_real_library_sends_what_we_expect():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            seen.append((self.path, self.headers["Idempotency-Key"], form))
            self.reply({"id": "pi_1", "object": "payment_intent", "latest_charge": "ch_1"})

        def do_GET(self):
            self.reply({"id": "txn_1", "object": "balance_transaction", "fee": 59}
                       if "balance" in self.path else
                       {"id": "ch_1", "object": "charge", "metadata": {"order_id": "ord_1"}})

        def reply(self, data):
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        gw = sp.StripeGateway("sk_test_x", {"api": f"http://127.0.0.1:{server.server_port}"})

        async def go():
            return await gw.charge("ord_1", 1000), await gw.get_charge("ch_1"), await gw.fee("txn_1")
        charge_id, charge, fee = asyncio.run(go())
    finally:
        server.shutdown()
    assert (charge_id, charge["metadata"]["order_id"], fee) == ("ch_1", "ord_1", 59)
    path, key, form = seen[0]
    assert (path, key) == ("/v1/payment_intents", "ord_1")
    assert form["amount"] == ["1000"] and form["payment_method"] == ["pm_card_visa"]
    assert form["metadata[order_id]"] == ["ord_1"]
    assert form["automatic_payment_methods[allow_redirects]"] == ["never"]
    assert "payment_method_types" not in form  # Stripe rejects this outright now
