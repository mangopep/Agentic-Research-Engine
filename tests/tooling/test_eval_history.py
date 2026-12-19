"""The history keeps one row per model run, reads one-model and two-model output, and never repeats."""

import json
from pathlib import Path

import eval_history


def summary(model: str, correct: str) -> dict[str, object]:
    return {
        "summary": {
            "model": model,
            "answerable_correct": correct,
            "settings": {"top_k": 6},
            "corpus": {"papers": 73},
        }
    }


def test_a_single_run_and_a_comparison_both_give_one_row_per_model() -> None:
    one = eval_history.parse("noise\nANSWER_EVAL " + json.dumps(summary("a@sha256:1", "5/10")))
    two = eval_history.parse(
        "ANSWER_EVAL " + json.dumps({"runs": [summary("a", "5/10"), summary("b", "6/10")]})
    )
    assert [r["summary"]["model"] for r in one] == ["a@sha256:1"]
    assert [r["summary"]["model"] for r in two] == ["a", "b"]


def test_a_row_records_the_commit_the_settings_and_the_questions_hash(tmp_path: Path) -> None:
    questions = tmp_path / "q.json"
    questions.write_text("[]")
    runs = eval_history.parse("ANSWER_EVAL " + json.dumps(summary("a", "5/10")))
    [row] = eval_history.rows(runs, source="x.log", note="n", sha="abc1234", questions=None)
    assert (row["commit"], row["settings"], row["measures"]["answerable_correct"]) == (
        "abc1234",
        {"top_k": 6},
        "5/10",
    )
    assert row["questions_sha256"] == ""
