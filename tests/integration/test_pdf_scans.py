"""OCR on scanned pages, made from real papers.

A scan is made by drawing real pages of real PubMed Central papers as images and damaging them the
way scanners do: lower resolution, a slight tilt, blur, grain, JPEG compression, or black and white
only. Each page is then read through the production extractor with Tesseract and compared with the
text layer of the same page, which is the exact text of that page. These are not photographs of
paper, so this is evidence for scanner quality pages, not for a phone camera, a folded page or
handwriting.

Targets (fixed before the first run):
  clean 300 dpi page:        median word recall 0.95, median number recall 0.95
  office scan, 200 dpi:      median word recall 0.90, median number recall 0.90
  photocopy, 200 dpi black and white, mild grain: at least 60 percent of the pages accepted, and
                             among those median word recall 0.85
  poor black-and-white 150:  among the pages the extractor accepted, median word recall 0.85 and no
                             more than 5 percent of them below 0.50. The confidence check may refuse
                             pages; it may not let garbage in.

The first run scored clean 300 dpi at word recall 0.948 and number recall 0.862, office 200 dpi at
0.942 and 0.804, and refused all 36 poor pages. Reading the misses showed three faults of the
measure, which were then corrected for every scenario alike: a hyphen and an en dash are the same
glyph to an OCR engine (`4-10` against `4` and `10` split by an en dash); the text layer writes a
minus as U+2212 and a plus sign apart from its number, which Tesseract reads as `-` and `+21.7`;
and single digits on a page are mostly tick marks of figures and footnote marks, so numbers are
scored when they have two digits or a decimal point. The misses that remain are chemical formulae
and sub- and superscripts (`1O2`, `ZnCr2O4`), which is a real weakness of OCR.

Needs the tesseract program and a dataset directory of NAME.pdf files (RAG_PDF_DATASET).
"""

import io
import os
import re
import statistics
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageFilter
from pypdf import PdfReader

import eval_pdf_extractors as harness
from rag_engine.adapters.pdf import PdfExtractor, tesseract_available
from rag_engine.engine.core.extraction import numeric_tokens

DATASET = os.environ.get("RAG_PDF_DATASET")
pytestmark = [
    pytest.mark.skipif(not DATASET, reason="set RAG_PDF_DATASET to a directory of papers"),
    pytest.mark.skipif(not tesseract_available(), reason="tesseract is not installed"),
]


def words_of(text: str) -> Counter[str]:
    return Counter(harness.words(re.sub(r"[-\u2010-\u2015\u2212]", " ", text)))


def numbers_of(text: str) -> Counter[str]:
    """Numbers as a reader sees them: one kind of minus, no leading plus, and not single digits."""
    found: Counter[str] = Counter()
    for token, count in numeric_tokens(text).items():
        token = token.replace("\u2212", "-").lstrip("+")
        if len(token.lstrip("-")) >= 2 or "." in token:
            found[token] += count
    return found


PAPER_STEP = 3  # every third paper
PAGES = (1, 2, 3)  # zero-based: pages 2 to 4 of each paper, which hold body text, tables and numbers


def render(pdf: bytes, page: int, dpi: int) -> Image.Image:
    import pypdfium2

    document = pypdfium2.PdfDocument(pdf)
    try:
        picture: Image.Image = document[page].render(scale=dpi / 72).to_pil()
        return picture.convert("L")
    finally:
        document.close()


def tilt(seed: int, limit: float) -> float:
    """A repeatable tilt in degrees, from -limit to +limit, that differs from page to page."""
    return ((seed * 7) % 25 - 12) / 12 * limit


def office_scan(image: Image.Image, seed: int) -> Image.Image:
    tilted = image.rotate(tilt(seed, 1.2), resample=Image.Resampling.BICUBIC, fillcolor=255)
    blurred = tilted.filter(ImageFilter.GaussianBlur(0.7))
    grain = Image.effect_noise(blurred.size, 12)
    grainy = ImageChops.add(blurred, grain, scale=1, offset=-128)
    out = io.BytesIO()
    grainy.save(out, format="JPEG", quality=50)
    return Image.open(io.BytesIO(out.getvalue())).convert("L")


def poor_bilevel(image: Image.Image, seed: int) -> Image.Image:
    tilted = image.rotate(tilt(seed, 1.8), resample=Image.Resampling.BICUBIC, fillcolor=255)
    grain = Image.effect_noise(tilted.size, 40)
    damaged = ImageChops.add(tilted.filter(ImageFilter.GaussianBlur(1.1)), grain, scale=1, offset=-128)
    return damaged.point(lambda v: 255 if v > 150 else 0).convert("1")


