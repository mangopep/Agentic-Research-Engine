# ruff: noqa: E501
"""Build the labelled claims that measure the entailment judge (evaluation/entailment-v1.json).

    uv run python scripts/build_entailment_set.py ../datasets/pmc-eval-all evaluation/answer-questions-v1.json

For each development question the paragraph that holds its gold evidence is the passage. Claims:
* **supported**: sentences of that paragraph with a number in them, left as they are;
* **altered** (not supported): the same sentences with one fact changed: a number, a direction (increased or
  decreased, higher or lower, before or after), or a negation;
* **unrelated** (not supported): a sentence from a different paper.

What this measures is whether the judge notices that a sentence no longer says what the paper says. It does not
measure how it treats a faithful paraphrase; that is measured in the answer evaluation, where a correct answer
the judge removes shows as `checks_removed_the_answer`. Only the development corpus is used, so the held-out
benchmarks never touch the judge's threshold. Deterministic: the same inputs give the same file.
"""

import json
import re
import sys
from pathlib import Path

from defusedxml import ElementTree as DefusedET

FLIPS = [
    ("increased", "decreased"), ("decreased", "increased"), ("higher", "lower"), ("lower", "higher"),
    ("greater", "smaller"), ("more", "fewer"), ("before", "after"), ("after", "before"),
    ("significantly", "not significantly"), ("positive", "negative"), ("improved", "worsened"),
    ("majority", "minority"), ("increase", "decrease"),
]  # fmt: skip
AUXILIARY = re.compile(r"\b(was|were|is|are|did|had|has|have)\b")
NUMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w.]*\d)")


def paragraphs(path: Path) -> list[str]:
    root = DefusedET.parse(path).getroot()
    body = root.find(".//body") if root is not None else None
    if body is None:
        return []
    return [" ".join("".join(p.itertext()).split()) for p in body.iter("p")]


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?]) (?=[A-Z])", text) if 40 < len(s) < 300]


def change_number(sentence: str) -> str | None:
    match = NUMBER.search(sentence)
    if not match:
        return None
    value = match.group(1)
    new = f"{float(value) + 0.7:.1f}" if "." in value else str(int(value) * 2 + 3)
    return sentence[: match.start()] + new + sentence[match.end() :]


def flip(sentence: str) -> str | None:
    for a, b in FLIPS:
        m = re.search(rf"\b{a}\b", sentence)
        if m:
            return sentence[: m.start()] + b + sentence[m.end() :]
    return None


def negate(sentence: str) -> str | None:
    m = AUXILIARY.search(sentence)
    if not m or re.search(r"\bnot\b", sentence):
        return None
    return sentence[: m.end()] + " not" + sentence[m.end() :]


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower()


def main(dataset: str, questions: str) -> None:
    items = [q for q in json.loads(Path(questions).read_text()) if q["kind"] == "answerable"]
    out: list[dict[str, object]] = []
    pool: list[tuple[str, str]] = []
    for item in items:
        path = Path(dataset) / f"{item['document']}.xml"
        paras = [p for p in paragraphs(path) if norm(item["evidence"]) in norm(p)]
        if not paras:
            continue
        passage = paras[0][:1800]
        picks = [s for s in sentences(passage) if re.search(r"\d", s)][:2] or sentences(passage)[:1]
        pool.append((item["document"], picks[0] if picks else ""))
        for s in picks:
            out.append(
                {
                    "id": f"{item['id']}-keep",
                    "label": "supported",
                    "kind": "unchanged",
                    "passage": passage,
                    "claim": s,
                }
            )
            for kind, fn in (("number", change_number), ("direction", flip), ("negation", negate)):
                changed = fn(s)
                if changed and changed != s:
                    out.append(
                        {
                            "id": f"{item['id']}-{kind}",
                            "label": "unsupported",
                            "kind": kind,
                            "passage": passage,
                            "claim": changed,
                        }
                    )
    for i, item in enumerate(items):
        other = pool[(i + 7) % len(pool)]
        path = Path(dataset) / f"{item['document']}.xml"
        paras = [p for p in paragraphs(path) if norm(item["evidence"]) in norm(p)]
        if paras and other[0] != item["document"] and other[1]:
            out.append(
                {
                    "id": f"{item['id']}-unrelated",
                    "label": "unsupported",
                    "kind": "unrelated",
                    "passage": paras[0][:1800],
                    "claim": other[1],
                }
            )
    Path("evaluation/entailment-v1.json").write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    labels = [o["label"] for o in out]
    print(
        len(out),
        "claims:",
        labels.count("supported"),
        "supported,",
        labels.count("unsupported"),
        "not supported",
    )


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
