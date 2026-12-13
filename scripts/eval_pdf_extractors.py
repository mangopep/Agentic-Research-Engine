"""Compare PDF text extractors on real PMC Open Access articles that also ship authoritative JATS XML.

The XML body, read by our JATS extractor, is the reference. It is machine-made, not human-reviewed:
it measures how much of the real text a PDF extractor recovers, and in what order. It does not
replace the human-reviewed ground truth the extraction milestone needs, and a PDF extractor that
passes here has not been shown correct for tables, equations or scanned pages.

Targets, fixed before the first run and not changed to fit a result (per document, then the median
and the worst over documents are reported separately, never averaged into one score):

* word recall >= 0.95: the share of the reference's words found in the extracted text
* order score >= 0.90: the longest common subsequence of the words, over the reference length
* number recall >= 0.97: the share of the reference's numeric tokens found, with sign and separators
* number precision (reported, not a target): the share of numeric tokens in the PDF text that the whole
  reference article has, including tables, captions and references. The first definition compared against
  body text only, which no extractor can meet (run 2: about 0.3 for all), so it was replaced before any
  comparison used it. Page numbers and running headers keep it below 1 for every extractor
* heading recall >= 0.90 and heading order >= 0.90: the reference's section headings found in the
  text, and found in the reference's order
* table cell recall >= 0.90: the share of the reference's table-cell words found in the text
* table row integrity >= 0.80: the share of reference rows (two or more cells) whose cells all
  appear, in order, within a window the length of the row. This is what flattening a table into
  scrambled columns breaks
* equation number recall >= 0.80: the share of the numbers inside display formulas that are found
* time: at most 3 s per page; peak memory growth at most 512 MiB

Candidates are installed only for this run (`uv run --no-project --with ...`), so none becomes a
dependency before it is chosen. PyMuPDF is not a candidate: its AGPL licence is outside the
dependency policy.

Usage: uv run --no-project --with boto3 --with pdfminer.six --with pypdf --with pdfplumber \
         --with defusedxml python scripts/eval_pdf_extractors.py DIR [N]
DIR is an empty directory made for this run; downloaded files are untrusted data and stay in it.
Each parser runs in a fresh child process with a 300-second hard timeout, so its peak RSS is
measured independently and a hung parser is terminated. This is a measurement harness, not the
production parser isolation boundary.
"""

import difflib
import hashlib
import io
import json
import multiprocessing
import os
import re
import resource
import statistics
import sys
import time
import unicodedata
from collections import Counter
from collections.abc import Iterator, Sequence
from itertools import pairwise
from multiprocessing.connection import Connection
from pathlib import Path

import boto3
from botocore import UNSIGNED
from botocore.config import Config

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from rag_engine.adapters.jats import JatsExtractor
from rag_engine.engine.core.extraction import Block, BlockKind, numeric_tokens

BUCKET = "pmc-oa-opendata"
TARGETS = {
    "word_recall": 0.95, "order": 0.90, "paragraph_order": 0.90, "number_recall": 0.97,
    "heading_recall": 0.90, "heading_order": 0.90, "table_cell_recall": 0.90,
    "table_row_integrity": 0.80, "equation_number_recall": 0.80,
}  # fmt: skip
MAX_SECONDS_PER_PAGE, MAX_GROWTH_MIB = 3.0, 512
MAX_EXTRACT_SECONDS = 300
MAX_EXAMINED = (
    1500  # candidates read while sampling; a sample that cannot be filled by then is reported short
)
LICENCES = {"CC0", "CC BY"}  # the permissive ones the rights policy prefers
WORD = re.compile(r"[^\W_]+(?:[-'\u2019][^\W_]+)*", re.UNICODE)
PREFIXES = ("PMC95", "PMC96", "PMC97", "PMC98")  # recent, so modern two-column layouts


def s3() -> object:
    return boto3.client(
        "s3",
        region_name="us-east-1",
        config=Config(
            signature_version=UNSIGNED, connect_timeout=10, read_timeout=60, retries={"max_attempts": 3}
        ),
    )


