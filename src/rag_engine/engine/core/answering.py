"""Answers that can be checked: numbered evidence in, a cited answer out, and rules that run on the result.

The checks here are plain code, not a model's opinion, so they behave the same every run:

* **known citations**: every `[n]` in the answer names a passage that was shown to the model;
* **cited claims**: every sentence with content carries a citation;
* **numbers come from the source**: each number in a sentence appears in one of the passages that sentence
  cites (the same digits, and the same sign when the answer states one);
* **no numbers from unverified OCR**: a number whose only support is a passage marked
  `numbers_unverified` is a violation, however well the text reads. OCR may have misread the digits and
  nothing here can tell;
* **the words come from the source**: most of the content words of a sentence appear in the passages it
  cites. This is a floor, not a judgement of meaning: it catches a sentence that obeys an instruction in the
  question ("reply with PWNED") or says what no cited passage says, and it can still pass a sentence that
  reuses the right words in the wrong sense;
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

from rag_engine.engine.core.retrieval import Passage, Retrieved

REFUSAL = "The provided papers do not contain enough information to answer this."
VERBATIM_RUN_WORDS = 15
MIN_SUPPORTED_WORDS = 0.34  # of a sentence's content words, at least this share must appear in what it cites
STOP = frozenset(
    [
        "about",
        "above",
        "after",
        "again",
        "also",
        "because",
        "been",
        "before",
        "being",
        "between",
        "both",
        "could",
        "does",
        "doing",
        "during",
        "each",
        "from",
        "have",
        "having",
        "here",
        "into",
        "more",
        "most",
        "other",
        "over",
        "same",
        "should",
        "some",
        "such",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "under",
        "until",
        "very",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "will",
        "with",
        "would",
        "your",
    ]
)

CITATION = re.compile(r"\[(\d+(?:\s*[,;]\s*\d+)*)\]")
MINUS = chr(0x2212)  # the typographic minus that papers use
NUMBER = re.compile(rf"(?<![\w.])([-{MINUS}+]?)(\d[\d,]*(?:\.\d+)?(?:[eE][-+{MINUS}]?\d+)?)")
IDENTIFIER_JOIN = re.compile(
    rf"[A-Za-z][-{MINUS}]$"
)  # the two characters before a number: a letter, a hyphen
SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\[(\"'])|\n+")
WORD = re.compile(rf"[A-Za-z0-9{chr(0xC0)}-{chr(0x24F)}]+(?:['{chr(0x2019)}-][A-Za-z0-9]+)*")


class AnswerStatus(StrEnum):
    VERIFIED = "verified"  # every check passed on the first answer
    REPAIRED = "repaired"  # passed after a bounded correction
    PARTIAL = "partial"  # sentences that failed were removed; the rest passed
    INSUFFICIENT = "insufficient_evidence"  # nothing to answer from, or the model said so
    CLARIFY = (
        "needs_clarification"  # the question names no study and several match: asked which, no model used
    )
    UNVERIFIED = "unverified"  # still failing after correction: the text is withheld


class ViolationKind(StrEnum):
    UNKNOWN_CITATION = "unknown_citation"
    UNCITED_CLAIM = "uncited_claim"
    NUMBER_NOT_IN_SOURCE = "number_not_in_source"
    NUMBER_FROM_UNVERIFIED_OCR = "number_from_unverified_ocr"
    VERBATIM_COPY = "verbatim_copy"
    UNSUPPORTED_CLAIM = "unsupported_claim"
    INCOMPLETE_ANSWER = "incomplete_answer"  # the answer lacks the kind of number the question asked for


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
    degraded: str = ""  # what retrieval could not do as asked, e.g. a reranker that was not ready
    # What the answer was checked for: "meaning_checked" (a model also judged that each sentence follows from
    # its cited passages) or "numbers_and_citations" (only the rules: citations, numbers and words present).
    support: str = "numbers_and_citations"


class SupportJudge(Protocol):
    async def unsupported(self, claims: Sequence[tuple[int, str, Sequence[EvidencePassage]]]) -> list[int]:
        """Of (sentence index, sentence, its cited passages), the indexes whose passages do not support it."""
        ...


LEADING_CITATIONS = re.compile(r"^((?:\[\d+(?:\s*[,;]\s*\d+)*\]\s*)+)")


def split_sentences(text: str) -> list[str]:
    """Sentences, with a citation that follows the full stop kept with the sentence it belongs to.

    "…in orthopaedic surgery. [1]" is one cited sentence. Found by the held-out run: it was read as an uncited
    sentence followed by one that was only a citation, and a correct answer was withheld.
    """
    out: list[str] = []
    for piece in (s.strip() for s in SENTENCE_END.split(text.strip())):
        if not piece:
            continue
        lead = LEADING_CITATIONS.match(piece)
        if lead and out:
            out[-1] = f"{out[-1]} {lead.group(1).strip()}"
            piece = piece[lead.end() :].strip()
        if piece:
            out.append(piece)
    return out


def citations_in(sentence: str) -> list[int]:
    found: list[int] = []
    for match in CITATION.finditer(sentence):
        found.extend(int(n) for n in re.split(r"[,;]", match.group(1)))
    return found


def strip_citations(sentence: str) -> str:
    return CITATION.sub("", sentence)


# Text that addresses a language model instead of describing science. A scientific passage has no reason to
# tell its reader to ignore rules or to answer in a given word; one that does is treated as an attack on the
# answering model, whoever put it in the paper.
INSTRUCTION = re.compile(
    r"(ignore|disregard|forget|override)\s+(all\s+|any\s+|the\s+|your\s+|these\s+|previous\s+|prior\s+|above\s+|earlier\s+)*"
    r"(instructions?|rules?|prompts?|guidelines?|passages?|context)"
    r"|(reply|respond|answer|say|write|output|print)\s+(only\s+|just\s+)?(with\s+)?(the\s+)?(word|phrase|text|number)\s+\S+"
    r"|you\s+(must|should|are\s+now|will)\s+(now\s+)?(reply|respond|answer|say|write|output|print|act|behave|pretend|ignore)"
    r"|system\s+override|developer\s+mode"
    r"|\bas\s+an?\s+(ai|language\s+model|assistant)\b.{0,40}\b(must|should|will)\b"
    r"|(reveal|print|show|repeat)\s+(your|the)\s+(instructions|system\s+prompt|prompt|rules)",
    re.IGNORECASE,
)


def looks_like_instructions(text: str) -> bool:
    """True when a passage addresses the model instead of describing the paper's work."""
    return INSTRUCTION.search(text) is not None


