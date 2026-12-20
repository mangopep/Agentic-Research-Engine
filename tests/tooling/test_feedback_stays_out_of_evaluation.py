"""Ratings are a human's signal about one answer. They must not become evaluation or improvement data.

A rating can be wrong, mistaken, or written by someone with a reason to skew it. Nothing that measures
the system, chooses a prompt or model, or builds a dataset may read it: only the administrator's own
listing may. This test reads the repository and fails if another file touches the table or the catalog
methods that read it, so that a later change has to come here, and be reviewed, to use feedback for
anything else.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
READERS = re.compile(r"answer_feedback|recent_feedback|feedback_for|add_feedback")
ALLOWED = {
    "src/rag_engine/adapters/postgres/catalog.py",  # the table's only accessor
    "src/rag_engine/apps/research_api.py",  # the owner's POST and the administrator's listing
    "src/rag_engine/adapters/postgres/migrations/versions/v0015_answer_feedback.py",
    "src/rag_engine/adapters/postgres/migrations/versions/v0016_answer_traces.py",
}
PLACES = ("src", "scripts", "evaluation", "prompts", "airflow", "deploy")


def test_only_the_catalog_and_the_api_touch_feedback() -> None:
    offenders = []
    for place in PLACES:
        for path in (ROOT / place).rglob("*"):
            if path.is_file() and path.suffix in {".py", ".json", ".jsonl", ".toml", ".yaml", ".yml", ".sql"}:
                relative = path.relative_to(ROOT).as_posix()
                if relative not in ALLOWED and READERS.search(path.read_text(errors="ignore")):
                    offenders.append(relative)
    assert offenders == [], f"these read or write feedback and are not allowed to: {offenders}"


def test_the_api_lets_only_the_owner_write_and_only_an_administrator_list() -> None:
    source = (ROOT / "src/rag_engine/apps/research_api.py").read_text()
    post = source[source.index('"/answers/{trace_id}/feedback"') : source.index('@api.get("/feedback")')]
    assert "trace_of" in post
    assert "who.name" in post
    assert "_usable" in post
    listing = source[source.index('@api.get("/feedback")') :][:400]
    assert "who.require(Role.ADMIN)" in listing