def sample(client: object, count: int) -> list[dict[str, object]]:
    """Modern, permissively licensed articles with a PDF and XML, spread over the prefixes."""
    chosen: list[dict[str, object]] = []
    per = max(1, count // len(PREFIXES) + 1)
    for prefix in PREFIXES:
        page = client.list_objects_v2(Bucket=BUCKET, Prefix=f"metadata/{prefix}", MaxKeys=400)  # type: ignore[attr-defined]
        taken = 0
        for item in page.get("Contents", [])[::7]:
            meta = json.loads(client.get_object(Bucket=BUCKET, Key=item["Key"])["Body"].read())  # type: ignore[attr-defined]
            if (
                meta.get("license_code") in LICENCES
                and not meta.get("is_historical_ocr")
                and not meta.get("is_retracted")
                and meta.get("pdf_url")
                and meta.get("xml_url")
            ):
                chosen.append(meta)
                taken += 1
            if taken >= per:
                break
    return chosen[:count]


def classify(xml: bytes) -> str | None:
    """`tables` (at least two tables and ten rows), `equations` (at least two display formulas) or
    `general` (long, with at least five headings). None if it is none of these."""
    doc = JatsExtractor().extract(xml, "application/xml")
    tables = [b for b in doc.blocks if b.kind is BlockKind.TABLE]
    rows = sum(len(r) if isinstance(r := b.attributes.get("rows"), list) else 0 for b in tables)
    equations = sum(1 for b in doc.blocks if b.kind is BlockKind.EQUATION)
    headings = sum(1 for b in doc.blocks if b.kind is BlockKind.HEADING)
    if len(tables) >= 2 and rows >= 10:
        return "tables"
    if equations >= 2:
        return "equations"
    return "general" if headings >= 5 else None


def stratified(client: object, count: int) -> list[tuple[dict[str, object], str, bytes]]:
    """Articles chosen so that tables and formulas are really in the set: 40 percent with tables, 30
    percent with formulas, the rest ordinary long articles. The XML is fetched here to classify them."""
    quota = {"tables": -(-count * 4 // 10), "equations": -(-count * 3 // 10)}
    if os.environ.get("PDF_EVAL_NO_EQUATIONS"):  # formula papers are rare and slow to find
        quota["equations"] = 0
    quota["general"] = count - quota["tables"] - quota["equations"]
    picked: list[tuple[dict[str, object], str, bytes]] = []
    seen: set[str] = set()
    for folder in os.environ.get("PDF_EVAL_EXCLUDE", "/nonexistent").split(":"):
        for used in Path(folder).glob("*.pdf"):
            seen.add(used.stem.split(".")[0])  # papers already in another dataset are never taken again
    examined = 0
    for prefix in PREFIXES:
        page = client.list_objects_v2(Bucket=BUCKET, Prefix=f"metadata/{prefix}", MaxKeys=1000)  # type: ignore[attr-defined]
        for item in page.get("Contents", [])[::3]:
            if all(v <= 0 for v in quota.values()):
                return picked
            meta = json.loads(client.get_object(Bucket=BUCKET, Key=item["Key"])["Body"].read())  # type: ignore[attr-defined]
            if not (
                meta.get("license_code") in LICENCES
                and not meta.get("is_historical_ocr")
                and not meta.get("is_retracted")
                and meta.get("pdf_url")
                and meta.get("xml_url")
                and meta["pmcid"] not in seen
            ):
                continue
            examined += 1
            if examined % 20 == 0:
                print(
                    f"sampling: examined {examined}, picked {len(picked)}, wanted left {quota}",
                    file=sys.stderr,
                    flush=True,
                )
            if examined > MAX_EXAMINED:
                return picked
            xml = fetch(client, str(meta["xml_url"]))
            kind = classify(xml)
            if kind and quota[kind] > 0:
                quota[kind] -= 1
                seen.add(str(meta["pmcid"]))
                picked.append((meta, kind, xml))
    return picked


def fetch(client: object, url: str) -> bytes:
    """`s3://bucket/key?md5=...`: the bytes, checked against the md5 the dataset publishes."""
    key, _, query = url.removeprefix(f"s3://{BUCKET}/").partition("?md5=")
    body = client.get_object(Bucket=BUCKET, Key=key)["Body"].read()  # type: ignore[attr-defined]
    if query and hashlib.md5(body, usedforsecurity=False).hexdigest() != query:
        raise ValueError(f"checksum mismatch for {key}")
    return bytes(body)


def words(text: str) -> list[str]:
    return [w.lower() for w in WORD.findall(unicodedata.normalize("NFKC", text))]


def reference(xml: bytes) -> tuple[list[str], Counter[str]]:
    doc = JatsExtractor().extract(xml, "application/xml")
    body = " ".join(
        b.text for b in doc.blocks if b.kind in {BlockKind.PARAGRAPH, BlockKind.HEADING, BlockKind.LIST_ITEM}
    )
    return words(body), numeric_tokens(body)


def all_titles(xml: bytes) -> list[list[str]]:
    """Every title the publisher gave: sections, back matter, abstract, and the article's own title."""
    from defusedxml import ElementTree

    root = ElementTree.fromstring(xml, forbid_dtd=False)
    found = []
    for element in root.iter():
        name = element.tag.rsplit("}", 1)[-1]
        if name in {"title", "article-title"}:
            text = table_words("".join(element.itertext()))
            if text:
                found.append(text)
    return found


def full_numbers(blocks: Sequence[Block]) -> Counter[str]:
    """Every number anywhere in the article: text, captions, table cells, references."""
    found: Counter[str] = Counter()
    for block in blocks:
        found += numeric_tokens(block.text)
        rows = block.attributes.get("rows")
        if isinstance(rows, list):
            for row in rows:
                for cell in row:
                    found += numeric_tokens(str(cell))
    return found


def table_words(text: str) -> list[str]:
    """Words for comparing table cells: letters and digits only, so `P-value` and `p value` agree."""
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).lower())


def structure(xml: bytes) -> dict[str, object]:
    """What the reference says about headings, table rows and formulas, to score structure with."""
    doc = JatsExtractor().extract(xml, "application/xml")
    rows: list[list[str]] = []
    for b in doc.blocks:
        table = b.attributes.get("rows")
        if b.kind is BlockKind.TABLE and isinstance(table, list):
            rows += [[str(c) for c in row] for row in table if len(row) >= 2]
    return {
        "headings": [words(b.text) for b in doc.blocks if b.kind is BlockKind.HEADING and b.text],
        "rows": [r for r in ([table_words(c) for c in row if table_words(c)] for row in rows) if len(r) >= 2],
        "full_numbers": full_numbers(doc.blocks),
        "all_titles": all_titles(xml),
        "equation_numbers": sum(
            (numeric_tokens(b.text) for b in doc.blocks if b.kind is BlockKind.EQUATION), Counter()
        ),
    }


def _find(haystack: list[str], needle: list[str], start: int = 0) -> int:
    """Index just after the first in-order occurrence of the needle's words at or after `start`, or -1."""
    n = len(needle)
    for i in range(start, len(haystack) - n + 1):
        if haystack[i : i + n] == needle:
            return i + n
    return -1


def _row_intact(got: list[str], row: list[list[str]]) -> bool:
    """The row's cells appear in order and close together. The first cell can match many places in a
    paper (the word "number" does), so every occurrence is tried as the start, not only the first."""
    length = sum(len(cell) for cell in row)
    room = length + 2 + length // 5
    start = 0
    while (end := _find(got, row[0], start)) >= 0:
        at = end
        for cell in row[1:]:
            hit = _find(got, cell, at)
            if hit < 0 or hit - (end - len(row[0])) > room:
                break
            at = hit
        else:
            return True
        start = end - len(row[0]) + 1
    return False


def paragraph_order(xml: bytes, got: list[str]) -> float | None:
    """How often the reference's paragraphs come in the right sequence in the extracted text. Each paragraph
    of 20 words or more is found by its first 8 words; the score is the share of neighbouring pairs that are
    in order. Unlike the word-level order score it is not lowered by text that the XML and the PDF place in
    different spots (figure legends sit inline in the XML and by the figure in the PDF)."""
    index: dict[tuple[str, ...], int] = {}
    for i in range(len(got) - 7):
        index.setdefault(tuple(got[i : i + 8]), i)
    found = []
    for block in JatsExtractor().extract(xml, "application/xml").blocks:
        if block.kind is not BlockKind.PARAGRAPH:
            continue
        paragraph = words(block.text)
        if len(paragraph) >= 20 and (position := index.get(tuple(paragraph[:8]))) is not None:
            found.append(position)
    pairs = len(found) - 1
    return sum(b > a for a, b in pairwise(found)) / pairs if pairs > 0 else None


def structure_scores(text: str, ref: dict[str, object]) -> dict[str, float | None]:
    got = words(text)
    headings: list[list[str]] = ref["headings"]  # type: ignore[assignment]
    found = in_order = 0
    cursor = 0
    for heading in headings:
        if _find(got, heading) >= 0:
            found += 1
        after = _find(got, heading, cursor)
        if after >= 0:
            in_order += 1
            cursor = after
    rows: list[list[list[str]]] = ref["rows"]  # type: ignore[assignment]
    table_got = table_words(text)
    table_present = Counter(table_got)
    cell_words = Counter(w for row in rows for cell in row for w in cell)
    cells_found = sum(min(n, table_present[w]) for w, n in cell_words.items())
    intact = sum(_row_intact(table_got, row) for row in rows)
    wanted: Counter[str] = ref["equation_numbers"]  # type: ignore[assignment]
    numbers = numeric_tokens(text)
    cell_total, equation_total = sum(cell_words.values()), sum(wanted.values())
    # None means the reference has nothing of that kind, so there is nothing to score: not zero.
    return {
        "heading_recall": found / len(headings) if headings else None,
        "heading_order": in_order / len(headings) if headings else None,
        "table_cell_recall": cells_found / cell_total if cell_total else None,
        "table_row_integrity": intact / len(rows) if rows else None,
        "equation_number_recall": (
            sum(min(n, numbers[t]) for t, n in wanted.items()) / equation_total if equation_total else None
        ),
    }


def pdfminer_text(pdf: bytes) -> tuple[str, int]:
    from pdfminer.high_level import extract_pages, extract_text

    pages = sum(1 for _ in extract_pages(io.BytesIO(pdf)))
    return extract_text(io.BytesIO(pdf)), pages


def pypdf_text(pdf: bytes) -> tuple[str, int]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf))
    return "\n".join(page.extract_text() or "" for page in reader.pages), len(reader.pages)