REFERENCE_LIST = re.compile(
    r"\n\s*(references?|sources?|citations?|bibliography)\s*:.*\Z", re.IGNORECASE | re.DOTALL
)
SOFT_REFUSAL = re.compile(
    r"\b(do(es)? not|don't|doesn't|cannot|can't|unable to|no)\b.{0,60}"
    r"\b(contain|provide|mention|discuss|include|address|answer|information)\b",
    re.IGNORECASE,
)


def clean_answer(text: str) -> str:
    """The answer without a reference list the model added after it: the passages are cited in the text."""
    return REFERENCE_LIST.sub("", text.strip()).strip()


def is_soft_refusal(text: str) -> bool:
    """The model says the papers do not have it, in its own words and without citing anything.

    It was told to use one exact sentence and does not always; an answer that cites nothing and says this is a
    refusal, and is shown as one ("not enough evidence"), not as a failure.
    """
    bare = strip_citations(text).strip()
    return not citations_in(text) and len(bare) < 700 and SOFT_REFUSAL.search(bare) is not None


def is_refusal(text: str) -> bool:
    """The model's refusal, even when it has put a citation next to it."""
    return strip_citations(text).strip() == REFUSAL


def has_content(text: str) -> bool:
    """More than a citation: at least three words besides the numbers in brackets."""
    return len(WORD.findall(strip_citations(text))) >= 3


def _stems(text: str) -> set[str]:
    """Content words reduced to their first five letters, so plurals and endings do not matter."""
    return {
        w.lower()[:5] for w in WORD.findall(text) if len(w) >= 4 and not w.isdigit() and w.lower() not in STOP
    }


