"""Train the cause ranker, measure it on unseen cases, and save both. The website's scorecard
shows the measurements.

    .venv/bin/python -m training.train_ranker
"""
import json
import random
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression

from app import ranker
from training.cases import SYMPTOMS, make
from training.evaluate import evaluate

TRAIN, TEST = 20_000, 10_000  # cases per symptom
SCORECARD = Path(__file__).parents[2] / "frontend" / "data" / "ranker.json"


def main() -> None:
    random.seed(7)
    model = {"symptoms": {}}
    for symptom in SYMPTOMS:
        cases = [make(symptom) for _ in range(TRAIN)]
        names = list(cases[0][0])
        x = np.array([[float(c[n]) for n in names] for c, _ in cases])
        fit = LogisticRegression(C=100, max_iter=2000).fit(x, [cause for _, cause in cases])
        weights, bias = fit.coef_, fit.intercept_
        if len(fit.classes_) == 2:  # scikit-learn stores only the second class
            weights, bias = np.vstack([-weights / 2, weights / 2]), np.array([-bias[0], bias[0]]) / 2
        model["symptoms"][symptom] = {
            "clues": names, "causes": list(fit.classes_),
            "weights": weights.round(4).tolist(), "bias": bias.round(4).tolist()}
    ranker.MODEL = model
    random.seed(8)  # new cases, never seen in training
    model["evaluation"] = evaluate({s: [make(s) for _ in range(TEST)] for s in SYMPTOMS})
    ranker.MODEL_PATH.write_text(json.dumps(model, indent=1) + "\n")
    SCORECARD.write_text(json.dumps(model["evaluation"], indent=1) + "\n")
    print(json.dumps(model["evaluation"], indent=1))


if __name__ == "__main__":
    main()