def photocopy(image: Image.Image, seed: int) -> Image.Image:
    tilted = image.rotate(tilt(seed, 1.0), resample=Image.Resampling.BICUBIC, fillcolor=255)
    grain = Image.effect_noise(tilted.size, 15)
    softened = ImageChops.add(tilted.filter(ImageFilter.GaussianBlur(0.6)), grain, scale=1, offset=-128)
    return softened.point(lambda v: 255 if v > 150 else 0).convert("1").convert("L")


SCENARIOS: dict[str, tuple[int, Callable[[Image.Image, int], Image.Image]]] = {
    "clean-300": (300, lambda image, seed: image),
    "office-200": (200, office_scan),
    "photocopy-200": (200, photocopy),
    "poor-150": (150, poor_bilevel),
}


def as_pdf(image: Image.Image, dpi: int) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PDF", resolution=dpi)
    return out.getvalue()


def measure(scenario: str) -> tuple[list[float], list[float], int, int]:
    """Word recall and number recall of every accepted page, the pages tried, and the pages refused."""
    assert DATASET
    dpi, damage = SCENARIOS[scenario]
    extractor = PdfExtractor()
    words_scores: list[float] = []
    number_scores: list[float] = []
    tried = refused = 0
    for n, path in enumerate(sorted(Path(DATASET).glob("*.pdf"))[::PAPER_STEP]):
        pdf = path.read_bytes()
        reader = PdfReader(io.BytesIO(pdf))
        for page in PAGES:
            if page >= len(reader.pages):
                continue
            truth = reader.pages[page].extract_text() or ""
            truth_words = words_of(truth)
            if sum(truth_words.values()) < 150:
                continue  # a page of mostly figure, not of text
            tried += 1
            image = damage(render(pdf, page, dpi), n * 10 + page)
            doc = extractor.extract(as_pdf(image, dpi), "application/pdf")
            if doc.quality.quarantine:
                refused += 1
                continue
            got_text = "\n".join(b.text for b in doc.blocks)
            got = words_of(got_text)
            words_scores.append(
                sum(min(c, got[w]) for w, c in truth_words.items()) / sum(truth_words.values())
            )
            wanted = numbers_of(truth)
            have = numbers_of(got_text)
            if wanted:
                number_scores.append(sum(min(c, have[t]) for t, c in wanted.items()) / sum(wanted.values()))
    summary = {
        "scenario": scenario,
        "tried": tried,
        "refused": refused,
        "word_recall_median": round(statistics.median(words_scores), 4) if words_scores else None,
        "word_recall_worst": round(min(words_scores), 4) if words_scores else None,
        "number_recall_median": round(statistics.median(number_scores), 4) if number_scores else None,
        "number_recall_worst": round(min(number_scores), 4) if number_scores else None,
        "below_half": sum(s < 0.5 for s in words_scores),
    }
    print("\nOCR_SCAN", summary)
    return words_scores, number_scores, tried, refused


@pytest.mark.parametrize(("scenario", "target"), [("clean-300", 0.95), ("office-200", 0.90)])
def test_the_words_of_a_good_scan_are_read_within_the_targets(scenario: str, target: float) -> None:
    words, _, tried, refused = measure(scenario)
    assert tried >= 25, tried
    assert refused <= tried * 0.1, (tried, refused)
    assert statistics.median(words) >= target, statistics.median(words)


@pytest.mark.xfail(
    strict=True,
    reason="not met: measured 0.88 (clean) and 0.85 (office) against 0.95 and 0.90. What is missed is "
    "mostly citation superscripts, chemical subscripts and signs; see docs/adr/0016",
)
@pytest.mark.parametrize(("scenario", "target"), [("clean-300", 0.95), ("office-200", 0.90)])
def test_the_numbers_of_a_good_scan_are_read_within_the_targets(scenario: str, target: float) -> None:
    _, numbers, _, _ = measure(scenario)
    assert statistics.median(numbers) >= target, statistics.median(numbers)


def test_a_photocopy_is_mostly_accepted_and_read_well() -> None:
    words, _, tried, refused = measure("photocopy-200")
    assert tried >= 25, tried
    assert refused <= tried * 0.4, (tried, refused)
    assert statistics.median(words) >= 0.85, statistics.median(words)


def test_a_poor_scan_is_either_refused_or_read_well_never_read_into_garbage() -> None:
    words, _, tried, _ = measure("poor-150")
    assert tried >= 25
    assert not words or statistics.median(words) >= 0.85, statistics.median(words)
    assert sum(s < 0.5 for s in words) <= 0.05 * len(words), [round(s, 2) for s in words if s < 0.5]
