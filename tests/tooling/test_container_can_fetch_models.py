"""The hardened container writes only to /tmp and the model volume; the model download must stay in them.

Found on the real stack: the Quick reranker never loaded. The hub client's fast transfer engine writes its
logs and cache under the home folder, which is read-only in the container, so every download failed and every
question waited for its time limit before falling back to the weaker order. Nothing in CI starts the reranker.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def api_block() -> str:
    text = (ROOT / "compose.yaml").read_text()
    start = text.index("RAG_RERANK_CACHE_DIR")
    return text[start - 1500 : start + 1500]


def test_the_download_does_not_use_the_engine_that_writes_to_the_home_folder() -> None:
    block = api_block()
    assert re.search(r'HF_HUB_DISABLE_XET:\s*"1"', block)


def test_the_hubs_own_state_is_on_the_model_volume_not_in_the_read_only_home() -> None:
    block = api_block()
    assert re.search(r"HF_HOME:\s*/models\b", block)
    assert "rerank-models:/models" in block
