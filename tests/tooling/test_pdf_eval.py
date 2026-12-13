"""The PDF comparison harness must report portable, isolated memory measurements."""

from collections import Counter

import pytest

from eval_pdf_extractors import TARGETS, _rss_mib, measure, structure_scores, table_words, words


@pytest.mark.parametrize(
    ("max_rss", "platform"),
    [(1024 * 1024, "darwin"), (1024, "linux"), (1024, "linux2")],
)
def test_ru_maxrss_is_converted_from_bytes_or_kib_to_mib(max_rss: int, platform: str) -> None:
    assert _rss_mib(max_rss, platform) == 1.0


def test_a_parser_failure_is_returned_from_the_isolated_process() -> None:
    result = measure("pypdf", b"not a PDF", [], Counter(), {})

    assert set(result) == {"failed"}


REFERENCE = {
    "headings": [words("Introduction"), words("Materials and methods"), words("Results")],
    "rows": [[words("Dose"), words("5 mg"), words("12.4")], [words("Placebo"), words("0 mg"), words("3.1")]],
    "equation_numbers": Counter({"0.05": 1, "2": 1}),
}
GOOD = """Introduction text. Materials and methods follow.
Dose 5 mg 12.4
Placebo 0 mg 3.1
Results. The p value was 0.05 and k = 2."""


def test_structure_scores_are_full_for_text_that_keeps_the_structure() -> None:
    scores = structure_scores(GOOD, REFERENCE)
    assert all(scores[name] == 1.0 for name in scores), scores


def test_a_table_read_down_its_columns_fails_row_integrity_but_keeps_its_cells() -> None:
    columns = "Introduction Materials and methods Results Dose Placebo 5 mg 0 mg 12.4 3.1 0.05 2"
    scores = structure_scores(columns, REFERENCE)
    assert scores["table_cell_recall"] == 1.0
    assert scores["table_row_integrity"] is not None
    assert scores["table_row_integrity"] < TARGETS["table_row_integrity"]


def test_headings_out_of_order_lose_order_but_not_recall() -> None:
    scores = structure_scores("Results text. Materials and methods. Introduction.", REFERENCE)
    assert scores["heading_recall"] == 1.0
    assert scores["heading_order"] is not None
    assert scores["heading_order"] < 1.0


def test_missing_formula_numbers_are_counted() -> None:
    assert structure_scores("Introduction", REFERENCE)["equation_number_recall"] == 0.0


def test_a_score_with_nothing_to_measure_is_none_not_zero() -> None:
    empty: dict[str, object] = {"headings": [], "rows": [], "equation_numbers": Counter()}
    scores = structure_scores("any text at all", empty)
    assert all(value is None for value in scores.values()), scores


def test_full_numbers_counts_table_cells_and_captions_as_well_as_text() -> None:
    from eval_pdf_extractors import full_numbers
    from rag_engine.engine.core.extraction import Block, BlockKind, SourceSpan

    span = SourceSpan("jats", "x")
    blocks = [
        Block(BlockKind.PARAGRAPH, "The dose was 5 mg.", (), span, 1.0),
        Block(BlockKind.TABLE, "Table 2", (), span, 1.0, {"rows": [["Dose", "12.4"], ["Placebo", "3.1"]]}),
    ]
    assert dict(full_numbers(blocks)) == {"5": 1, "2": 1, "12.4": 1, "3.1": 1}


def test_a_row_is_found_even_when_its_first_word_appears_earlier_in_the_paper() -> None:
    reference: dict[str, object] = {
        "headings": [],
        "rows": [[words("number"), words("754"), words("860")]],
        "equation_numbers": Counter(),
    }
    text = "the number of babies was recorded. number 754 860 in the table"
    assert structure_scores(text, reference)["table_row_integrity"] == 1.0


def test_table_cells_agree_across_hyphens_and_case() -> None:
    reference: dict[str, object] = {
        "headings": [],
        "rows": [[table_words("p value"), table_words("0.001")]],
        "equation_numbers": Counter(),
    }
    assert structure_scores("P-value 0.001", reference)["table_row_integrity"] == 1.0
