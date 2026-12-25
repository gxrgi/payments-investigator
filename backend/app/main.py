import asyncio
import json
import logging
import random
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from . import (ai, config, db, faults, investigator, review, simulator, snapshot, stream,
               stripe_processor)

log = logging.getLogger("payments")


class Hub:
    """Holds the latest snapshot and wakes every connected dashboard."""

    def __init__(self) -> None:
        self.viewers = 0
        self.latest: str | None = None
        self.version = 0
        self.changed = asyncio.Condition()
        self.watched = asyncio.Event()
        self.migrated = asyncio.Event()

    async def broadcast(self, data: dict) -> None:
        async with self.changed:
            self.latest = json.dumps(data, default=str)
            self.version += 1
            self.changed.notify_all()


class RateLimit:
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit: int) -> bool:
        now = time.monotonic()
        for k in [k for k, q in self.hits.items() if not q or now - q[-1] > self.seconds]:
            del self.hits[k]
        q = self.hits[key]
        while q and now - q[0] > self.seconds:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


async def tick(conn) -> None:
    """One step of the world. The order matters: after a pause, overdue payouts are
    delivered before deadlines are checked, so a nap never looks like missing money."""
    now = datetime.now(timezone.utc)
    await simulator.background_traffic(conn, now)
    await simulator.emit_due(conn, now)
    while await stream.consume(conn, now) == 200:
        pass
    await stream.check_deadlines(conn, now)
    await review.score(conn)


async def worker(app: FastAPI) -> None:
    hub, pool = app.state.hub, app.state.pool
    while True:
        # Sleep until someone is watching. This keeps the free database free.
        await hub.watched.wait()
        started = time.monotonic()
        try:
            async with pool.connection() as conn:
                if not hub.migrated.is_set():
                    await db.migrate(conn)
                    await review.recover(conn)
                    hub.migrated.set()
                await tick(conn)
                data = await snapshot.build(conn)
                helper = app.state.ai
                data["ai"] = {"cases_left": await helper.cases_left(conn, datetime.now(timezone.utc)),
                              "model": helper.model} if helper else None
                if sum(data["counts"].values()) > config.MAX_PAYMENTS:
                    await db.clear_demo_data(conn)
            await hub.broadcast(data)
        except Exception:
            log.exception("tick failed; retrying")
            await asyncio.sleep(2)
        await asyncio.sleep(max(0.05, config.TICK_SECONDS - (time.monotonic() - started)))


async def stripe_worker(app: FastAPI) -> None:
    """Separate from the main loop so a slow Stripe call never freezes the dashboard."""
    hub, pool, stripe = app.state.hub, app.state.pool, app.state.stripe
    await hub.migrated.wait()
    next_order = 0.0
    while True:
        await hub.watched.wait()
        try:
            async with pool.connection() as conn:
                if time.monotonic() >= next_order:
                    next_order = time.monotonic() + config.STRIPE_ORDER_EVERY_SECONDS
                    await stripe_processor.place_order(conn, datetime.now(timezone.utc))
                await stripe_processor.advance(conn, stripe, datetime.now(timezone.utc))
        except Exception:
            log.exception("stripe step failed; retrying")
            await asyncio.sleep(5)
        await asyncio.sleep(1)


async def ai_worker(app: FastAPI) -> None:
    """One case at a time, because the free AI plan has a small limit per minute."""
    while True:
        order_id = await app.state.cases.get()
        try:
            await investigator.run(app.state.pool.connection, app.state.ai, order_id)
        except Exception:
            log.exception("could not save the investigation of %s", order_id)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not config.DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not set")
    app.state.hub = Hub()
    app.state.limits = RateLimit(seconds=60)
    app.state.daily_limits = RateLimit(seconds=24 * 3600)
    app.state.pool = db.make_pool(config.DATABASE_URL)
    await app.state.pool.open()
    app.state.stripe = (stripe_processor.StripeGateway(config.STRIPE_SECRET_KEY)
                        if config.STRIPE_SECRET_KEY else None)
    app.state.cases = asyncio.Queue()
    app.state.ai = (ai.Assistant(app.state.pool.connection, config.GROQ_API_KEY)
                    if config.GROQ_API_KEY else None)
    tasks = [asyncio.create_task(worker(app))]
    if app.state.stripe:
        tasks.append(asyncio.create_task(stripe_worker(app)))
    if app.state.ai:
        tasks.append(asyncio.create_task(ai_worker(app)))
    yield
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if app.state.ai:
        await app.state.ai.close()
    await app.state.pool.close()


