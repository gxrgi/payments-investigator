"""The daily limit has to hold whatever the AI service does. Groq is faked here."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from app import ai, config
from tests.test_pipeline import SEC, T0, one, run, url  # noqa: F401

MESSAGE = {"role": "assistant", "content": "hello"}


def ok(tokens=700):
    return httpx.Response(200, json={"choices": [{"message": MESSAGE}],
                                     "usage": {"total_tokens": tokens}})


def error(status, code="some_code", **headers):
    return httpx.Response(status, headers=headers, json={"error": {
        "message": "Limit reached in organization org_secret", "code": code}})


class Groq:
    """Gives these replies in order, and remembers what it was sent."""

    def __init__(self, *replies):
        self.replies, self.requests, self.waits = list(replies), [], []

    def __call__(self, request):
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def sleep(self, seconds):
        self.waits.append(seconds)

    async def ask(self, conn, now=T0):
        @asynccontextmanager
        async def connect():
            yield conn

        async def on_wait(_):
            pass
        self.helper = ai.Assistant(connect, "test-key", transport=httpx.MockTransport(self),
                                   clock=lambda: now, sleep=self.sleep)
        try:
            return await self.helper.ask("ord_1", [{"role": "user", "content": "hi"}], [], on_wait)
        finally:
            await self.helper.close()


def test_real_usage_replaces_the_reservation(run):  # noqa: F811
    groq = Groq(ok(tokens=700))

    async def scenario(conn):
        return await groq.ask(conn), await ai.used(conn, SEC(1))
    message, used = run(scenario)
    assert message == MESSAGE
    assert used == {"requests": 1, "tokens": 700}
    sent = json.loads(groq.requests[0].content)
    assert sent["model"] == config.AI_MODEL
    assert sent["max_completion_tokens"] == ai.MAX_ANSWER_TOKENS
    assert groq.requests[0].headers["authorization"] == "Bearer test-key"


def test_no_request_is_sent_once_the_day_is_used_up(run, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "AI_REQUESTS_PER_DAY", 2)
    groq = Groq(ok(), ok(), ok())

    async def scenario(conn):
        await groq.ask(conn, T0)
        await groq.ask(conn, SEC(1))
        with pytest.raises(ai.AiError, match="allowance is used up"):
            await groq.ask(conn, SEC(2))
        blocked = len(groq.requests)
        await groq.ask(conn, T0 + timedelta(hours=24, seconds=0.5))  # The first one has expired.
        return blocked
    assert run(scenario) == 2 and len(groq.requests) == 3


def test_a_request_that_might_go_over_on_tokens_is_not_sent(run, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "AI_TOKENS_PER_DAY", ai.MAX_ANSWER_TOKENS)
    groq = Groq(ok())

    async def scenario(conn):
        with pytest.raises(ai.AiError, match="allowance is used up"):
            await groq.ask(conn)
    run(scenario)
    assert groq.requests == []


def test_only_one_of_two_rivals_gets_the_last_place(run, url, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "AI_REQUESTS_PER_DAY", 1)

    async def scenario(conn):
        async with await psycopg.AsyncConnection.connect(
                url, row_factory=dict_row, autocommit=True) as other:
            return await asyncio.gather(*(ai.reserve(c, "ord_1", 10, T0) for c in (conn, other)),
                                        return_exceptions=True), await ai.used(conn, SEC(1))
    results, used = run(scenario)
    assert sorted(type(r).__name__ for r in results) == ["AiError", "int"]
    assert used["requests"] == 1


def test_waits_when_asked_to_slow_down(run):  # noqa: F811
    groq = Groq(error(429, **{"retry-after": "7"}), ok(500))

    async def scenario(conn):
        return await groq.ask(conn), await ai.used(conn, SEC(1))
    message, used = run(scenario)
    assert message == MESSAGE and groq.waits == [7]
    assert used == {"requests": 1, "tokens": 500}  # Being turned away used nothing.


@pytest.mark.parametrize("replies, message", [
    ([error(429, **{"retry-after": "864"})], "allowance is used up"),
    ([error(401, "invalid_api_key")], "refused"),
    ([error(503)] * ai.ATTEMPTS, "busy"),
    ([httpx.ReadTimeout("slow")] * ai.ATTEMPTS, "busy"),
], ids=["Groq's own daily limit", "bad key", "Groq is down", "no answer"])
def test_failures_stop_and_never_repeat_what_groq_said(run, replies, message):  # noqa: F811
    async def scenario(conn):
        with pytest.raises(ai.AiError, match=message) as e:
            await Groq(*replies).ask(conn)
        return str(e.value)
    assert "org_secret" not in run(scenario)


def test_groq_saying_no_beats_our_own_count(run):  # noqa: F811
    groq = Groq(error(429, **{"retry-after": "864"}))

    async def scenario(conn):
        with pytest.raises(ai.AiError):
            await groq.ask(conn)
        return [await groq.helper.cases_left(conn, SEC(s)) for s in (863, 865)]
    blocked, later = run(scenario)
    assert blocked == 0 and later > 0


def test_a_request_without_an_answer_still_counts(run):  # noqa: F811
    async def scenario(conn):
        await Groq(httpx.ReadTimeout("slow"), ok(700)).ask(conn)
        return await ai.used(conn, SEC(1))
    used = run(scenario)
    assert used["requests"] == 2 and used["tokens"] > 700 + ai.MAX_ANSWER_TOKENS


@pytest.mark.parametrize("status, code", [
    (400, "tool_use_failed"), (400, "output_parse_failed"), (422, "anything")])
def test_a_garbled_answer_is_reported_as_such(run, status, code):  # noqa: F811
    async def scenario(conn):
        with pytest.raises(ai.Garbled):
            await Groq(error(status, code)).ask(conn)
    run(scenario)


def test_cases_left_only_promises_what_is_sure_to_finish(run):  # noqa: F811
    async def scenario(conn):
        full = await ai.cases_left(conn, T0)
        for _ in range(config.AI_REQUESTS_PER_DAY - config.AI_REQUESTS_PER_CASE):
            await ai.reserve(conn, "ord_1", 10, T0)
        one_left = await ai.cases_left(conn, SEC(1))
        await ai.reserve(conn, "ord_1", 10, T0)
        return full, one_left, await ai.cases_left(conn, SEC(1))
    full, one_left, none_left = run(scenario)
    assert full == min(config.AI_REQUESTS_PER_DAY // config.AI_REQUESTS_PER_CASE,
                       config.AI_TOKENS_PER_DAY // config.AI_TOKENS_PER_CASE)
    assert (one_left, none_left) == (1, 0)
