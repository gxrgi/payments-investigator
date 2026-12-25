"""Measures how often the ranker is right, and whether its confidence is honest."""
from app import ranker


def evaluate(cases: dict[str, list[tuple[dict, str]]]) -> dict:
    out = {}
    for symptom, group in cases.items():
        tops = [(r["p"], r["cause"] == cause) for values, cause in group
                for r in ranker.rank(symptom, values)[:1]]
        truths = [cause for _, cause in group]
        out[symptom] = {
            "always_guess_commonest": round(max(map(truths.count, set(truths))) / len(group), 3),
            **summary(tops)}
    every = [(r["p"], r["cause"] == cause) for s, group in cases.items()
             for values, cause in group for r in ranker.rank(s, values)[:1]]
    out["overall"] = summary(every) | {"calibration": reliability(every)}
    return out


def summary(tops: list[tuple[float, bool]]) -> dict:
    answered = [right for p, right in tops if p >= ranker.ANSWER_FROM]
    bins = reliability(tops)
    return {
        "cases": len(tops),
        "top_cause_right": round(sum(r for _, r in tops) / len(tops), 3),
        "answered": round(len(answered) / len(tops), 3),
        "right_when_answered": round(sum(answered) / len(answered), 3) if answered else None,
        "calibration_error": round(
            sum(b["cases"] * abs(b["said"] - b["was_right"]) for b in bins) / len(tops), 4)}


def reliability(tops: list[tuple[float, bool]]) -> list[dict]:
    """Group answers by stated confidence and compare it with how often they were right."""
    bins: dict[int, list] = {}
    for p, right in tops:
        bins.setdefault(min(int(p * 10), 9), []).append((p, right))
    return [{"said": round(sum(p for p, _ in b) / len(b), 3),
             "was_right": round(sum(r for _, r in b) / len(b), 3), "cases": len(b)}
            for _, b in sorted(bins.items())]
