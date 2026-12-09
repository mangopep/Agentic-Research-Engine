"""The PDF comparison harness must report portable, isolated memory measurements."""

from collections import Counter

import pytest

from eval_pdf_extractors import _rss_mib, measure


@pytest.mark.parametrize(
    ("max_rss", "platform"),
    [(1024 * 1024, "darwin"), (1024, "linux"), (1024, "linux2")],
)
def test_ru_maxrss_is_converted_from_bytes_or_kib_to_mib(max_rss: int, platform: str) -> None:
    assert _rss_mib(max_rss, platform) == 1.0


def test_a_parser_failure_is_returned_from_the_isolated_process() -> None:
    result = measure("pypdf", b"not a PDF", [], Counter())

    assert set(result) == {"failed"}
