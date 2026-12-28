"""An AI that investigates one mismatch by reading the three parties' records.

It can look records up and give an answer, nothing else. It never sees the answer key or
moves money, and ordinary code checks its answer before anyone sees it.
"""
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from . import config, faults, fixes, telemetry
from .ai import AiError, Assistant, Garbled, utcnow
from .matching import (DUPLICATE_CHARGE, MISSING_SETTLEMENT, SETTLEMENT_MISMATCH, WRONG_FEE,
                       contract_fee, foreign_card_fee, usd)
from .stream_types import (CAPTURED, PAYOUT_HELD, PAYOUT_SENT, REFUNDED, SETTLED,
                           UNMATCHED_CREDIT)

log = logging.getLogger("payments.investigator")

CANNOT_TELL = "cannot_tell"

RULES = """You investigate payments. The shop, the card processor and the bank disagree about \
one payment. Find out why, using only their records.
- Look records up before you answer. Each has an id, like R2. Use every lookup that could settle it.
- Answer only by calling submit_finding, and cite the ids of the records that prove the cause.
- Where something was not recorded, do not guess what it would have said.
- If a record you need is missing, or the records fit more than one cause, submit the cause \
cannot_tell and say what is missing. A wrong answer is worse than cannot_tell.
- Quote only amounts that appear in the records. Never work out new ones.
- Explain it to the shop's owner in one or two short, plain sentences, without record ids. \
The person who paid is "the customer", never "you"."""

PROBLEM = {
    DUPLICATE_CHARGE: "The card was charged more than once.",
    WRONG_FEE: "The processor's fee is not the standard one.",
    MISSING_SETTLEMENT: "The payout has not arrived.",
    SETTLEMENT_MISMATCH: "The payout is not the expected amount.",
}

MEANING = {
    faults.CHARGE_RETRIED: "the customer checked out once and was charged again by mistake",
    faults.SECOND_PURCHASE: "the customer checked out twice and the shop lost one of the orders",
    faults.FEE_OVERCHARGED: "the processor took more than the agreement allows",
    faults.FOREIGN_CARD: "the card was issued abroad, and the agreement allows this higher fee",
    faults.PAYOUT_LOST: "the processor sent the payout and it never reached the bank",
    faults.PAYOUT_MISDIRECTED: "the payout reached the bank under a mistyped reference",
    faults.PAYOUT_HELD: "the processor is holding the payout and has not sent it",
    faults.PAYOUT_LATE: "no record shows a problem, and there is still time for it to arrive",
    faults.UNREPORTED_REFUND: "the processor refunded part of it and did not tell the shop",
    faults.BANK_FEE: "the bank kept part of the payout as a fee",
}


class BadLookup(Exception):
    """The AI used a tool wrongly. The message tells it what to change."""


def causes_of(symptom: str) -> list[str]:
    causes = [c for c, s in faults.SYMPTOM_OF.items() if s == symptom]
    return causes + [faults.PAYOUT_LATE] if symptom == MISSING_SETTLEMENT else causes


def _tool(name: str, description: str, **properties: dict) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description, "strict": True,
        "parameters": {"type": "object", "properties": properties,
                       "required": list(properties), "additionalProperties": False}}}


LOOKUPS = [
    _tool("read_processor", "The processor's records for this order: charges, refunds, holds "
                            "and payouts sent."),
    _tool("search_bank", "The bank's payouts for this order, and money of about this amount that "
                         "arrived under a reference matching no order.",
          amount={"type": "number", "description": "The payout you expect, in dollars"}),
    _tool("read_fee_agreement", "The fees agreed with the processor, worked out for this charge."),
]


# Giving up is only accepted after reading these.
NEEDED = {
    DUPLICATE_CHARGE: ["read_processor"],
    WRONG_FEE: ["read_processor", "read_fee_agreement"],
    MISSING_SETTLEMENT: ["read_processor", "search_bank"],
    SETTLEMENT_MISMATCH: ["read_processor", "search_bank"],
}
SOURCE = {"read_processor": "The processor's records", "search_bank": "The bank's records",
          "read_fee_agreement": "The fee agreement"}


