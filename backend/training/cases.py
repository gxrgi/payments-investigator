"""Simulated cases with known causes, in the proportions the live demo produces them."""
import random

from app import config, faults, ranker, stream_types as t
from app.matching import MISSING_SETTLEMENT
from app.simulator import hide_clue, new_ref, plan

SYMPTOMS = sorted(set(faults.SYMPTOM_OF.values()))
STRAY_CREDIT_RATE = 0.02  # an unrelated bank credit happens to have the same amount


def make(symptom: str, waited_longer: bool | None = None) -> tuple[dict[str, float], str]:
    """One case: its clues as the live system would see them, and its true cause."""
    causes = [c for c, s in faults.SYMPTOM_OF.items() if s == symptom]
    weights = [config.BACKGROUND_FAULT_RATE / len(faults.CAUSES)] * len(causes)
    if symptom == MISSING_SETTLEMENT:
        if waited_longer is None:
            waited_longer = random.random() < 0.5
        if not waited_longer:  # By the second look, late payouts have arrived.
            causes.append(faults.PAYOUT_LATE)
            weights.append(config.LATE_SETTLEMENT_RATE)
    cause = random.choices(causes, weights)[0]
    late = cause == faults.PAYOUT_LATE

    order_id, amount = new_ref("ord"), random.randint(800, 25_000)
    events = plan(order_id, amount, None if late else cause, late=late,
                  clue_hidden=not late and hide_clue())
    if symptom == MISSING_SETTLEMENT:
        # Only what is known at the time of the look can be a clue.
        deadline = 0.6 + config.SETTLEMENT_WINDOW.total_seconds()
        deadline += config.SECOND_LOOK_AFTER.total_seconds() if waited_longer else 0
        events = [e for e in events if e[0] <= deadline]

    def of(type_):
        return [data for _, kind, _, data in events if kind == type_]

    records = [{"type": kind, "amount_cents": data.get("amount_cents")}
               for _, kind, ref, data in events if kind in t.RECORDS and ref == order_id]
    credits = [{"reference": ref} for _, kind, ref, _ in events if kind == t.UNMATCHED_CREDIT]
    if random.random() < STRAY_CREDIT_RATE:
        credits.append({"reference": new_ref("inv")})
    return ranker.clues(symptom, order_id, of(t.CAPTURED), of(t.SETTLED), records, credits,
                        bool(waited_longer)), cause
