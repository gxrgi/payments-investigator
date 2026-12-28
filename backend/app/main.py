import asyncio
import logging
import random
import threading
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
               stripe_processor, telemetry)
from .feed import Feed

log = logging.getLogger("payments")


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


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def tick(conn, waits: telemetry.Waits, awake_since: datetime) -> None:
    """One step of the world. The order matters: after a pause, overdue payouts are
    delivered before deadlines are checked, so a nap never looks like missing money."""
    now = utcnow()
    with telemetry.step("simulate"):
        await simulator.background_traffic(conn, now)
    with telemetry.step("publish"):
        await simulator.emit_due(conn, now)
    with telemetry.step("check") as span:
        checked, full = 0, True
        while full:
            events = await stream.consume(conn, now)
            for event in events:
                # Nobody was waiting while the server slept, so a nap does not count.
                waits.add((utcnow() - max(event["occurred_at"], awake_since)).total_seconds())
            checked, full = checked + len(events), len(events) == stream.BATCH
        span.set_attribute("events", checked)
    with telemetry.step("deadlines"):
        await stream.check_deadlines(conn, now)
    await review.score(conn)


async def prepare(app: FastAPI, conn) -> None:
    """Bring the database tables up to date, once after each start."""
    async with app.state.preparing:
        if not app.state.ready.is_set():
            await db.migrate(conn)
            await review.recover(conn)
            app.state.ready.set()


async def worker(app: FastAPI) -> None:
    feed, pool = app.state.feed, app.state.pool
    awake_since, measuring = utcnow(), False
    while True:
        if not feed.watched.is_set():
            # Sleep until someone is watching. This keeps the free database free.
            await feed.watched.wait()
            awake_since = utcnow()
        started = time.monotonic()
        try:
            async with pool.connection() as conn:
                await prepare(app, conn)
                with telemetry.step("update"):
                    await tick(conn, app.state.waits, awake_since)
                    with telemetry.step("snapshot"):
                        data = await snapshot.build(conn)
                    helper = app.state.ai
                    data["ai"] = {"cases_left": await helper.cases_left(conn, utcnow()),
                                  "model": helper.model} if helper else None
                if sum(data["counts"].values()) > config.MAX_PAYMENTS:
                    await db.clear_demo_data(conn)
            await feed.publish(data)
            if not measuring:
                measuring = True
                threading.Thread(target=telemetry.start, args=(feed,), daemon=True).start()
        except Exception:
            log.exception("tick failed; retrying")
            telemetry.failures.add(1, {"where": "update"})
            await asyncio.sleep(2)
        await asyncio.sleep(max(0.05, config.TICK_SECONDS - (time.monotonic() - started)))


async def stripe_worker(app: FastAPI) -> None:
    """Separate from the main loop so a slow Stripe call never freezes the dashboard."""
    feed, pool, stripe = app.state.feed, app.state.pool, app.state.stripe
    await app.state.ready.wait()
    next_order = 0.0
    while True:
        await feed.watched.wait()
        try:
            async with pool.connection() as conn:
                if time.monotonic() >= next_order:
                    next_order = time.monotonic() + config.STRIPE_ORDER_EVERY_SECONDS
                    await stripe_processor.place_order(conn, utcnow())
                with telemetry.tracer.start_as_current_span("stripe"):
                    await stripe_processor.advance(conn, stripe, utcnow())
        except Exception:
            log.exception("stripe step failed; retrying")
            telemetry.failures.add(1, {"where": "stripe"})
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
            telemetry.failures.add(1, {"where": "ai"})


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not config.DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not set")
    app.state.feed = Feed()
    app.state.ready, app.state.preparing = asyncio.Event(), asyncio.Lock()
    app.state.waits = telemetry.Waits()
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


app = FastAPI(title="Payments investigator", lifespan=lifespan, telemetry={
    "logs": False, "operation_spans": False,
    # A live feed stays open for minutes, which would drown out every real request.
    "exclude": lambda scope: scope["path"] in ("/health", "/api/stream")})
app.add_middleware(CORSMiddleware, allow_origins=config.ALLOWED_ORIGINS,
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type"])


@app.exception_handler(review.Refused)
async def refused(_: Request, reason: review.Refused) -> JSONResponse:
    return JSONResponse({"detail": str(reason)}, status_code=409)


@app.get("/health")
async def health() -> dict:
    # Deliberately skips the database, so health checks do not wake it.
    return {"ok": True, "version": config.VERSION}


@app.get("/api/stream")
async def live(request: Request) -> StreamingResponse:
    return StreamingResponse(
        request.app.state.feed.watch(), media_type="text/event-stream",
        # Every browser reads gzip. "no-transform" and the last line tell proxies to pass
        # each update on at once.
        headers={"Content-Encoding": "gzip", "Cache-Control": "no-cache, no-transform",
                 "X-Accel-Buffering": "no"})


@app.get("/api/scorecard")
async def scorecard(request: Request) -> dict:
    """What the live system has done so far. The bigger tests are part of the website itself."""
    async with request.app.state.pool.connection() as conn:
        await prepare(request.app, conn)
        return {"ai": await snapshot.ai_record(conn), "waits": request.app.state.waits.summary()}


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
                conn, request.app.state.stripe, charge, utcnow())
    return {"received": True}


def visitor(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def require_dashboard(request: Request) -> None:
    if not (request.app.state.feed.watched.is_set() and request.app.state.ready.is_set()):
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
            conn, utcnow(), cause, by_visitor=True,
            clue_hidden=surprise and simulator.hide_clue())
    # Never say which cause was picked: finding it is the point.
    return {"order_id": order_id}


class CaseRequest(BaseModel):
    order_id: str


@app.post("/api/investigations", status_code=202)
async def investigate(body: CaseRequest, request: Request) -> dict:
    state, now = request.app.state, utcnow()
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
        await review.decide(conn, order_id, body.approve, utcnow())
    return {"order_id": order_id}