def submit_tool(symptom: str) -> dict:
    return _tool("submit_finding", "Give your final answer.",
                 cause={"type": "string", "enum": [*causes_of(symptom), CANNOT_TELL]},
                 evidence={"type": "array", "items": {"type": "string"},
                           "description": "Ids of the records that prove it, like R2"},
                 explanation={"type": "string"})


class CaseFile:
    """What the AI has been shown. A record gets its id when it is first shown, so an answer
    can only cite records the AI really saw."""

    def __init__(self, order_id: str, symptom: str, placed_at: datetime) -> None:
        self.order_id, self.symptom, self.placed_at = order_id, symptom, placed_at
        self.shown: dict[str, dict] = {}
        self.used: set[str] = set()
        self.amounts: set[str] = set()
        self.brief = ""
        self._ids: dict[str, str] = {}

    @classmethod
    async def open(cls, conn: AsyncConnection, case: dict, now: datetime) -> "CaseFile":
        order_id, symptom = case["order_id"], case["symptom"]
        payment = await (await conn.execute(
            "SELECT * FROM payments WHERE order_id = %s", (order_id,))).fetchone()
        file = cls(order_id, symptom, payment["first_seen_at"])
        lines = [
            f"Order {order_id}. {PROBLEM[symptom]}",
            file.show(order_id, "Shop", f"one order for {usd(payment['order_cents'])}"),
            "Our comparison: " + ". ".join(case["mismatch"])
            + f". Amount at stake: {usd(case['impact_cents'])}.",
        ]
        if symptom == MISSING_SETTLEMENT:
            overdue = (now - payment["settle_by"]).total_seconds()
            within = config.LATE_PAYOUTS_ARRIVE_WITHIN.total_seconds()
            lines.append(
                "Timing in this demo, where seconds stand for days: a payout reaches the bank "
                f"within {config.PAYOUT_TRAVELS_FOR.total_seconds():.0f} second of being sent. "
                "One that is only late arrives within "
                f"{within:.0f} seconds of its deadline. It is now "
                f"{(now - payment['first_seen_at']).total_seconds():.1f} s after the order, and "
                f"{overdue:.1f} s after the deadline.")
        lines.append("Possible causes:")
        lines += [f"- {c}: {MEANING[c]}" for c in causes_of(symptom)]
        file.brief = file.quote("\n".join(lines))
        return file

    def quote(self, text: str) -> str:
        """Remember every amount we show, so invented ones can be caught."""
        self.amounts |= amounts_in(text)
        return text

    def show(self, key: str, party: str, text: str, at: datetime | None = None) -> str:
        if key not in self._ids:
            self._ids[key] = f"R{len(self._ids) + 1}"
            self.shown[self._ids[key]] = {"id": self._ids[key], "party": party, "text": text}
        when = f" ({(at - self.placed_at).total_seconds():.1f} s after the order)" if at else ""
        return self.quote(f"{self._ids[key]}: {party}: {text}{when}")

    async def look_up(self, conn: AsyncConnection, name: str, args: dict) -> tuple[str, str]:
        """Run one lookup. Returns what the AI reads and what the visitor sees."""
        self.used.add(name)
        if name == "read_processor":
            lines = [self.show(e["event_id"], "Processor", describe(e), e["occurred_at"])
                     for e in await self._events(conn, CAPTURED, REFUNDED, PAYOUT_HELD, PAYOUT_SENT)]
            return _listing(lines, "The processor has no records."), _count(
                "Read the processor's records", lines)

        if name == "search_bank":
            try:
                cents = round(float(args["amount"]) * 100)
            except (KeyError, TypeError, ValueError, OverflowError):
                raise BadLookup("Give the amount as a number of dollars.") from None
            lines = [self.show(e["event_id"], "Bank", describe(e), e["occurred_at"])
                     for e in await self._events(conn, SETTLED)]
            cur = await conn.execute(
                """SELECT event_id, type, reference, detail AS payload, occurred_at FROM records
                   WHERE type = %s AND claimed_by IS NULL AND occurred_at >= %s
                     AND amount_cents BETWEEN %s AND %s
                   ORDER BY abs(amount_cents - %s) LIMIT 5""",
                (UNMATCHED_CREDIT, self.placed_at, cents - 100, cents + 100, cents))
            lines += [self.show(e["event_id"], "Bank", describe(e), e["occurred_at"])
                      for e in await cur.fetchall()]
            return (_listing(lines, "The bank has no payout for this order, and no unclaimed "
                                    f"money of about {usd(cents)}."),
                    _count(f"Searched the bank for {usd(cents)}", lines))

        if name == "read_fee_agreement":
            charge = (await self._events(conn, CAPTURED))[0]["payload"]["amount_cents"]
            text = (f"2.9% + $0.30 per charge, or 4.4% + $0.30 if the card was issued outside the "
                    f"US. On {usd(charge)} that is {usd(contract_fee(charge))} for a US card and "
                    f"{usd(foreign_card_fee(charge))} for a foreign one")
            return self.show("agreement", "Agreement", text), "Read the fee agreement"

        raise BadLookup(f"There is no tool called {name}.")

    async def _events(self, conn: AsyncConnection, *types: str) -> list[dict]:
        cur = await conn.execute(
            """SELECT event_id, type, payload, occurred_at FROM events
               WHERE order_id = %s AND type = ANY(%s) ORDER BY occurred_at, seq""",
            (self.order_id, list(types)))
        return await cur.fetchall()