def pdfplumber_text(pdf: bytes) -> tuple[str, int]:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(pdf)) as document:
        return "\n".join(page.extract_text() or "" for page in document.pages), len(document.pages)


def docling_text(pdf: bytes) -> tuple[str, int]:
    """Docling (MIT) reading the PDF with its layout and table models, as Markdown."""
    from docling.datamodel.base_models import DocumentStream
    from docling.document_converter import DocumentConverter

    result = DocumentConverter().convert(DocumentStream(name="d.pdf", stream=io.BytesIO(pdf)))
    return result.document.export_to_markdown(), len(result.document.pages)


def ocr_text(pdf: bytes) -> tuple[str, int]:
    """Every page drawn as an image (pypdfium2) and read by Tesseract: what a scanned page would get."""
    import subprocess

    import pypdfium2

    document = pypdfium2.PdfDocument(pdf)
    out = []
    for page in document:
        image = page.render(scale=300 / 72).to_pil()
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        done = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "eng"],  # noqa: S607
            input=buffer.getvalue(), capture_output=True, check=True, timeout=120,
        )  # fmt: skip
        out.append(done.stdout.decode(errors="replace"))
    return "\n".join(out), len(document)


CANDIDATES = {
    "pdfminer.six": pdfminer_text, "pypdf": pypdf_text, "pdfplumber": pdfplumber_text,
    "docling": docling_text, "tesseract-ocr": ocr_text,
}  # fmt: skip