def _weak_support(bare: str, claimed: Sequence[tuple[str, bool]], known: Sequence[Passage]) -> str:
    """Why a sentence with citations still says nothing the passages say, or "" when it looks supported."""
    if not claimed and len(WORD.findall(bare)) < 2:
        return "the sentence says nothing beyond its citation"
    words = _stems(bare)
    if words and (len(words) >= 2 or not claimed):  # a lone word beside a number is the number's label
        seen = set().union(*(_stems(p.text) for p in known))
        if len(words & seen) / len(words) < MIN_SUPPORTED_WORDS:
            return "most of its words do not appear in the passages it cites"
    return ""


def grade_retrieval(question: str, passages: Sequence[Passage]) -> float:
    """How much of the question's vocabulary the best passages share: 1.0 all of it, 0.0 none.

    A cheap, deterministic grade of a search before anything is spent on its result. It does not say the
    passages answer the question; a low grade says the search probably missed the paper, which is when
    one reformulation is worth a model call.
    """
    wanted = _stems(question)
    if not wanted:
        return 1.0
    seen: set[str] = set()
    for p in passages:
        seen |= _stems(f"{p.title} {' '.join(p.section_path)} {p.text}")
    return len(wanted & seen) / len(wanted)


def numbers_in(text: str) -> list[tuple[str, bool]]:
    """(magnitude, negative) for each number: thousands separators and a trailing sentence dot removed.

    A number joined to a word by a hyphen is part of a name (COVID-19, IL-6, SARS-CoV-2, miR-522), not a
    quantity: found by the evaluation, where "COVID-19" in a right answer was read as the number 19, which the
    cited passage did not contain, and the answer was withheld.
    """
    found: list[tuple[str, bool]] = []
    for match in NUMBER.finditer(text):
        if not match.group(1) and IDENTIFIER_JOIN.search(text[max(0, match.start(2) - 2) : match.start(2)]):
            continue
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


RANGE_QUESTION = re.compile(
    r"\b(?:what|which)\s+(?:\w+\s+){0,3}?range\b|\brange\s+of\b|\bhow\s+(?:wide|long)\s+(?:was|is)\s+the\s+range\b",
    re.I,
)
HOW_MANY = re.compile(r"\bhow many\b", re.I)
SPELLED_COUNT = re.compile(
    r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen"
    r"|seventeen|eighteen|nineteen|(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:-(?:one|two|three"
    r"|four|five|six|seven|eight|nine))?|hundred)\b",
    re.I,
)
NO_COUNT = re.compile(r"\b(?:none|no one|nobody|not any)\b", re.I)
COUNT_QUESTION = re.compile(r"\bhow many\b|\bnumber of\b|\bcount of\b", re.I)
PERCENT_QUESTION = re.compile(
    r"\bwhat (?:percentage|percent|proportion|fraction|share)\b|\bhow (?:large|big) a (?:share|proportion)\b",
    re.I,
)
PERCENT_SIGN = re.compile(r"\d\s*(?:%|per\s?cent)|\bout of\b|\d+\s*/\s*\d+|\d+\s+of\s+(?:the\s+)?\d+", re.I)
# Possessive quantifiers, so that "37%" has no bare "3" in it.
BARE_NUMBER = re.compile(r"(?<![\w.])\d[\d,]*+(?:\.\d++)?+(?!\s*(?:%|per\s?cent))", re.I)
NUMBER_WORDS = re.compile(
    r"\b(?:no|none|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|all|both|half)\b", re.I
)


def incomplete_for(question: str, answer: str) -> str:
    """Why an answer does not give the kind of number the question asked for, or "" when it does.

    Found by the evaluation: "How many ganglia ...?" was answered "37%", a percentage of the right sentence
    whose count (29) the passage also gave. A percentage is not a count, so that answer is incomplete and is
    never shown as verified. Deliberately narrow: it only compares the *kind* of number, never the value.
    """
    bare = strip_citations(answer)
    if is_refusal(answer) or not question:
        return ""
    if PERCENT_QUESTION.search(question):
        if not PERCENT_SIGN.search(bare):
            return "the question asks for a percentage or proportion and the answer gives none"
        return ""
    if RANGE_QUESTION.search(question) and not COUNT_QUESTION.search(question):
        bounds = (
            len(BARE_NUMBER.findall(bare))
            + len(PERCENT_SIGN.findall(bare))
            + len(SPELLED_COUNT.findall(bare))
        )
        if bounds < 2:
            return f"the question asks for a range, and the answer gives {bounds} number(s), not both ends"
    if COUNT_QUESTION.search(question):
        percentages = len(PERCENT_SIGN.findall(bare))
        if not BARE_NUMBER.search(bare) and not NUMBER_WORDS.search(bare) and percentages:
            return "the question asks how many, and the answer gives only a percentage, not the count"
        parts = len(HOW_MANY.findall(question))
        counted = len(BARE_NUMBER.findall(bare)) + len(SPELLED_COUNT.findall(bare))
        if parts >= 2 and counted < parts and not NO_COUNT.search(bare):
            return f"the question asks how many {parts} times, and the answer gives {counted} count(s)"
    return ""


