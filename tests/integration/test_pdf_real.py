"""The PDF extractor on real scientific papers, scored against PubMed Central's own XML for each.

Needs a saved dataset: a directory of NAME.pdf and NAME.xml pairs (see scripts/eval_pdf_extractors.py).
Set RAG_PDF_DATASET to it; without it the test is skipped. The targets were fixed before the first run
and are the ones of the extractor comparison, with 0.70 for heading blocks, which are inferred from
font size and are expected to be less exact than the text.
"""

import os
import statistics
from collections import Counter
from pathlib import Path

import pytest

import eval_pdf_extractors as harness
from rag_engine.adapters.pdf import IsolatedPdfExtractor, PdfExtractor
from rag_engine.engine.core.extraction import BlockKind, ExtractedDocument, numeric_tokens

DATASET = os.environ.get("RAG_PDF_DATASET")
pytestmark = pytest.mark.skipif(
    not DATASET, reason="set RAG_PDF_DATASET to a directory of NAME.pdf and NAME.xml"
)

TARGETS = {
    "word_recall": 0.95,
    "order": 0.90,
    "number_recall": 0.97,
    "table_cell_recall": 0.90,
    "table_row_integrity": 0.80,
}
HEADING_TARGETS = {"heading_block_recall": 0.70, "heading_block_precision": 0.70}


def papers() -> list[tuple[str, bytes, bytes]]:
    assert DATASET
    return [
        (p.stem, p.read_bytes(), p.with_suffix(".xml").read_bytes())
        for p in sorted(Path(DATASET).glob("*.pdf"))
    ]


def heading_scores(
    doc: ExtractedDocument, reference: list[list[str]], titles: list[list[str]]
) -> tuple[float | None, float | None]:
    """Recall against the body section headings; precision against every title the publisher gave."""
    found = [harness.table_words(b.text) for b in doc.blocks if b.kind is BlockKind.HEADING]
    wanted = [harness.table_words(" ".join(h)) for h in reference]
    recall = (
        sum(any(h == w or (w and w == h[: len(w)]) for h in found) for w in wanted) / len(wanted)
        if wanted
        else None
    )
    precision = sum(h in titles for h in found) / len(found) if found else None
    return recall, precision


def measure_all() -> tuple[dict[str, list[float]], list[str], list[str]]:
    extractor = PdfExtractor()
    scores: dict[str, list[float]] = {name: [] for name in (*TARGETS, *HEADING_TARGETS)}
    quarantined: list[str] = []
    no_page: list[str] = []
    for name, pdf, xml in papers():
        doc = extractor.extract(pdf, "application/pdf")
        if doc.quality.quarantine:
            quarantined.append(f"{name}: {doc.quality.reasons}")
            continue
        no_page += [name for b in doc.blocks if b.span.page is None][:1]
        text = "\n".join(b.text for b in doc.blocks)
        truth_words, truth_numbers = harness.reference(xml)
        reference = harness.structure(xml)
        got = harness.words(text)
        wanted = Counter(truth_words)
        present = Counter(got)
        scores["word_recall"].append(
            sum(min(n, present[w]) for w, n in wanted.items()) / max(len(truth_words), 1)
        )
        scores["order"].append(harness.order_score(truth_words, got))
        numbers = numeric_tokens(text)
        scores["number_recall"].append(
            sum(min(n, numbers[t]) for t, n in truth_numbers.items()) / max(sum(truth_numbers.values()), 1)
        )
        structure = harness.structure_scores(text, reference)
        for key in ("table_cell_recall", "table_row_integrity"):
            if structure[key] is not None:
                scores[key].append(structure[key])  # type: ignore[arg-type]
        recall, precision = heading_scores(doc, reference["headings"], reference["all_titles"])  # type: ignore[arg-type]
        if recall is not None:
            scores["heading_block_recall"].append(recall)
        if precision is not None:
            scores["heading_block_precision"].append(precision)
    summary = {k: (round(statistics.median(v), 4), round(min(v), 4), len(v)) for k, v in scores.items() if v}
    print("\nPDF_ADAPTER", summary)
    return scores, quarantined, no_page


def test_real_papers_keep_their_text_order_numbers_and_tables_within_the_targets() -> None:
    scores, quarantined, no_page = measure_all()
    assert not quarantined, quarantined
    assert not no_page, f"blocks without a page: {no_page}"
    for key, target in TARGETS.items():
        assert scores[key], f"nothing was scored for {key}"
        assert statistics.median(scores[key]) >= target, (key, statistics.median(scores[key]), target)


@pytest.mark.xfail(
    strict=True,
    reason="Heading blocks are inferred from fonts and do not yet reach precision 0.70 on real papers "
    "(docs/adr/0016). Remove this mark when they do; strict, so a pass is reported.",
)
def test_real_papers_have_their_headings_found_with_few_false_ones() -> None:
    scores, _, _ = measure_all()
    for key, target in HEADING_TARGETS.items():
        assert statistics.median(scores[key]) >= target, (key, statistics.median(scores[key]), target)


def test_the_isolated_extractor_gives_the_same_blocks_on_a_real_paper() -> None:
    name, pdf, _ = papers()[0]
    inline = PdfExtractor(use_tesseract=False).extract(pdf, "application/pdf")
    isolated = IsolatedPdfExtractor(timeout=300, use_tesseract=False).extract(pdf, "application/pdf")
    assert isolated.blocks == inline.blocks, name
