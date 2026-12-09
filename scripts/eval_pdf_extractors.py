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
* number precision >= 0.97: the share of numeric tokens in the PDF text that the reference has
  (extra numbers are page numbers and headers, so this is reported, and gates only with a margin)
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
import re
import resource
import statistics
import sys
import time
import unicodedata
from collections import Counter
from multiprocessing.connection import Connection
from pathlib import Path

import boto3
from botocore import UNSIGNED
from botocore.config import Config

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from rag_engine.adapters.jats import JatsExtractor
from rag_engine.engine.core.extraction import BlockKind, numeric_tokens

BUCKET = "pmc-oa-opendata"
TARGETS = {"word_recall": 0.95, "order": 0.90, "number_recall": 0.97, "number_precision": 0.97}
MAX_SECONDS_PER_PAGE, MAX_GROWTH_MIB = 3.0, 512
MAX_EXTRACT_SECONDS = 300
LICENCES = {"CC0", "CC BY"}  # the permissive ones the rights policy prefers
WORD = re.compile(r"[^\W_]+(?:[-'\u2019][^\W_]+)*", re.UNICODE)
PREFIXES = ("PMC95", "PMC96", "PMC97", "PMC98")  # recent, so modern two-column layouts


def s3() -> object:
    return boto3.client("s3", region_name="us-east-1", config=Config(signature_version=UNSIGNED))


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


CANDIDATES = {"pdfminer.six": pdfminer_text, "pypdf": pypdf_text, "pdfplumber": pdfplumber_text}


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
    connection: Connection, name: str, pdf: bytes, truth_words: list[str], truth_numbers: Counter[str]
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
            "number_precision": round(n_found / max(sum(got_numbers.values()), 1), 4),
        }
    )
    connection.close()


def measure(name: str, pdf: bytes, truth_words: list[str], truth_numbers: Counter[str]) -> dict[str, object]:
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_measure_isolated, args=(send, name, pdf, truth_words, truth_numbers))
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


def main() -> None:
    directory, count = Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 12
    if any(directory.iterdir()):
        raise SystemExit("DIR must be empty")
    client = s3()
    results: dict[str, list[dict[str, object]]] = {name: [] for name in CANDIDATES}
    documents = []
    for meta in sample(client, count):
        pmcid = f"{meta['pmcid']}.{meta['version']}"
        pdf, xml = fetch(client, str(meta["pdf_url"])), fetch(client, str(meta["xml_url"]))
        (directory / f"{pmcid}.pdf").write_bytes(pdf)
        (directory / f"{pmcid}.xml").write_bytes(xml)
        truth_words, truth_numbers = reference(xml)
        if len(truth_words) < 500:
            continue  # too short to say anything
        documents.append({"id": pmcid, "licence": meta["license_code"], "reference_words": len(truth_words)})
        for name in CANDIDATES:
            results[name].append({"id": pmcid, **measure(name, pdf, truth_words, truth_numbers)})
    summary: dict[str, object] = {}
    for name, rows in results.items():
        ok = [r for r in rows if "failed" not in r]
        entry: dict[str, object] = {"documents": len(rows), "failed": len(rows) - len(ok)}
        for metric in (*TARGETS, "seconds_per_page", "growth_mib"):
            values = [float(r[metric]) for r in ok]  # type: ignore[arg-type]
            if values:
                entry[metric] = {
                    "median": round(statistics.median(values), 4),
                    "worst": min(values) if metric in TARGETS else max(values),
                }
        summary[name] = entry
    print(
        "PDF_EVAL "
        + json.dumps({"targets": TARGETS, "documents": documents, "summary": summary, "rows": results})
    )


if __name__ == "__main__":
    main()
