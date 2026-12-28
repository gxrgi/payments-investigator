"""Talks to the AI model, and never lets it go over the daily allowance.

Every request is reserved in the database at its largest possible size before it is sent,
so a crash or a burst of visitors can't overspend. The real size replaces the reservation
once it is known.
"""
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

import httpx
from opentelemetry.trace import SpanKind
from psycopg import AsyncConnection

from . import config, telemetry

log = logging.getLogger("payments.ai")

GROQ = "https://api.groq.com/openai/v1"
MAX_ANSWER_TOKENS = 1_500
LONGEST_WAIT = 65.0  # seconds. The per-minute limit always clears within this.
ATTEMPTS = 4
_ALLOWANCE_LOCK = 7302


class AiError(Exception):
    """Visitors see this message, so it never repeats what the provider said."""


class Garbled(Exception):
    """The model wrote something that could not be read. Asking again usually works."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def used(conn: AsyncConnection, now: datetime) -> dict:
    """What the last 24 hours used. Groq refills its allowance bit by bit through the day,
    so counting a full day back is always at least as strict."""
    cur = await conn.execute(
        """SELECT count(*) AS requests, COALESCE(sum(tokens), 0)::bigint AS tokens
           FROM ai_requests WHERE at > %s""", (now - timedelta(hours=24),))
    return await cur.fetchone()


async def cases_left(conn: AsyncConnection, now: datetime) -> int:
    """How many more cases are sure to finish today, after the ones already waiting."""
    spent = await used(conn, now)
    waiting = (await (await conn.execute(
        "SELECT count(*) AS n FROM investigations WHERE status IN ('queued', 'running')"
    )).fetchone())["n"]
    fit = min((config.AI_REQUESTS_PER_DAY - spent["requests"]) // config.AI_REQUESTS_PER_CASE,
              (config.AI_TOKENS_PER_DAY - spent["tokens"]) // config.AI_TOKENS_PER_CASE)
    return max(0, fit - waiting)


async def reserve(conn: AsyncConnection, order_id: str, tokens: int, now: datetime) -> int:
    async with conn.transaction():
        # One reservation at a time, or two could both take the last place.
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_ALLOWANCE_LOCK,))
        spent = await used(conn, now)
        if (spent["requests"] >= config.AI_REQUESTS_PER_DAY
                or spent["tokens"] + tokens > config.AI_TOKENS_PER_DAY):
            raise AiError("Today's free AI allowance is used up.")
        cur = await conn.execute(
            "INSERT INTO ai_requests (at, order_id, tokens) VALUES (%s, %s, %s) RETURNING id",
            (now, order_id, tokens))
        return (await cur.fetchone())["id"]


class Assistant:
    """`connect` opens a database connection. None is held while waiting for the model."""

    def __init__(self, connect: Callable, key: str, model: str = config.AI_MODEL,
                 transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], datetime] = utcnow,
                 sleep: Callable[[float], Awaitable] = asyncio.sleep) -> None:
        self.model = model
        self._connect, self._clock, self._sleep = connect, clock, sleep
        self._used_up_until: datetime | None = None  # set when Groq itself says so
        self._http = httpx.AsyncClient(base_url=GROQ, timeout=30, transport=transport,
                                       headers={"Authorization": f"Bearer {key}"})

    async def close(self) -> None:
        await self._http.aclose()

    async def cases_left(self, conn: AsyncConnection, now: datetime) -> int:
        """Our own count, unless Groq has already said the day is used up."""
        if self._used_up_until and now < self._used_up_until:
            return 0
        return await cases_left(conn, now)

    async def ask(self, order_id: str, messages: list[dict], tools: list[dict],
                  on_wait: Callable[[float], Awaitable]) -> dict:
        """Send the conversation and return the model's next message."""
        body = {"model": self.model, "messages": messages, "tools": tools, "temperature": 0.2,
                "reasoning_effort": "low", "max_completion_tokens": MAX_ANSWER_TOKENS}
        # Record ids can take a token for every two characters. Assume the worst.
        largest = len(json.dumps([messages, tools])) // 2 + MAX_ANSWER_TOKENS

        for _ in range(ATTEMPTS):
            async with self._connect() as conn:
                request_id = await reserve(conn, order_id, largest, self._clock())
            try:
                r = await self._send(body)
            except httpx.TransportError as e:
                # Groq may have answered before the line dropped, so the reservation stays.
                log.warning("Groq did not answer: %s", type(e).__name__)
                await self._sleep(2)
                continue

            if r.status_code == 200:
                data = r.json()
                await self._settle(request_id, data["usage"]["total_tokens"])
                return data["choices"][0]["message"]

            if r.status_code == 429:
                # Turned away, so nothing was used.
                async with self._connect() as conn:
                    await conn.execute("DELETE FROM ai_requests WHERE id = %s", (request_id,))
                wait = float(r.headers.get("retry-after", 5))
                if wait > LONGEST_WAIT:
                    self._used_up_until = self._clock() + timedelta(seconds=wait)
                    raise AiError("Today's free AI allowance is used up.")
                await on_wait(wait)
                await self._sleep(wait)
                continue

            if r.status_code >= 500:
                await self._settle(request_id, 0)
                await self._sleep(2)
                continue

            # Provider messages can contain account details, so log only the code.
            code = _error_code(r)
            if r.status_code == 422 or code in ("tool_use_failed", "output_parse_failed"):
                raise Garbled
            log.error("Groq refused a request: HTTP %s %s", r.status_code, code)
            raise AiError("The AI service refused the request.")
        raise AiError("The AI service is busy. Try again in a minute.")

    async def _send(self, body: dict) -> httpx.Response:
        """One request, traced under the names that monitoring tools expect for AI calls."""
        with telemetry.tracer.start_as_current_span(
                f"chat {self.model}", kind=SpanKind.CLIENT,
                attributes={"gen_ai.operation.name": "chat", "gen_ai.provider.name": "groq",
                            "gen_ai.request.model": self.model}) as span:
            r = await self._http.post("/chat/completions", json=body)
            span.set_attribute("http.response.status_code", r.status_code)
            if r.status_code == 200:
                used = r.json()["usage"]
                span.set_attributes({"gen_ai.usage.input_tokens": used.get("prompt_tokens", 0),
                                     "gen_ai.usage.output_tokens": used.get("completion_tokens", 0)})
                telemetry.ai_tokens.add(used["total_tokens"])
            return r

    async def _settle(self, request_id: int, tokens: int) -> None:
        async with self._connect() as conn:
            await conn.execute("UPDATE ai_requests SET tokens = %s WHERE id = %s",
                               (tokens, request_id))


def _error_code(r: httpx.Response) -> str:
    try:
        return str(r.json()["error"].get("code"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return "unknown"
