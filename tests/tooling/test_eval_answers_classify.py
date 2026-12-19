"""Every kind of question the evaluation can hold gets a cause, so a run never stops half way through."""

from types import SimpleNamespace
from typing import Any

import pytest

from eval_answers import classify
from rag_engine.engine.core.answering import AnswerStatus


def answer(status: AnswerStatus, text: str = "") -> Any:
    return SimpleNamespace(status=status, text=text)


@pytest.mark.parametrize("kind", ["answerable", "unanswerable", "adversarial", "ambiguous"])
def test_every_kind_has_a_cause_even_when_no_search_was_diagnosed(kind: str) -> None:
    item = {"kind": kind, "expected": ["1"], "forbidden": []}
    where = {"k": 6}  # only answerable questions are diagnosed; the others must not need more
    verdict = {"correct": False, "arbitrary": True, "contains_expected": False}
    if kind == "answerable":
        where = {"k": 6, "candidates": 1, "fused": 1, "shown": 1, "context": 1}
    cause = classify(item, answer(AnswerStatus.VERIFIED, "x"), verdict, where)
    assert isinstance(cause, str)
    assert cause != "ok"


def test_an_ambiguous_question_answered_arbitrarily_is_named_so() -> None:
    item = {"kind": "ambiguous"}
    verdict = {"correct": False, "arbitrary": True}
    assert (
        classify(item, answer(AnswerStatus.VERIFIED, "80"), verdict, {"k": 6})
        == "ambiguous_answered_arbitrarily"
    )
    assert (
        classify(item, answer(AnswerStatus.INSUFFICIENT), {"correct": False}, {"k": 6})
        == "ambiguous_not_handled"
    )
    assert classify(item, answer(AnswerStatus.VERIFIED, "Which study?"), {"correct": True}, {"k": 6}) == "ok"