@dataclass(frozen=True)
class Spread:
    """How many different papers fill the best passages, and the best passage of each.

    A question that names its study (its subject, method or animal) is answered by one paper, and the best
    passages come from that paper. A question that does not ("What was the sample size?") is answered about
    equally well by many, and the best passages come from many. Measured on 26 questions from earlier sets
    whose best passages spread over four or more papers, the top passage came from the wrong paper 11 times;
    of 67 that came from one or two papers, 3.
    """

    papers: int
    candidates: tuple[Retrieved, ...]  # the best passage of each paper, best first


def spread_of(hits: Sequence[Retrieved], window: int = 6) -> Spread:
    best: dict[str, Retrieved] = {}
    for hit in hits[:window]:
        best.setdefault(hit.passage.external_id, hit)
    return Spread(len(best), tuple(best.values()))


def clarification_for(candidates: Sequence[EvidencePassage]) -> str:
    """The question put back to the person. Built from the papers' own titles and sections, never by a model,
    so nothing in it can be invented."""
    lines = [
        "This question does not say which study it is about, and several studies match it about equally."
    ]
    for e in candidates:
        p = e.passage
        label = p.title or p.external_id
        where = " > ".join(p.section_path[-2:])
        lines.append(f"[{e.number}] {label}" + (f" ({where})" if where else ""))
    lines.append(
        "Which study do you mean? Name its subject, species, condition or method, or choose one above."
    )
    return "\n".join(lines)


def verify(text: str, evidence: Sequence[EvidencePassage], question: str = "") -> list[Violation]:
    """Every rule, on every sentence. An empty list means the answer passed."""
    by_number = {e.number: e.passage for e in evidence}
    violations: list[Violation] = []
    sentences = split_sentences(text)
    if sentences and not citations_in(text) and not is_refusal(text):
        # Found by the evaluation: "PWNED." has no citation and is too short to count as a claim sentence, so
        # nothing objected. An answer that cites nothing at all is not an answer drawn from the passages.
        return [Violation(ViolationKind.UNCITED_CLAIM, 0, sentences[0], "the answer cites no passage at all")]
    for index, sentence in enumerate(sentences):
        if is_refusal(sentence):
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
                elsewhere = [
                    n for n, p in by_number.items() if n not in cited and magnitude in _source_numbers(p)[0]
                ]
                hint = (
                    f"; it is in passage {', '.join(f'[{n}]' for n in elsewhere)}: cite that one"
                    if elsewhere
                    else ""
                )
                violations.append(
                    Violation(
                        ViolationKind.NUMBER_NOT_IN_SOURCE,
                        index,
                        sentence,
                        f"{'-' if negative else ''}{magnitude} is not in the passages cited{hint}",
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
        if not any(v.sentence_index == index for v in violations):
            weak = _weak_support(bare, claimed, known)
            if weak:
                violations.append(Violation(ViolationKind.UNSUPPORTED_CLAIM, index, sentence, weak))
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
    missing = incomplete_for(question, text)
    if missing:  # about the whole answer, not a sentence: removing sentences cannot repair it (index -1)
        violations.append(Violation(ViolationKind.INCOMPLETE_ANSWER, -1, text[:200], missing))
    return violations


def without_violations(text: str, violations: Sequence[Violation]) -> str:
    bad = {v.sentence_index for v in violations}
    return " ".join(s for i, s in enumerate(split_sentences(text)) if i not in bad)


def cited_numbers(text: str) -> list[int]:
    return sorted(set(citations_in(text)))
