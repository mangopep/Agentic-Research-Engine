"""The object store's heap limit in compose.yaml is the one the memory acceptance run measured.

REQ-63 was met with `GOMEMLIMIT=640MiB` under a 1 GiB container limit (12 December 2026). Changing either
number changes what was measured, so it needs the memory run again, and this test says so."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def objectstore_block() -> str:
    text = (ROOT / "compose.yaml").read_text()
    start = text.index("\n  objectstore:\n")
    end = text.index("\n  ", text.index("restart:", start))  # up to the next service-level key
    return text[start:end]


def test_the_heap_limit_is_the_measured_one() -> None:
    block = objectstore_block()
    assert re.search(r"^\s+GOMEMLIMIT: 640MiB$", block, re.MULTILINE), (
        "rerun make memory-storage if you change it"
    )
    assert re.search(r"^\s+mem_limit: 1g$", block, re.MULTILINE), "rerun make memory-storage if you change it"
