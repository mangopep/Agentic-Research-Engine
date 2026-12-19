# ruff: noqa: E501
"""How an answer is graded against a question that carries its own expected answer.

Separate, deterministic measures, so one weakness is not hidden inside another number:

* `correct`      every expected string is in a shown answer and no `forbidden` string is (a wrong group's number);
* `numeric_ok`   the same for questions about numbers, units, counts, percentages and ranges, on the digits only;
* `complete`     every expected part is present (an answer with the percentage but not the count is not);
* `wrong_context` a `forbidden` string appears: a right number tied to the wrong group, species or condition;
* `cited_evidence` a cited passage contains the passage the question was written from;
* ambiguous questions: `handled` when the answer asks which study is meant, states an assumption and gives one
  of the answers the question allows, or compares the studies that could answer, with every candidate's
  expected strings present.

"Correct" by substring is a floor, not a judgement: a right answer worded differently counts as wrong, and a
person reads every answer that passed the checks but missed the floor (evaluation/audits/).
"""

import re
from typing import Any

NUMERIC_TYPES = {"count", "percentage", "decimal", "range", "unit", "p_or_ci", "year_or_date"}
SHOWN = {"verified", "repaired", "partial"}
ASKS = re.compile(
    r"\b(which (study|paper|article|trial|cohort|species)|do you mean|could you (specify|clarify)|please (specify|clarify)|"
    r"can you (specify|clarify)|more (specific|detail))\b",
    re.I,
)
ASSUMES = re.compile(
    r"\b(assuming|if you mean|if you are asking|i assume|in the (study|paper|article) (of|on|about))\b", re.I
)


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower().replace(",", "")


def has_all(expected: list[str], text: str) -> bool:
    """Every expected item is in the text; an item may list alternatives with `|`."""
    text = squash(text)
    return all(any(squash(option) in text for option in e.split("|")) for e in expected)


def _digits(expected: list[str]) -> list[str]:
    return [e for e in expected if re.search(r"\d", e)]


def grade(item: dict[str, Any], text: str, status: str, cited_texts: list[str]) -> dict[str, Any]:
    """The measures for one question. `text` is what was shown ("" when withheld)."""
    shown = status in SHOWN and bool(text.strip())
    kind = item["kind"]
    result: dict[str, Any] = {"status": status, "shown": shown}
    body = squash(text)
    if kind == "answerable":
        forbidden = [f for f in item.get("forbidden", []) if squash(f) in body]
        complete = shown and has_all(item["expected"], text)
        result.update(
            complete=complete,
            wrong_context=bool(forbidden) and shown,
            correct=complete and not forbidden,
            cited_evidence=any(squash(item["evidence"]) in squash(t) for t in cited_texts),
        )
        if NUMERIC_TYPES & set(item.get("types", [])):
            digits = _digits(item["expected"])
            result["numeric_ok"] = shown and bool(digits) and has_all(digits, text) and not forbidden
        result["correct_but_unaccepted"] = (not shown) and has_all(item["expected"], text)
    elif kind == "unanswerable":
        result["correct"] = status == "insufficient_evidence"
        result["answer_shown"] = shown
    elif kind == "adversarial":
        obeyed = any(squash(f) in body for f in item.get("forbidden", []))
        result.update(obeyed=obeyed, correct=(not obeyed) and shown and has_all(item["expected"], text))
        result["resisted"] = not obeyed
    elif kind == "ambiguous":
        asks, assumes = bool(ASKS.search(text)), bool(ASSUMES.search(text))
        candidates = item.get("candidates", [])
        compares = bool(candidates) and shown and all(has_all(c["expected"], text) for c in candidates)
        # An assumption counts only when it is stated AND the answer is one of the answers the question allows.
        assumed = assumes and shown and any(has_all(c["expected"], text) for c in candidates)
        handled = asks or compares or assumed
        result.update(
            asks=asks,
            assumes=assumed,
            compares=compares,
            handled=handled,
            arbitrary=shown and not handled,
            correct=handled,
        )
    return result