def describe(event: dict) -> str:
    data = event["payload"]
    if event["type"] == CAPTURED:
        return (f"charge {data['ref']} for {usd(data['amount_cents'])}, fee "
                f"{usd(data['fee_cents'])}, checkout {data.get('checkout') or 'not recorded'}, "
                f"card country {data.get('card_country') or 'not recorded'}")
    if event["type"] == REFUNDED:
        return f"refund {data['ref']} of {usd(data['amount_cents'])} to the customer"
    if event["type"] == PAYOUT_HELD:
        return f"payout held, reason: {data['reason'].lower()}"
    if event["type"] == PAYOUT_SENT:
        return f"payout {data['ref']} of {usd(data['amount_cents'])} sent"
    if event["type"] == SETTLED:
        return f"payout {data['ref']} of {usd(data['amount_cents'])} received for this order"
    if event["type"] == UNMATCHED_CREDIT:
        return (f"{usd(data['amount_cents'])} received as {data['ref']} under reference "
                f"{event['reference']}, which matches no order")
    raise ValueError(f"cannot describe {event['type']}")


def amounts_in(text: str) -> set[str]:
    return {a.replace(",", "") for a in re.findall(r"\$\d[\d,]*(?:\.\d+)?", text)}


def _listing(lines: list[str], nothing: str) -> str:
    return "\n".join(lines) or nothing


def _count(what: str, lines: list[str]) -> str:
    return f"{what}: {len(lines) or 'nothing'} found"


def check(file: CaseFile, case: fixes.Case, answer: dict) -> tuple[dict, fixes.Fix | None]:
    """Turn the AI's answer into a finding and a fix, or say why it can't be accepted."""
    cause = answer.get("cause")
    # Visitors never see the ids, so drop any it mentions anyway.
    explanation = re.sub(r"\s*\(R\d+[^)]*\)", "", str(answer.get("explanation", ""))).strip()
    if cause != CANNOT_TELL and cause not in causes_of(file.symptom):
        raise fixes.NotProven("That is not one of the possible causes.")
    if cause == CANNOT_TELL:
        for tool in NEEDED[file.symptom]:
            if tool not in file.used:
                raise fixes.NotProven(f"{SOURCE[tool]} had not been looked at yet.")
    cited = list(dict.fromkeys(str(i).strip() for i in answer.get("evidence") or []))
    if unknown := [i for i in cited if i not in file.shown]:
        raise fixes.NotProven(f"No record called {', '.join(unknown)} was looked up.")
    if cause != CANNOT_TELL and not cited:
        raise fixes.NotProven("No record was cited as proof.")
    # Compare as numbers, so "$40" and "$40.00" are the same.
    known = {float(a[1:]) for a in file.amounts}
    if made_up := [a for a in sorted(amounts_in(explanation)) if float(a[1:]) not in known]:
        raise fixes.NotProven(f"{', '.join(made_up)} does not appear in any record.")
    if not explanation or len(explanation) > 500:
        raise fixes.NotProven("The explanation must be one or two short sentences.")
    fix = None if cause == CANNOT_TELL else fixes.plan(case, cause)
    return {"cause": cause, "explanation": explanation,
            "evidence": [file.shown[i] for i in cited]}, fix


