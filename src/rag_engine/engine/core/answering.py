"""Answers that can be checked: numbered evidence in, a cited answer out, and rules that run on the result.

The checks here are plain code, not a model's opinion, so they behave the same every run:

* **known citations**: every `[n]` in the answer names a passage that was shown to the model;
* **cited claims**: every sentence with content carries a citation;
* **numbers come from the source**: each number in a sentence appears in one of the passages that sentence
  cites (the same digits, and the same sign when the answer states one);
* **no numbers from unverified OCR**: a number whose only support is a passage marked
  `numbers_unverified` is a violation, however well the text reads. OCR may have misread the digits and
  nothing here can tell;
* **no copying what may not be copied**: a long run of words taken from a passage whose rights do not allow
  quotation is a violation.

What these checks do not show: that a cited passage *supports* the claim. A sentence can cite a real passage
and still say something the passage does not. A model-based support check (`SupportJudge`) is a separate,
optional step and is itself measured, not trusted.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from rag_engine.engine.core.retrieval import Passage

REFUSAL = "The provided papers do not contain enough information to answer this."
VERBATIM_RUN_WORDS = 15

CITATION = re.compile(r"\[(\d+(?:\s*[,;]\s*\d+)*)\]")
MINUS = chr(0x2212)  # the typographic minus that papers use
NUMBER = re.compile(rf"(?<![\w.])([-{MINUS}+]?)(\d[\d,]*(?:\.\d+)?(?:[eE][-+{MINUS}]?\d+)?)")
SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\[(\"'])|\n+")
WORD = re.compile(rf"[A-Za-z0-9{chr(0xC0)}-{chr(0x24F)}]+(?:['{chr(0x2019)}-][A-Za-z0-9]+)*")


class AnswerStatus(StrEnum):
    VERIFIED = "verified"  # every check passed on the first answer
    REPAIRED = "repaired"  # passed after a bounded correction
    PARTIAL = "partial"  # sentences that failed were removed; the rest passed
    INSUFFICIENT = "insufficient_evidence"  # nothing to answer from, or the model said so
    UNVERIFIED = "unverified"  # still failing after correction: the text is withheld


class ViolationKind(StrEnum):
    UNKNOWN_CITATION = "unknown_citation"
    UNCITED_CLAIM = "uncited_claim"
    NUMBER_NOT_IN_SOURCE = "number_not_in_source"
    NUMBER_FROM_UNVERIFIED_OCR = "number_from_unverified_ocr"
    VERBATIM_COPY = "verbatim_copy"
    UNSUPPORTED_CLAIM = "unsupported_claim"


@dataclass(frozen=True)
class Violation:
    kind: ViolationKind
    sentence_index: int
    sentence: str
    detail: str


@dataclass(frozen=True)
class EvidencePassage:
    """A passage as the model saw it: under a number."""

    number: int
    passage: Passage


@dataclass(frozen=True)
class Citation:
    number: int
    chunk_id: str
    document_id: str
    external_id: str
    title: str
    section: str
    page_start: int | None
    page_end: int | None
    numbers_unverified: bool
    quote_allowed: bool


@dataclass(frozen=True)
class Answer:
    question: str
    status: AnswerStatus
    text: str  # empty when withheld
    citations: tuple[Citation, ...]
    violations: tuple[Violation, ...] = ()  # of the final text, or of the withheld one
    attempts: int = 0
    trace_id: str = ""
    model: str = ""
    prompt: str = ""  # id@version
    retrieved: int = 0
    unverified_sources: int = 0  # shown passages whose numbers could not be verified
    seconds: dict[str, float] = field(default_factory=dict)
    note: str = ""


class SupportJudge(Protocol):
    async def unsupported(self, claims: Sequence[tuple[int, str, Sequence[EvidencePassage]]]) -> list[int]:
        """Of (sentence index, sentence, its cited passages), the indexes whose passages do not support it."""
        ...


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in SENTENCE_END.split(text.strip()) if s.strip()]


def citations_in(sentence: str) -> list[int]:
    found: list[int] = []
    for match in CITATION.finditer(sentence):
        found.extend(int(n) for n in re.split(r"[,;]", match.group(1)))
    return found


def strip_citations(sentence: str) -> str:
    return CITATION.sub("", sentence)


def numbers_in(text: str) -> list[tuple[str, bool]]:
    """(magnitude, negative) for each number: thousands separators and a trailing sentence dot removed."""
    found: list[tuple[str, bool]] = []
    for match in NUMBER.finditer(text):
        magnitude = match.group(2).replace(",", "").rstrip(".")
        found.append((magnitude, match.group(1) in {"-", MINUS}))
    return found


def _source_numbers(passage: Passage) -> tuple[set[str], set[str]]:
    """(all magnitudes, magnitudes that follow a minus sign) in a passage."""
    everything, negative = set(), set()
    for magnitude, minus in numbers_in(passage.text):
        everything.add(magnitude)
        if minus:
            negative.add(magnitude)
    return everything, negative


def _longest_shared_run(sentence: str, source: str) -> int:
    a = [w.lower() for w in WORD.findall(strip_citations(sentence))]
    b = [w.lower() for w in WORD.findall(source)]
    if not a or not b:
        return 0
    index: dict[str, list[int]] = {}
    for position, word in enumerate(b):
        index.setdefault(word, []).append(position)
    best = 0
    for i, word in enumerate(a):
        for j in index.get(word, ()):
            length = 0
            while i + length < len(a) and j + length < len(b) and a[i + length] == b[j + length]:
                length += 1
            best = max(best, length)
    return best


def verify(text: str, evidence: Sequence[EvidencePassage]) -> list[Violation]:
    """Every rule, on every sentence. An empty list means the answer passed."""
    by_number = {e.number: e.passage for e in evidence}
    violations: list[Violation] = []
    for index, sentence in enumerate(split_sentences(text)):
        if sentence.strip() == REFUSAL:
            continue  # saying there is not enough evidence needs no evidence
        cited = citations_in(sentence)
        unknown = sorted({n for n in cited if n not in by_number})
        if unknown:
            violations.append(
                Violation(
                    ViolationKind.UNKNOWN_CITATION,
                    index,
                    sentence,
                    f"cites {unknown}, which were not provided",
                )
            )
        known = [by_number[n] for n in dict.fromkeys(cited) if n in by_number]
        bare = strip_citations(sentence)
        if not known:
            if len(WORD.findall(bare)) >= 4 and not unknown:
                violations.append(
                    Violation(ViolationKind.UNCITED_CLAIM, index, sentence, "the sentence has no citation")
                )
            continue
        claimed = numbers_in(bare)
        for magnitude, negative in claimed:
            holders = [p for p in known if magnitude in _source_numbers(p)[0]]
            if negative:
                holders = [p for p in holders if magnitude in _source_numbers(p)[1]]
            if not holders:
                violations.append(
                    Violation(
                        ViolationKind.NUMBER_NOT_IN_SOURCE,
                        index,
                        sentence,
                        f"{'-' if negative else ''}{magnitude} is not in the passages cited",
                    )
                )
            elif all(p.numbers_unverified for p in holders):
                violations.append(
                    Violation(
                        ViolationKind.NUMBER_FROM_UNVERIFIED_OCR,
                        index,
                        sentence,
                        f"{magnitude} comes only from a passage whose numbers were read by OCR "
                        "and could not be verified",
                    )
                )
        for passage in known:
            if (
                not passage.quote_allowed
                and _longest_shared_run(sentence, passage.text) >= VERBATIM_RUN_WORDS
            ):
                violations.append(
                    Violation(
                        ViolationKind.VERBATIM_COPY,
                        index,
                        sentence,
                        f"copies {VERBATIM_RUN_WORDS}+ words from a passage that may not be quoted",
                    )
                )
    return violations


def without_violations(text: str, violations: Sequence[Violation]) -> str:
    bad = {v.sentence_index for v in violations}
    return " ".join(s for i, s in enumerate(split_sentences(text)) if i not in bad)


def cited_numbers(text: str) -> list[int]:
    return sorted(set(citations_in(text)))