def order_score(truth: list[str], got: list[str]) -> float:
    """LCS of the words over the reference length, on a bounded prefix so that it stays cheap."""
    limit = 4000
    a, b = truth[:limit], got[: limit * 2]
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return sum(block.size for block in matcher.get_matching_blocks()) / max(len(a), 1)


def _rss_mib(max_rss: int, platform: str = sys.platform) -> float:
    """Convert ru_maxrss to MiB (bytes on macOS, KiB on Linux)."""
    bytes_used = max_rss if platform == "darwin" else max_rss * 1024
    return bytes_used / (1024 * 1024)


def _measure_isolated(
    connection: Connection,
    name: str,
    pdf: bytes,
    truth_words: list[str],
    truth_numbers: Counter[str],
    ref: dict[str, object],
) -> None:
    """Run one untrusted parser in a fresh process so its peak RSS is independent of other runs."""
    started = time.perf_counter()
    try:
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        text, pages = CANDIDATES[name](pdf)
    except Exception as error:
        connection.send({"failed": type(error).__name__})
        connection.close()
        return
    seconds = time.perf_counter() - started
    growth = max(0.0, _rss_mib(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) - _rss_mib(before))
    got_words = Counter(words(text))
    wanted = Counter(truth_words)
    found = sum(min(n, got_words[w]) for w, n in wanted.items())
    got_numbers = numeric_tokens(text)
    n_found = sum(min(n, got_numbers[t]) for t, n in truth_numbers.items())
    connection.send(
        {
            "pages": pages,
            "seconds_per_page": round(seconds / max(pages, 1), 3),
            "growth_mib": round(growth, 1),
            "word_recall": round(found / max(len(truth_words), 1), 4),
            "order": round(order_score(truth_words, words(text)), 4),
            "number_recall": round(n_found / max(sum(truth_numbers.values()), 1), 4),
            "number_precision": round(
                sum(min(n, ref["full_numbers"][t]) for t, n in got_numbers.items())  # type: ignore[index]
                / max(sum(got_numbers.values()), 1),
                4,
            ),
            **{k: None if v is None else round(v, 4) for k, v in structure_scores(text, ref).items()},
        }
    )
    connection.close()


