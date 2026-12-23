"""Uses Stripe's test mode as the payment processor for some orders.

The shop and the bank stay simulated. Stripe reports a charge by webhook, but
webhooks can be late or lost, so we also look up any charge we haven't heard about.
Both routes end in record_charge, which counts each charge once.
"""
import logging
import random
from datetime import datetime, timedelta

import stripe
from fastapi import HTTPException
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from .simulator import new_ref
from .stream import CAPTURED, ORDER_PLACED, SETTLED, publish

log = logging.getLogger("payments.stripe")

MAX_ATTEMPTS = 5
WEBHOOK_GRACE = timedelta(seconds=5)


class StripeGateway:
    def __init__(self, key: str, base_addresses: dict | None = None) -> None:
        if not key.startswith(("sk_test_", "rk_test_")):
            raise RuntimeError("STRIPE_SECRET_KEY must be a test key; live keys are refused")
        self._api = stripe.StripeClient(key, http_client=stripe.HTTPXClient(timeout=15),
                                        base_addresses=base_addresses, max_network_retries=1).v1

    async def charge(self, order_id: str, amount_cents: int) -> str:
        """Charge Stripe's test Visa card and return the charge id."""
        intent = await self._api.payment_intents.create_async(
            {
                "amount": amount_cents,
                "currency": "usd",
                "payment_method": "pm_card_visa",
                # "never": no customer is present to follow a bank's redirect page.
                "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"},
                "confirm": True,
                "metadata": {"order_id": order_id},
            },
            # If we crash after Stripe charges but before we save the result, the
            # retry returns the same charge instead of making a second one.
            {"idempotency_key": order_id})
        return intent.latest_charge

    async def get_charge(self, charge_id: str) -> dict:
        return (await self._api.charges.retrieve_async(charge_id)).to_dict()

    async def fee(self, balance_transaction_id: str) -> int:
        txn = await self._api.balance_transactions.retrieve_async(balance_transaction_id)
        return txn.fee


def verified_charge(body: bytes, signature: str | None, secret: str) -> dict | None:
    """Return the charge in a genuine Stripe event, or None if it isn't one we use."""
    try:
        event = stripe.Webhook.construct_event(body, signature, secret)
    except (ValueError, stripe.SignatureVerificationError):
        raise HTTPException(400, "Invalid signature") from None
    if event.livemode or event.type not in ("charge.succeeded", "charge.updated"):
        return None
    return event.data.object.to_dict()


async def place_order(conn: AsyncConnection, now: datetime) -> str:
    order_id, amount = new_ref("ord"), random.randint(800, 25_000)
    async with conn.transaction():
        await conn.execute(
            "INSERT INTO stripe_orders (order_id, amount_cents, created_at) VALUES (%s, %s, %s)",
            (order_id, amount, now))
        await publish(conn, new_ref("evt"), ORDER_PLACED, order_id,
                      {"amount_cents": amount, "source": "stripe"}, now)
    return order_id


async def advance(conn: AsyncConnection, gateway: StripeGateway, now: datetime) -> None:
    """Charge new orders, then chase charges whose webhook hasn't arrived."""
    cur = await conn.execute(
        """SELECT * FROM stripe_orders WHERE captured_at IS NULL
             AND ((charge_id IS NULL AND attempts < %s)
                  OR (charge_id IS NOT NULL AND created_at < %s))
           ORDER BY created_at LIMIT 5""", (MAX_ATTEMPTS, now - WEBHOOK_GRACE))
    for order in await cur.fetchall():
        try:
            if order["charge_id"] is None:
                await conn.execute(
                    "UPDATE stripe_orders SET attempts = attempts + 1 WHERE order_id = %s",
                    (order["order_id"],))
                charge_id = await gateway.charge(order["order_id"], order["amount_cents"])
                await conn.execute("UPDATE stripe_orders SET charge_id = %s WHERE order_id = %s",
                                   (charge_id, order["order_id"]))
            else:
                await record_charge(conn, gateway, await gateway.get_charge(order["charge_id"]), now)
        except stripe.StripeError as e:
            # Authentication errors can quote part of the key, so leave their text out.
            reason = "" if isinstance(e, stripe.AuthenticationError) else e.user_message
            log.warning("Stripe call failed for %s: %s %s",
                        order["order_id"], type(e).__name__, reason)


async def record_charge(conn: AsyncConnection, gateway: StripeGateway, charge: dict,
                        now: datetime) -> bool:
    """Put a Stripe charge in the stream once, and schedule the bank's payout for it."""
    txn = charge.get("balance_transaction")
    if not (charge.get("paid") and txn):
        return False  # Stripe works out the fee a little after the charge. Wait for it.
    order_id = (charge.get("metadata") or {}).get("order_id")
    cur = await conn.execute(
        "SELECT 1 FROM stripe_orders WHERE order_id = %s AND captured_at IS NULL", (order_id,))
    if await cur.fetchone() is None:
        return False  # Already recorded, or not ours: another copy may share this account.

    fee = await gateway.fee(txn)
    amount = charge["amount"]
    async with conn.transaction():
        is_new = await publish(conn, f"stripe_{charge['id']}", CAPTURED, order_id,
                               {"amount_cents": amount, "fee_cents": fee, "ref": charge["id"]}, now)
        if is_new:
            await conn.execute(
                """INSERT INTO scheduled_events (event_id, type, order_id, payload, due_at)
                   VALUES (%s, %s, %s, %s, %s)""",
                (new_ref("evt"), SETTLED, order_id,
                 Jsonb({"amount_cents": amount - fee, "ref": new_ref("po")}),
                 now + timedelta(seconds=random.uniform(1.5, 5))))
        await conn.execute(
            "UPDATE stripe_orders SET captured_at = %s WHERE order_id = %s", (now, order_id))
    return is_new
