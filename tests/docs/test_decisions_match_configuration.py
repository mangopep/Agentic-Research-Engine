"""An accepted decision and the shipped setting must agree.

ADR 0018 chose one reranking model while the application was configured with another for weeks, and every
evaluation ran the wrong one. This reads the decision line of the ADR and compares it with the defaults the
application starts with.
"""

import re
from pathlib import Path

from rag_engine.apps.config import Settings

ROOT = Path(__file__).resolve().parents[2]


def decision() -> tuple[str, int, float]:
    text = (ROOT / "docs" / "adr" / "0018-fast-and-precise-reranking.md").read_text()
    found = re.search(
        r"`fast` is `([^`]+)` reading the best (\d+) candidates with a (\d+(?:\.\d+)?) s limit", text
    )
    assert found, "ADR 0018 no longer states the fast profile in the form this test reads"
    return found.group(1), int(found.group(2)), float(found.group(3))


def test_the_fast_reranker_the_adr_decided_is_the_one_the_application_starts_with() -> None:
    model, pool, limit = decision()
    fields = Settings.model_fields
    assert fields["rerank_fast_model"].default == model
    assert fields["rerank_fast_pool"].default == pool
    assert fields["rerank_fast_timeout_seconds"].default == limit


def test_the_model_it_names_is_pinned() -> None:
    from rag_engine.adapters.crossencoder import pinned

    assert decision()[0] in pinned.known_models()