app = FastAPI(title="Payments investigator", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=config.ALLOWED_ORIGINS,
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type"])


@app.exception_handler(review.Refused)
async def refused(_: Request, reason: review.Refused) -> JSONResponse:
    return JSONResponse({"detail": str(reason)}, status_code=409)


@app.get("/health")
async def health() -> dict:
    # Deliberately skips the database, so health checks do not wake it.
    return {"ok": True}


@app.get("/api/stream")
async def live(request: Request) -> StreamingResponse:
    hub: Hub = request.app.state.hub

    async def feed():
        hub.viewers += 1
        hub.watched.set()
        seen = 0
        try:
            while True:
                message = ": keep-alive\n\n"
                try:
                    async with asyncio.timeout(10):
                        async with hub.changed:
                            await hub.changed.wait_for(lambda: hub.version > seen)
                            seen = hub.version
                            message = f"data: {hub.latest}\n\n"
                except TimeoutError:
                    pass
                yield message
        finally:
            hub.viewers -= 1
            if hub.viewers == 0:
                hub.watched.clear()

    return StreamingResponse(feed(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request) -> dict:
    if not (request.app.state.stripe and config.STRIPE_WEBHOOK_SECRET):
        raise HTTPException(404, "Stripe is not connected")
    # The signature covers the exact bytes, so verify before parsing.
    charge = stripe_processor.verified_charge(
        await request.body(), request.headers.get("stripe-signature"),
        config.STRIPE_WEBHOOK_SECRET)
    if charge:
        async with request.app.state.pool.connection() as conn:
            await stripe_processor.record_charge(
                conn, request.app.state.stripe, charge, datetime.now(timezone.utc))
    return {"received": True}


def visitor(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def require_dashboard(request: Request) -> None:
    hub: Hub = request.app.state.hub
    if not (hub.watched.is_set() and hub.migrated.is_set()):
        raise HTTPException(409, "Open the dashboard first")


class FaultRequest(BaseModel):
    kind: Literal["duplicate_charge", "missing_settlement", "wrong_fee", "surprise"]


@app.post("/api/faults", status_code=201)
async def break_something(body: FaultRequest, request: Request) -> dict:
    require_dashboard(request)
    limits: RateLimit = request.app.state.limits
    if not (limits.allow(f"faults:{visitor(request)}", config.FAULTS_PER_MINUTE_PER_VISITOR)
            and limits.allow("total", config.FAULTS_PER_MINUTE_TOTAL)):
        raise HTTPException(429, "That's a lot of broken payments. Try again in a minute.")
    surprise = body.kind == "surprise"
    cause = random.choice(faults.CAUSES) if surprise else faults.BUTTONS[body.kind]
    async with request.app.state.pool.connection() as conn:
        order_id = await simulator.create_payment(
            conn, datetime.now(timezone.utc), cause, by_visitor=True,
            clue_hidden=surprise and simulator.hide_clue())
    # Never say which cause was picked: finding it is the point.
    return {"order_id": order_id}


class CaseRequest(BaseModel):
    order_id: str


@app.post("/api/investigations", status_code=202)
async def investigate(body: CaseRequest, request: Request) -> dict:
    state, now = request.app.state, datetime.now(timezone.utc)
    if state.ai is None:
        raise HTTPException(404, "The AI investigator is switched off")
    require_dashboard(request)
    async with state.pool.connection() as conn, conn.transaction():
        if not await state.ai.cases_left(conn, now):
            raise HTTPException(429, "Today's free AI allowance is used up. Try again later.")
        await review.request(conn, body.order_id, now)
        # Checked last, so a refused case never costs a visitor one of theirs. Raising
        # takes the request back.
        if not state.daily_limits.allow(visitor(request), config.AI_CASES_PER_DAY_PER_VISITOR):
            raise HTTPException(429, "You've used your AI investigations for today.")
    state.cases.put_nowait(body.order_id)
    return {"order_id": body.order_id}


class Decision(BaseModel):
    approve: bool


@app.post("/api/investigations/{order_id}/decision")
async def decide(order_id: str, body: Decision, request: Request) -> dict:
    require_dashboard(request)
    if not request.app.state.limits.allow(f"decisions:{visitor(request)}",
                                          config.DECISIONS_PER_MINUTE_PER_VISITOR):
        raise HTTPException(429, "Too many decisions at once. Try again in a minute.")
    async with request.app.state.pool.connection() as conn:
        await review.decide(conn, order_id, body.approve, datetime.now(timezone.utc))
    return {"order_id": order_id}