def measure(
    name: str, pdf: bytes, truth_words: list[str], truth_numbers: Counter[str], ref: dict[str, object]
) -> dict[str, object]:
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(
        target=_measure_isolated, args=(send, name, pdf, truth_words, truth_numbers, ref)
    )
    process.start()
    send.close()
    process.join(MAX_EXTRACT_SECONDS)
    if process.is_alive():
        process.terminate()
        process.join()
        process.close()
        receive.close()
        return {"failed": "Timeout"}
    if process.exitcode != 0 or not receive.poll():
        process.close()
        receive.close()
        return {"failed": f"WorkerExit{process.exitcode}"}
    result: dict[str, object] = receive.recv()
    process.close()
    receive.close()
    return result


def papers(client: object, directory: Path, count: int) -> Iterator[tuple[str, str, str, bytes, bytes]]:
    """The papers to measure. With PDF_EVAL_DATASET set, a saved dataset (pairs of NAME.pdf and NAME.xml
    with a licences.json), so every run measures the same papers. Otherwise a new stratified sample,
    saved into DIR so it can be kept and reused."""
    fixed = os.environ.get("PDF_EVAL_DATASET")
    if fixed:
        licences = json.loads((Path(fixed) / "licences.json").read_text())
        for pdf_path in sorted(Path(fixed).glob("*.pdf")):
            xml = pdf_path.with_suffix(".xml").read_bytes()
            yield (
                pdf_path.stem,
                licences[pdf_path.stem],
                classify(xml) or "general",
                pdf_path.read_bytes(),
                xml,
            )
        return
    saved: dict[str, str] = {}
    for meta, kind, xml in stratified(client, count):
        pmcid = f"{meta['pmcid']}.{meta['version']}"
        pdf = fetch(client, str(meta["pdf_url"]))
        (directory / f"{pmcid}.pdf").write_bytes(pdf)
        (directory / f"{pmcid}.xml").write_bytes(xml)
        saved[pmcid] = str(meta["license_code"])
        (directory / "licences.json").write_text(json.dumps(saved, indent=1))
        yield pmcid, str(meta["license_code"]), kind, pdf, xml


def main() -> None:
    directory, count = Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 12
    if any(directory.iterdir()):
        raise SystemExit("DIR must be empty")
    client = s3()
    if os.environ.get("PDF_EVAL_SAMPLE_ONLY"):
        saved = [(pmcid, kind) for pmcid, _, kind, _, _ in papers(client, directory, count)]
        print("SAMPLED", json.dumps(saved))
        return
    chosen = os.environ.get("PDF_EVAL_ONLY", ",".join(CANDIDATES)).split(",")
    results: dict[str, list[dict[str, object]]] = {name: [] for name in chosen}
    documents = []
    for pmcid, licence, kind, pdf, xml in papers(client, directory, count):
        truth_words, truth_numbers = reference(xml)
        if len(truth_words) < 500:
            continue  # too short to say anything
        documents.append({"id": pmcid, "kind": kind, "licence": licence, "reference_words": len(truth_words)})
        ref = structure(xml)
        for name in chosen:
            results[name].append({"id": pmcid, **measure(name, pdf, truth_words, truth_numbers, ref)})
    summary: dict[str, object] = {}
    for name, rows in results.items():
        ok = [r for r in rows if "failed" not in r]
        entry: dict[str, object] = {"documents": len(rows), "failed": len(rows) - len(ok)}
        for metric in (*TARGETS, "seconds_per_page", "growth_mib"):
            values = [float(r[metric]) for r in ok if r.get(metric) is not None]  # type: ignore[arg-type]
            if values:
                entry[metric] = {
                    "median": round(statistics.median(values), 4),
                    "worst": min(values) if metric in TARGETS else max(values),
                    "scored": len(values),  # documents that had something of this kind to score
                }
        summary[name] = entry
    print(
        "PDF_EVAL "
        + json.dumps({"targets": TARGETS, "documents": documents, "summary": summary, "rows": results})
    )


if __name__ == "__main__":
    main()
