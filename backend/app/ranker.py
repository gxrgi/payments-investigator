"""Ranks the possible causes of a mismatch, and admits when it can't tell.

One small logistic model per symptom, trained offline by training/train_ranker.py.
Using it takes only multiplication and addition, so the server needs no ML library.
"""
import json
import math
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

from psycopg import AsyncConnection

from . import config
from .matching import (DUPLICATE_CHARGE, MISSING_SETTLEMENT, SETTLEMENT_MISMATCH, WRONG_FEE,
                       foreign_card_fee)
from .stream_types import PAYOUT_HELD, PAYOUT_SENT, REFUNDED, UNMATCHED_CREDIT

MODEL_PATH = Path(__file__).parent / "ranker_model.json"
MODEL = json.loads(MODEL_PATH.read_text()) if MODEL_PATH.exists() else {"symptoms": {}}

# We treat a wrong answer as four times as costly as asking a person. Answering is then
# worth it only when the chance of being wrong is below 1 in 4.
ANSWER_FROM = 0.75


def looks_like(order_id: str, reference: str) -> bool:
    """Is this reference probably a mistyped version of the order's?"""
    return SequenceMatcher(None, order_id, reference).ratio() > 0.85


def clues(symptom: str, order_id: str, captures: list[dict], settlements: list[dict],
          records: list[dict], credits: list[dict],
          waited_longer: bool = False) -> dict[str, float]:
    """Turn one case into numbers. `records` carry this order's reference; `credits` are
    unmatched bank credits for exactly the missing amount, whatever their reference.
    `waited_longer` means a merely late payout should have arrived by now."""
    first = captures[0]
    types = {r["type"] for r in records}

    if symptom == DUPLICATE_CHARGE:
        checkouts = [c.get("checkout") for c in captures]
        known = None not in checkouts
        return {"same_checkout": known and len(set(checkouts)) == 1,
                "different_checkouts": known and len(set(checkouts)) > 1}

    if symptom == WRONG_FEE:
        country = first.get("card_country")
        return {"domestic_card": country == "US",
                "foreign_card": country not in (None, "US"),
                "is_foreign_card_fee": first["fee_cents"] == foreign_card_fee(first["amount_cents"])}

    if symptom == MISSING_SETTLEMENT:
        return {"payout_sent": PAYOUT_SENT in types,
                "payout_held": PAYOUT_HELD in types,
                "same_amount_credit": bool(credits),
                "similar_reference": any(looks_like(order_id, c["reference"]) for c in credits),
                "waited_longer": waited_longer}

    if symptom == SETTLEMENT_MISMATCH:
        received = sum(s["amount_cents"] for s in settlements)
        gap = first["amount_cents"] - first["fee_cents"] - received
        sent = [r["amount_cents"] for r in records if r["type"] == PAYOUT_SENT]
        return {"refund_recorded": REFUNDED in types,
                "sent_equals_received": bool(sent) and sum(sent) == received,
                "sent_more_than_received": sum(sent) > received,
                "gap_up_to_5_dollars": gap <= 500}

    raise ValueError(f"no clues defined for {symptom}")


def rank(symptom: str, values: dict[str, float]) -> list[dict]:
    """Every possible cause with its probability, most likely first."""
    model = MODEL["symptoms"][symptom]
    x = [float(values[name]) for name in model["clues"]]
    scores = [b + sum(w * v for w, v in zip(ws, x, strict=True))
              for ws, b in zip(model["weights"], model["bias"], strict=True)]
    top = max(scores)
    exp = [math.exp(s - top) for s in scores]
    total = sum(exp)
    return sorted(({"cause": c, "p": round(e / total, 4)}
                   for c, e in zip(model["causes"], exp, strict=True)),
                  key=lambda r: -r["p"])


async def investigate(conn: AsyncConnection, symptom: str, payment: dict,
                      now: datetime) -> list[dict] | None:
    """Gather the clues for a live case. Never reads the answer key."""
    if symptom not in MODEL["symptoms"]:
        return None
    order_id, captures = payment["order_id"], payment["captures"]
    cur = await conn.execute(
        "SELECT type, amount_cents FROM records WHERE reference = %s AND type <> %s",
        (order_id, UNMATCHED_CREDIT))
    records = await cur.fetchall()
    credits, waited_longer = [], False
    if symptom == MISSING_SETTLEMENT:
        cur = await conn.execute(
            "SELECT reference FROM records WHERE type = %s AND amount_cents = %s",
            (UNMATCHED_CREDIT, captures[0]["amount_cents"] - captures[0]["fee_cents"]))
        credits = await cur.fetchall()
        waited_longer = now > payment["settle_by"] + config.SECOND_LOOK_AFTER
    return rank(symptom, clues(symptom, order_id, captures, payment["settlements"],
                               records, credits, waited_longer))