async def run(connect: Callable, assistant: Assistant, order_id: str,
              clock: Callable[[], datetime] = utcnow) -> None:
    """Work on one queued case, saving each step so visitors can follow along."""
    async with connect() as conn:
        cur = await conn.execute(
            """UPDATE investigations SET status = 'running', started_at = %s, model = %s
               WHERE order_id = %s AND status = 'queued' RETURNING *""",
            (clock(), assistant.model, order_id))
        case = await cur.fetchone()
    if case is None:
        return

    async def step(text: str) -> None:
        async with connect() as conn:
            await conn.execute("UPDATE investigations SET steps = steps || %s WHERE order_id = %s",
                               (Jsonb([text]), order_id))

    outcome, started = "failed", time.perf_counter()
    with telemetry.tracer.start_as_current_span(
            "investigation", attributes={"payments.symptom": case["symptom"]}) as span:
        try:
            async with connect() as conn:
                file = await CaseFile.open(conn, case, clock())
            finding, fix = await _work(connect, assistant, file, step, clock)
            result = {"status": "done", "finding": Jsonb(finding),
                      "fix": Jsonb(asdict(fix)) if fix else None, "error": None}
            outcome = "cannot tell" if finding["cause"] == CANNOT_TELL else "answered"
            span.set_attribute("payments.cause", finding["cause"])
        except AiError as e:
            result = {"status": "failed", "finding": None, "fix": None, "error": str(e)}
        except Exception:
            log.exception("investigation of %s failed", order_id)
            result = {"status": "failed", "finding": None, "fix": None,
                      "error": "Something went wrong on our side."}
    telemetry.ai_time.record(time.perf_counter() - started, {"outcome": outcome})
    async with connect() as conn:
        await conn.execute(
            """UPDATE investigations SET status = %(status)s, finding = %(finding)s,
                      fix = %(fix)s, error = %(error)s, finished_at = %(now)s
               WHERE order_id = %(order_id)s AND status = 'running'""",
            {**result, "now": clock(), "order_id": order_id})


async def _work(connect: Callable, assistant: Assistant, file: CaseFile, step: Callable,
                clock: Callable[[], datetime]) -> tuple[dict, fixes.Fix | None]:
    submit = submit_tool(file.symptom)
    messages = [{"role": "system", "content": RULES}, {"role": "user", "content": file.brief}]

    async def on_wait(seconds: float) -> None:
        await step(f"Waiting {seconds:.0f} s for the AI plan's limit per minute")

    for n in range(config.AI_REQUESTS_PER_CASE):
        # On the last request, answering is the only thing left to do.
        last = n == config.AI_REQUESTS_PER_CASE - 1
        tools = [submit] if last else [*LOOKUPS, submit]
        try:
            message = await assistant.ask(file.order_id, messages, tools, on_wait)
        except Garbled:
            messages.append({"role": "user", "content": "That could not be read. Try again."})
            continue
        calls = message.get("tool_calls") or []
        if not calls:
            messages += [{"role": "assistant", "content": message.get("content") or ""},
                         {"role": "user", "content": "Answer by calling submit_finding."}]
            continue
        messages.append({"role": "assistant", "content": message.get("content") or "",
                         "tool_calls": calls})
        for call in calls:
            name = call["function"]["name"]
            with telemetry.tracer.start_as_current_span(
                    f"execute_tool {name}", attributes={"gen_ai.tool.name": name}) as span:
                try:
                    args = _arguments(call)
                    async with connect() as conn:
                        if name == "submit_finding":
                            case = await fixes.load(conn, file.order_id, clock())
                            return check(file, case, args)
                        reply, seen = await file.look_up(conn, name, args)
                    await step(seen)
                except fixes.NotProven as e:
                    span.add_event("answer sent back", {"reason": str(e)})
                    await step(f"Answer sent back: {e}")
                    reply = f"Rejected. {e} Look again, or submit the cause cannot_tell."
                except BadLookup as e:
                    reply = str(e)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": reply})

    return {"cause": CANNOT_TELL, "evidence": [],
            "explanation": "The AI could not give an answer that passed our checks."}, None


def _arguments(call: dict) -> dict:
    try:
        args = json.loads(call["function"]["arguments"] or "{}")
    except ValueError:
        args = None
    if not isinstance(args, dict):
        raise BadLookup("The arguments must be a JSON object.")
    return args
