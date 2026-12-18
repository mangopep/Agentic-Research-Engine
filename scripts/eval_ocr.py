# ruff: noqa: E501, RUF001
"""Measure OCR of scientific pages: how many words and numbers are right, which numbers are wrong and why.

    uv run python scripts/eval_ocr.py SPLIT_DIR[,SPLIT_DIR...] [--scenario clean-300|office-200|photocopy-200|poor-150]
        [--variant NAME[,NAME...]] [--papers N] [--step K] [--json]

SPLIT_DIR holds NAME.pdf files of real papers (the text layer of each page is the reference: the exact text of
that page). Pages are drawn as images and damaged the way scanners do (see SCENARIOS), preprocessed by a VARIANT,
read by Tesseract, and compared. Used for development on one set of papers and, once, on a held-out set that was
never looked at.

Words: recall of the reference's words (hyphen and en dash are one glyph to OCR). Numbers: tokens with two digits
or a decimal point, one kind of minus, no leading plus. Reported:

* number recall: the reference's numbers that OCR produced;
* number precision: the numbers OCR produced that are in the reference. A number that is not is a wrong number, the
  dangerous failure: it looks like data and is not;
* the causes of the numbers that were missed or wrong (see `classify`).
"""

import argparse
import io
import json
import re
import statistics
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter, ImageMath, ImageOps
from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_pdf_extractors as harness
from rag_engine.adapters.pdf import parse_tesseract_tsv
from rag_engine.engine.core.extraction import numeric_tokens

PAGES = (1, 2, 3)  # zero-based: pages 2 to 4 of each paper


# --- reference and measures -----------------------------------------------------------------------------------


def words_of(text: str) -> Counter[str]:
    return Counter(harness.words(re.sub(r"[-‐-―−]", " ", text)))


def numbers_of(text: str) -> Counter[str]:
    found: Counter[str] = Counter()
    for token, count in numeric_tokens(text).items():
        token = token.replace("−", "-").lstrip("+")
        if len(token.lstrip("-")) >= 2 or "." in token:
            found[token] += count
    return found


