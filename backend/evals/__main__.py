"""Gives the real AI cases whose true cause we know, and keeps every answer.

    python -m evals --cases 18 --model openai/gpt-oss-120b

Needs GROQ_API_KEY in backend/.env. The free plan allows about 35 cases a day for each model, and
the live website shares them. So each run adds to the saved results and goes on from there:
every cause once with complete records, once with the telling record missing, and round again.
"""
import argparse
import asyncio
import json
import os
import random
import tempfile
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from itertools import count, islice, product
from pathlib import Path

import pgserver
import psycopg
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from psycopg.rows import dict_row

from app import ai, config, db, faults, investigator, review, simulator, stream

BACKEND = Path(__file__).parent.parent
RESULTS = BACKEND.parent / "frontend" / "data" / "ai.json"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
ASKED_AT = 20  # seconds after the order, when even a late payout would have arrived


def cases(done: list[dict]):
    """Every case in a fixed order, skipping those already answered."""
    answered = {(d["round"], d["cause"], d["record_missing"]) for d in done}
    for round_ in count(1):
        for missing, cause in product((False, True), faults.CAUSES):
            if (round_, cause, missing) not in answered:
                yield round_, cause, missing


async def investigate(conn, assistant: ai.Assistant, spans: InMemorySpanExporter,
                      round_: int, cause: str, missing: bool) -> dict:
    @asynccontextmanager
    async def connect():
        yield conn

    def at(seconds: int) -> datetime:
        return START + timedelta(seconds=seconds)

    await db.clear_demo_data(conn)
    await conn.execute("DELETE FROM investigations")
    order_id = await simulator.create_payment(conn, at(0), cause, clue_hidden=missing)
    for s in range(ASKED_AT + 1):
        await simulator.emit_due(conn, at(s))
        await stream.consume(conn, at(s))
        await stream.check_deadlines(conn, at(s))
    await review.request(conn, order_id, at(ASKED_AT))
    spans.clear()
    await investigator.run(connect, assistant, order_id, clock=lambda: at(ASKED_AT))

    found = await (await conn.execute("SELECT * FROM investigations")).fetchone()
    work = [s for s in spans.get_finished_spans() if s.name.startswith(("chat", "execute_tool"))]
    asked = [s for s in work if s.attributes.get("http.response.status_code") == 200]
    answer = found["finding"]["cause"] if found["finding"] else None
    return {
        "round": round_, "cause": cause, "record_missing": missing, "answer": answer,
        "result": "failed" if answer is None else "unsure" if answer == investigator.CANNOT_TELL
                  else "right" if answer == cause else "wrong",
        "sent_back": sum(step.startswith("Answer sent back") for step in found["steps"]),
        "requests": len(asked),
        "input_tokens": sum(s.attributes["gen_ai.usage.input_tokens"] for s in asked),
        "output_tokens": sum(s.attributes["gen_ai.usage.output_tokens"] for s in asked),
        # Leaves out waiting for the free plan's limit per minute.
        "seconds": round(sum(s.end_time - s.start_time for s in work) / 1e9, 2),
        "date": str(date.today()),
    }


async def main() -> None:
    parser = argparse.ArgumentParser(prog="evals", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", type=int, default=18)
    parser.add_argument("--model", default=config.AI_MODEL)
    parser.add_argument("--pause", type=float, default=15, help="seconds between cases")
    args = parser.parse_args()

    key = next((line.partition("=")[2].strip().strip("\"'")
                for line in (BACKEND / ".env").read_text().splitlines()
                if line.startswith("GROQ_API_KEY=")), "") or os.environ.get("GROQ_API_KEY", "")
    if not key:
        parser.error("GROQ_API_KEY is missing from backend/.env")

    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    trace.set_tracer_provider(provider)

    saved = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    done = saved.setdefault(args.model, [])
    with tempfile.TemporaryDirectory() as folder:
        postgres = pgserver.get_server(folder)
        try:
            async with await psycopg.AsyncConnection.connect(
                    postgres.get_uri(), row_factory=dict_row, autocommit=True) as conn:
                await db.migrate(conn)

                @asynccontextmanager
                async def connect():
                    yield conn
                assistant = ai.Assistant(connect, key, args.model)
                for i, (round_, cause, missing) in enumerate(islice(cases(done), args.cases)):
                    if i:
                        await asyncio.sleep(args.pause)
                    random.seed(f"{round_} {cause} {missing}")  # The same amounts for every model.
                    row = await investigate(conn, assistant, spans, round_, cause, missing)
                    if row["result"] == "failed" and not row["requests"]:
                        print("Stopped: the AI service gave no answer. Try again later.")
                        break
                    done.append(row)
                    RESULTS.parent.mkdir(exist_ok=True)
                    RESULTS.write_text(json.dumps(saved, indent=1) + "\n")
                    print("{result:6} {cause} {gap}-> {answer} in {seconds} s, {requests} requests, "
                          "{tokens} tokens".format(**row, gap="(record missing) " if missing else "",
                                                   tokens=row["input_tokens"] + row["output_tokens"]),
                          flush=True)
                await assistant.close()
        finally:
            postgres.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
