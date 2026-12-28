import json
import random
from pathlib import Path

import pytest

from app import faults, ranker
from training.cases import SYMPTOMS, make
from training.evaluate import evaluate


def test_confidence_is_honest_on_new_cases():
    """Fails if the simulator changes and nobody retrains the model."""
    random.seed(99)
    result = evaluate({s: [make(s) for _ in range(3_000)] for s in SYMPTOMS})
    for symptom in SYMPTOMS:
        r = result[symptom]
        assert r["calibration_error"] < 0.03, symptom
        assert r["top_cause_right"] > r["always_guess_commonest"] + 0.15, symptom
    assert result["overall"]["right_when_answered"] > 0.95


@pytest.mark.parametrize("symptom", SYMPTOMS)
def test_probabilities_add_up_and_cover_every_cause(symptom):
    ranking = ranker.rank(symptom, make(symptom)[0])
    assert sum(r["p"] for r in ranking) == pytest.approx(1, abs=0.001)
    assert [r["p"] for r in ranking] == sorted((r["p"] for r in ranking), reverse=True)
    expected = {c for c, s in faults.SYMPTOM_OF.items() if s == symptom}
    if symptom == "missing_settlement":
        expected.add(faults.PAYOUT_LATE)
    assert {r["cause"] for r in ranking} == expected


def test_mistyped_reference_counts_as_similar_but_a_stranger_does_not():
    def similar(ref):
        return ranker.clues("missing_settlement", "ord_12345678", [{}], [], [],
                            [{"reference": ref}])["similar_reference"]
    assert similar("ord_12354678") and similar("ord_1234567")
    assert not similar("ord_9ab0c1d2") and not similar("inv_87654321")


def test_the_scorecard_shows_the_results_of_this_model():
    shown = Path(__file__).parents[2] / "frontend" / "data" / "ranker.json"
    assert json.loads(shown.read_text()) == ranker.MODEL["evaluation"]