def _edit1(a: str, b: str) -> bool:
    """True when a and b differ by one substituted, added or removed character."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b, strict=True)) == 1
    short, long = sorted((a, b), key=len)
    return any(long[:i] + long[i + 1 :] == short for i in range(len(long)))


def classify(missing: Counter[str], extra: Counter[str]) -> Counter[str]:
    """Why each reference number was not read as it is: pair it with the closest number OCR produced."""
    causes: Counter[str] = Counter()
    spare = list(extra.elements())
    for token in missing.elements():
        bare = token.lstrip("-")
        match = None
        for candidate in spare:
            cb = candidate.lstrip("-")
            if bare == cb:
                cause = "sign lost or added"
            elif bare.replace(".", "") == cb.replace(".", "") and ("." in bare) != ("." in cb):
                cause = "decimal point lost or added"
            elif bare.replace(".", "").replace(",", "") == cb.replace(".", "").replace(",", ""):
                cause = "separator changed"
            elif cb.startswith(bare) and len(cb) <= len(bare) + 2:
                cause = "a following mark (superscript, citation) merged in"
            elif bare.startswith(cb) and len(bare) <= len(cb) + 2:
                cause = "digits dropped from the end"
            elif _edit1(bare, cb):
                cause = "one digit read wrongly"
            else:
                continue
            match = (candidate, cause)
            break
        if match:
            spare.remove(match[0])
            causes[match[1]] += 1
        else:
            causes["not read at all"] += 1
    causes["wrong number with no counterpart (invented)"] += len(spare)
    return causes


# --- damage: what a scanner does ------------------------------------------------------------------------------


def tilt(seed: int, limit: float) -> float:
    return ((seed * 7) % 25 - 12) / 12 * limit


def clean(image: Image.Image, seed: int) -> Image.Image:
    return image


def office_scan(image: Image.Image, seed: int) -> Image.Image:
    tilted = image.rotate(tilt(seed, 1.2), resample=Image.Resampling.BICUBIC, fillcolor=255)
    grainy = ImageChops.add(
        tilted.filter(ImageFilter.GaussianBlur(0.7)),
        Image.effect_noise(tilted.size, 12),
        scale=1,
        offset=-128,
    )
    out = io.BytesIO()
    grainy.save(out, format="JPEG", quality=50)
    return Image.open(io.BytesIO(out.getvalue())).convert("L")


def photocopy(image: Image.Image, seed: int) -> Image.Image:
    tilted = image.rotate(tilt(seed, 1.0), resample=Image.Resampling.BICUBIC, fillcolor=255)
    soft = ImageChops.add(
        tilted.filter(ImageFilter.GaussianBlur(0.6)),
        Image.effect_noise(tilted.size, 15),
        scale=1,
        offset=-128,
    )
    return soft.point(lambda v: 255 if v > 150 else 0).convert("1").convert("L")


def poor_bilevel(image: Image.Image, seed: int) -> Image.Image:
    tilted = image.rotate(tilt(seed, 1.8), resample=Image.Resampling.BICUBIC, fillcolor=255)
    damaged = ImageChops.add(
        tilted.filter(ImageFilter.GaussianBlur(1.1)),
        Image.effect_noise(tilted.size, 40),
        scale=1,
        offset=-128,
    )
    return damaged.point(lambda v: 255 if v > 150 else 0).convert("1").convert("L")


SCENARIOS: dict[str, tuple[int, Callable[[Image.Image, int], Image.Image]]] = {
    "clean-300": (300, clean),
    "office-200": (200, office_scan),
    "photocopy-200": (200, photocopy),
    "poor-150": (150, poor_bilevel),
}


def render(pdf: bytes, page: int, dpi: int) -> Image.Image:
    import pypdfium2

    document = pypdfium2.PdfDocument(pdf)
    try:
        picture: Image.Image = document[page].render(scale=dpi / 72).to_pil()
        return picture.convert("L")
    finally:
        document.close()


# --- preprocessing variants (PIL only: no new dependency) -----------------------------------------------------


def skew_angle(image: Image.Image, limit: float = 3.0, step: float = 0.25) -> float:
    """The tilt, in degrees, that makes the text rows sharpest: the angle at which the sum of squared row
    brightness differences is largest, found on a small, thresholded copy."""
    small = image.copy()
    small.thumbnail((700, 700))
    dark = small.point(lambda v: 255 if v < 140 else 0)
    best, best_score = 0.0, -1.0
    angle = -limit
    while angle <= limit + 1e-9:
        rows = list(
            dark.rotate(angle, resample=Image.Resampling.BILINEAR)
            .resize((1, dark.height), Image.Resampling.BOX)
            .getdata()
        )
        score = sum((a - b) ** 2 for a, b in pairwise(rows))
        if score > best_score:
            best, best_score = angle, score
        angle += step
    return best


def deskew(image: Image.Image) -> Image.Image:
    angle = skew_angle(image)
    return (
        image if abs(angle) < 0.2 else image.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=255)
    )


def contrast(image: Image.Image) -> Image.Image:
    return ImageOps.autocontrast(image, cutoff=1).filter(
        ImageFilter.UnsharpMask(radius=1.5, percent=120, threshold=3)
    )


def adaptive(image: Image.Image) -> Image.Image:
    """White unless a pixel is clearly darker than its neighbourhood: a local threshold that copes with uneven
    lighting and grain, made with a box blur only."""
    local = image.filter(ImageFilter.BoxBlur(max(15, image.width // 80)))
    result = ImageMath.lambda_eval(
        lambda a: (a["image"] >= a["local"] * 0.88) * 255, image=image, local=local
    )
    converted: Image.Image = result.convert("L")
    return converted


Variant = tuple[
    int | None, Callable[[Image.Image], Image.Image], tuple[str, ...]
]  # dpi to draw again at, image step, tesseract args
VARIANTS: dict[str, Variant] = {
    "baseline": (None, lambda im: im, ()),
    "dpi400": (400, lambda im: im, ()),
    "contrast": (None, contrast, ()),
    "deskew": (None, deskew, ()),
    "adaptive": (None, adaptive, ()),
    "deskew+contrast": (None, lambda im: contrast(deskew(im)), ()),
    "psm6": (None, lambda im: im, ("--psm", "6")),
    "psm4": (None, lambda im: im, ("--psm", "4")),
}


def tesseract(image: Image.Image, *arguments: str) -> tuple[str, float]:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    done = subprocess.run(  # noqa: S603  fixed command
        ["tesseract", "stdin", "stdout", "-l", "eng", *arguments, "tsv"],  # noqa: S607
        input=buffer.getvalue(), capture_output=True, check=True, timeout=180,
    )  # fmt: skip
    page = parse_tesseract_tsv(done.stdout.decode(errors="replace"))
    return page.text, page.confidence


# --- the experiment -------------------------------------------------------------------------------------------


def pages_of(directories: list[Path], papers: int | None, step: int) -> list[tuple[str, bytes, int, str]]:
    found = []
    files = sorted(p for d in directories for p in d.glob("*.pdf"))[::step]
    for path in files[:papers]:
        pdf = path.read_bytes()
        reader = PdfReader(io.BytesIO(pdf))
        for page in PAGES:
            if page >= len(reader.pages):
                continue
            truth = reader.pages[page].extract_text() or ""
            if sum(words_of(truth).values()) >= 150:  # a page of text, not mostly figure
                found.append((path.stem, pdf, page, truth))
    return found


def measure(pages: list[tuple[str, bytes, int, str]], scenario: str, variant: str) -> dict[str, object]:
    dpi, damage = SCENARIOS[scenario]
    redraw, step, arguments = VARIANTS[variant]
    word_scores, recalls, precisions = [], [], []
    causes: Counter[str] = Counter()
    seconds = 0.0
    for n, (_, pdf, page, truth) in enumerate(pages):
        image = damage(render(pdf, page, dpi), n * 10 + page)
        if redraw and redraw != dpi:  # a scanner does not offer more: enlarge what it gave
            factor = redraw / dpi
            image = image.resize(
                (round(image.width * factor), round(image.height * factor)), Image.Resampling.LANCZOS
            )
        started = time.monotonic()
        text, _ = tesseract(step(image), *arguments)
        seconds += time.monotonic() - started
        want, got = words_of(truth), words_of(text)
        word_scores.append(sum(min(c, got[w]) for w, c in want.items()) / sum(want.values()))
        wn, gn = numbers_of(truth), numbers_of(text)
        if wn:
            recalls.append(sum(min(c, gn[t]) for t, c in wn.items()) / sum(wn.values()))
        if gn:
            precisions.append(sum(min(c, wn[t]) for t, c in gn.items()) / sum(gn.values()))
        causes += classify(wn - gn, gn - wn)
    return {
        "scenario": scenario, "variant": variant, "pages": len(pages),
        "word_recall_median": round(statistics.median(word_scores), 4),
        "number_recall_median": round(statistics.median(recalls), 4),
        "number_recall_worst": round(min(recalls), 4),
        "number_precision_median": round(statistics.median(precisions), 4),
        "number_precision_worst": round(min(precisions), 4),
        "seconds_per_page": round(seconds / len(pages), 2),
        "number_error_causes": dict(causes.most_common()),
    }  # fmt: skip


def read_page(pdf: bytes, page: int, scenario: str, variant: str, n: int) -> str:
    dpi, damage = SCENARIOS[scenario]
    redraw, step, arguments = VARIANTS[variant]
    image = damage(render(pdf, page, dpi), n * 10 + page)
    if redraw and redraw != dpi:
        factor = redraw / dpi
        image = image.resize(
            (round(image.width * factor), round(image.height * factor)), Image.Resampling.LANCZOS
        )
    return tesseract(step(image), *arguments)[0]


def agreement(
    pages: list[tuple[str, bytes, int, str]], scenario: str, first: str, second: str
) -> list[dict[str, object]]:
    """For each page: how far two different readings of it agree on the numbers, and how right the numbers are
    that both readings gave (the agreed ones) and that the first gave. The reference is only used to score."""
    rows = []
    for n, (name, pdf, page, truth) in enumerate(pages):
        a, b = (
            numbers_of(read_page(pdf, page, scenario, first, n)),
            numbers_of(read_page(pdf, page, scenario, second, n)),
        )
        wn = numbers_of(truth)
        both = a & b
        biggest = max(sum(a.values()), sum(b.values()))
        rows.append({
            "paper": name, "page": page, "numbers_read": sum(a.values()), "numbers_agreed": sum(both.values()),
            "agreement": round(sum(both.values()) / biggest, 4) if biggest else 1.0,
            "agreed_correct": sum(min(c, wn[t]) for t, c in both.items()),
            "read_correct": sum(min(c, wn[t]) for t, c in a.items()),
            "reference_numbers": sum(wn.values()),
        })  # fmt: skip
    return rows


IMPLAUSIBLE = re.compile(
    r"^[-+]?\d*\.\d*\.\d*"  # two decimal points: two numbers run together (47.349.7)
    r"|^[-+]?0\d"  # a leading zero then a digit (008, 09): a mis-read axis or a split number
    r"|\d{9,}"  # a very long run of digits
    r"|^\d+,\d{1,2}$"  # a decimal comma (4,3) where the paper writes a point; ambiguous with a list
)


def implausible_share(text: str) -> tuple[int, int]:
    """(implausible numbers, numbers) among the words of an OCR text that hold digits."""
    words = [w.strip("()[];:%") for w in text.split() if any(c.isdigit() for c in w)]
    return sum(bool(IMPLAUSIBLE.search(w)) for w in words), len(words)


def suspicion(
    pages: list[tuple[str, bytes, int, str]], scenario: str, variant: str
) -> list[dict[str, object]]:
    rows = []
    for n, (name, pdf, page, truth) in enumerate(pages):
        text = read_page(pdf, page, scenario, variant, n)
        bad, total = implausible_share(text)
        wn, gn = numbers_of(truth), numbers_of(text)
        rows.append({
            "paper": name, "page": page, "implausible": bad, "numeric_words": total,
            "numbers_read": sum(gn.values()), "read_correct": sum(min(c, wn[t]) for t, c in gn.items()),
            "reference_numbers": sum(wn.values()),
        })  # fmt: skip
    return rows


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("directories")
    parser.add_argument("--scenario", default="clean-300")
    parser.add_argument("--variant", default="baseline")
    parser.add_argument("--papers", type=int)
    parser.add_argument("--step", type=int, default=1, help="take every STEP-th paper")
    parser.add_argument("--suspicion", help="VARIANT: per page, how many numbers look impossible")
    parser.add_argument("--agreement", help="FIRST,SECOND variants: per page, how far two readings agree")
    arguments = parser.parse_args(argv)
    pages = pages_of([Path(d) for d in arguments.directories.split(",")], arguments.papers, arguments.step)
    if arguments.suspicion:
        for scenario in arguments.scenario.split(","):
            for row in suspicion(pages, scenario, arguments.suspicion):
                print("OCR_PAGE", json.dumps({"scenario": scenario, **row}), flush=True)
        return 0
    if arguments.agreement:
        first, second = arguments.agreement.split(",")
        for scenario in arguments.scenario.split(","):
            for row in agreement(pages, scenario, first, second):
                print("OCR_PAGE", json.dumps({"scenario": scenario, **row}), flush=True)
        return 0
    for scenario in arguments.scenario.split(","):
        for variant in arguments.variant.split(","):
            print("OCR_EVAL", json.dumps(measure(pages, scenario, variant)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
