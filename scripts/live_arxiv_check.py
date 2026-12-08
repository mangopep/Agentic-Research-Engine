"""A bounded check against the real arXiv, run by hand and never by CI.

    python scripts/live_arxiv_check.py

Makes three requests, spaced by arXiv's required three seconds: two API pages (the newest five
revisions in cs.AI, then the same again from the checkpoint) and one PDF of the first result.
Uses the production transport: real DNS, real TLS, only public addresses. Prints one JSON result
and exits 0 only if every check holds.
"""

import asyncio
import hashlib
import json
import sys
from datetime import timedelta

from rag_engine.adapters.arxiv.client import ArxivClient, ClientConfig
from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource


async def check() -> dict[str, object]:
    client = ArxivClient(ClientConfig())
    source = ArxivSource(
        ArxivConfig(
            categories=("cs.AI",),
            page_size=5,
            max_documents=5,
            overlap=timedelta(0),
            max_pdf_bytes=60 * 2**20,
        ),
        client,
    )
    problems: list[str] = []
    try:
        first = source.discover_since(None)
        refs = [ref async for ref in first]
        if len(refs) != 5:
            problems.append(f"expected 5 references, got {len(refs)}")
        for ref in refs:
            if not (ref.revision and ref.updated_at and ref.updated_at.tzinfo and ref.source_url):
                problems.append(f"incomplete reference {ref.external_id}")
            if not ref.metadata.get("authors") or ref.metadata.get("license") is not None:
                problems.append(f"unexpected metadata for {ref.external_id}")
        checkpoint = first.checkpoint
        if checkpoint is None:
            problems.append("no checkpoint after a finished run")
        again = source.discover_since(checkpoint)
        repeated = [ref async for ref in again]
        # Inclusive boundary: only revisions at or after the watermark may come back.
        if checkpoint and any(
            r.updated_at and r.updated_at.isoformat() < json.loads(checkpoint.value)["watermark"]
            for r in repeated
        ):
            problems.append("a second run returned something older than the watermark")
        async with await source.open(refs[0].external_id, refs[0].revision) as download:
            digest = hashlib.sha256()
            head = b""
            async for piece in download:
                head = head or piece[:5]
                digest.update(piece)
            if head != b"%PDF-" or download.sha256 != digest.hexdigest() or download.size < 1000:
                problems.append("the PDF did not verify")
            size = download.size
    finally:
        await client.close()
    return {
        "ok": not problems, "problems": problems, "first_run": len(refs), "second_run": len(repeated),
        "report_first": first.report.__dict__ | {"rejected": len(first.report.rejected)},
        "sample": {"id": refs[0].external_id, "revision": refs[0].revision, "title": refs[0].title[:60]},
        "pdf_bytes": size,
    }  # fmt: skip


if __name__ == "__main__":
    result = asyncio.run(check())
    print(json.dumps(result, indent=2, default=str))
    sys.exit(0 if result["ok"] else 1)
