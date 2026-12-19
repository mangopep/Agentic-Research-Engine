"""Question in, checked answer out: retrieve, number the evidence, generate, verify, correct (bounded).

The order of the safeguards matters:

1. nothing retrieved means no model call, and the answer says there is not enough evidence;
2. the evidence is numbered, de-duplicated, capped per paper and cut to a size budget first;
3. what the model writes is checked by `verify` (plain rules, see `engine/core/answering.py`);
4. a failing answer is corrected at most `max_repairs` times, and each correction is checked again;
5. if it still fails, the failed sentences are removed when what is left passes and is cited (`PARTIAL`),
   and otherwise the text is withheld (`UNVERIFIED`). A wrong number is never shown to be helpful.

Every model call is recorded (model digest, prompt id, version and hash, tokens, timing), without its text.
"""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from rag_engine.engine.core.answering import (
    REFUSAL,
    Answer,
    AnswerStatus,
    Citation,
    EvidencePassage,
    SupportJudge,
    Violation,
    ViolationKind,
    citations_in,
    has_content,
    is_refusal,
    split_sentences,
    verify,
    without_violations,
)
from rag_engine.engine.core.chat import ChatMessage, ChatModel
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError, InvalidInputError
from rag_engine.engine.core.indexing import AccessScope
from rag_engine.engine.core.llm_calls import LlmCall, LlmCallLog
from rag_engine.engine.core.observe import NullObserver, Observer, SafeObserver
from rag_engine.engine.core.prompts import PromptRegistry, Rendered
from rag_engine.engine.core.retrieval import Retrieved, SearchMode
from rag_engine.engine.services.retrieval import Retriever

log = logging.getLogger("rag_engine.answering")

Progress = Callable[[str], Awaitable[None]]  # told the stage the answer is in: retrieving, generating, ...

WORDS = re.compile(r"\w+")
DUPLICATE_OVERLAP = 0.85  # two passages sharing this much of their words are one passage


@dataclass(frozen=True)
class AnswerSettings:
    model: str
    top_k: int = 6
    per_document: int = 3
    context_chars: int = 12000
    max_repairs: int = 1
    mode: SearchMode = SearchMode.HYBRID
    rerank: bool | str = False  # False, "fast" or "precise" (True means precise)
    check_support: bool = False
    seed: int = 0
    retries: int = 1  # a model call that failed with a retryable error is tried again this many times
    retry_wait_seconds: float = 2.0

    def __post_init__(self) -> None:
        if not 0 <= self.max_repairs <= 3:
            raise InvalidInputError("max_repairs is between 0 and 3: correction is bounded")
        if not 0 <= self.retries <= 3:
            raise InvalidInputError("retries is between 0 and 3: the retry budget is bounded")
        if not 1 <= self.per_document <= self.top_k:
            raise InvalidInputError("per_document is between 1 and top_k")


async def _ignore(stage: str) -> None:
    return None


def build_evidence(hits: Sequence[Retrieved], per_document: int, budget_chars: int) -> list[EvidencePassage]:
    """Best first, without near-duplicates, at most `per_document` from one paper, within the size budget."""
    chosen: list[EvidencePassage] = []
    seen: list[set[str]] = []
    per_paper: dict[str, int] = {}
    used = 0
    for hit in hits:
        p = hit.passage
        words = set(WORDS.findall(p.text.lower()))
        if per_paper.get(p.external_id, 0) >= per_document:
            continue
        if any(
            len(words & other) / max(1, min(len(words), len(other))) >= DUPLICATE_OVERLAP for other in seen
        ):
            continue
        if used + len(p.text) > budget_chars and chosen:
            continue
        chosen.append(EvidencePassage(len(chosen) + 1, p))
        seen.append(words)
        per_paper[p.external_id] = per_paper.get(p.external_id, 0) + 1
        used += len(p.text)
    return chosen


def render_evidence(evidence: Sequence[EvidencePassage]) -> str:
    lines = []
    for e in evidence:
        p = e.passage
        where = " > ".join(p.section_path) or "no section"
        page = f", p. {p.page_start}" if p.page_start else ""
        warning = " [numbers unverified]" if p.numbers_unverified else ""
        label = p.title or p.external_id
        lines.append(f"[{e.number}]{warning} ({label}; {where}{page})\n{p.text}")
    return "\n\n".join(lines)


def citations_for(text: str, evidence: Sequence[EvidencePassage]) -> tuple[Citation, ...]:
    by_number = {e.number: e.passage for e in evidence}
    out = []
    for number in dict.fromkeys(n for s in split_sentences(text) for n in citations_in(s)):
        p = by_number.get(number)
        if p is None:
            continue
        out.append(
            Citation(
                number,
                p.chunk_id,
                str(p.document_id),
                p.external_id,
                p.title,
                " > ".join(p.section_path),
                p.page_start,
                p.page_end,
                p.numbers_unverified,
                p.quote_allowed,
            )
        )
    return tuple(out)


class AnswerService:
    def __init__(
        self,
        retriever: Retriever,
        chat: ChatModel,
        prompts: PromptRegistry,
        settings: AnswerSettings,
        *,
        calls: LlmCallLog | None = None,
        judge: SupportJudge | None = None,
        observer: Observer | None = None,
    ) -> None:
        self._observer: Observer = SafeObserver(observer or NullObserver())
        self._retriever, self._chat, self._prompts = retriever, chat, prompts
        self._settings, self._calls, self._judge = settings, calls, judge

    async def answer(
        self,
        scope: AccessScope,
        question: str,
        *,
        trace_id: str | None = None,
        progress: Progress | None = None,
        rerank: bool | str | None = None,  # this request's choice; None keeps the service's setting
    ) -> Answer:
        return await self._observed("answer", self._answer, scope, question, trace_id, progress, rerank)

    async def _answer(
        self,
        scope: AccessScope,
        question: str,
        *,
        trace_id: str | None = None,
        progress: Progress | None = None,
        rerank: bool | str | None = None,  # this request's choice; None keeps the service's setting
    ) -> Answer:
        trace = trace_id or str(uuid4())
        tell = progress or _ignore
        await tell("retrieving")
        seconds: dict[str, float] = {}
        started = time.monotonic()
        s = self._settings
        quality = s.rerank if rerank is None else rerank
        result = await self._retriever.retrieve(scope, question, top_k=s.top_k, mode=s.mode, rerank=quality)
        seconds["retrieve"] = round(time.monotonic() - started, 3)
        evidence = build_evidence(result.hits, s.per_document, s.context_chars)
        if not evidence:
            return Answer(
                question,
                AnswerStatus.INSUFFICIENT,
                REFUSAL,
                (),
                trace_id=trace,
                retrieved=len(result.hits),
                seconds=seconds,
                note="nothing was retrieved, so the model was not called",
                degraded=result.degraded,
            )

        answer = await self._respond(
            question, evidence, len(result.hits), trace, tell, seconds, started, "answer"
        )
        return replace(answer, degraded=result.degraded)

    async def compare(
        self,
        scope: AccessScope,
        question: str,
        *,
        trace_id: str | None = None,
        progress: Progress | None = None,
        rerank: bool | str | None = None,  # this request's choice; None keeps the service's setting
    ) -> Answer:
        return await self._observed("compare", self._compare, scope, question, trace_id, progress, rerank)

    async def _compare(
        self,
        scope: AccessScope,
        question: str,
        *,
        trace_id: str | None = None,
        progress: Progress | None = None,
        rerank: bool | str | None = None,  # this request's choice; None keeps the service's setting
    ) -> Answer:
        """What several chosen papers say about the question, side by side. Each paper is searched on its own,
        so a paper that says a lot cannot crowd out one that says little; a paper with nothing relevant is
        reported as such. The same checks apply as for any answer."""
        if len(scope.document_ids) < 2:
            raise InvalidInputError("a comparison needs at least two documents")
        trace = trace_id or str(uuid4())
        tell = progress or _ignore
        await tell("retrieving")
        seconds: dict[str, float] = {}
        started = time.monotonic()
        s = self._settings
        quality = s.rerank if rerank is None else rerank
        hits: list[Retrieved] = []
        degraded = ""
        for document in sorted(scope.document_ids, key=str):
            one = AccessScope(scope.collection_ids, frozenset({document}))
            result = await self._retriever.retrieve(
                one,
                question,
                top_k=s.per_document,
                mode=s.mode,
                rerank=quality,
            )
            hits.extend(result.hits)
            degraded = degraded or result.degraded
        seconds["retrieve"] = round(time.monotonic() - started, 3)
        evidence = build_evidence(hits, s.per_document, s.context_chars * 2)
        if not evidence:
            return Answer(
                question,
                AnswerStatus.INSUFFICIENT,
                REFUSAL,
                (),
                trace_id=trace,
                retrieved=0,
                seconds=seconds,
                note="nothing was retrieved from the chosen documents, so the model was not called",
                degraded=degraded,
            )
        answer = await self._respond(question, evidence, len(hits), trace, tell, seconds, started, "compare")
        return replace(answer, degraded=degraded)

    async def _respond(
        self,
        question: str,
        evidence: list[EvidencePassage],
        retrieved: int,
        trace: str,
        tell: Progress,
        seconds: dict[str, float],
        started: float,
        prompt_id: str,
    ) -> Answer:
        s = self._settings
        unverified = sum(1 for e in evidence if e.passage.numbers_unverified)
        await tell("generating")
        template = self._prompts.get(prompt_id)
        passages = render_evidence(evidence)
        rendered = template.render({"passages": passages, "question": question})
        text, model = await self._generate(
            rendered, template.temperature, template.max_tokens, trace, prompt_id, evidence
        )
        attempts = 1
        await tell("verifying")
        violations = await self._check(text, evidence)
        status = AnswerStatus.VERIFIED
        while violations and attempts <= s.max_repairs and not is_refusal(text):
            await tell("correcting")
            repair = self._prompts.get("answer-repair")
            problems = "\n".join(f"- {v.sentence}: {v.detail}" for v in violations)[
                : repair.variables[3].max_chars
            ]
            rendered = repair.render(
                {"passages": passages, "question": question, "answer": text[:6000], "problems": problems}
            )
            text, model = await self._generate(
                rendered, repair.temperature, repair.max_tokens, trace, "repair", evidence
            )
            attempts += 1
            await tell("verifying")
            violations = await self._check(text, evidence)
            status = AnswerStatus.REPAIRED
        seconds["total"] = round(time.monotonic() - started, 3)
        prompt_ref = f"{template.ref}"

        def build(
            final_status: AnswerStatus, final_text: str, left: Sequence[Violation], note: str = ""
        ) -> Answer:
            return Answer(
                question,
                final_status,
                final_text,
                citations_for(final_text, evidence),
                tuple(left),
                attempts,
                trace,
                model,
                prompt_ref,
                retrieved,
                unverified,
                seconds,
                note,
            )

        if is_refusal(text):
            return build(AnswerStatus.INSUFFICIENT, REFUSAL, (), "the model found no answer in the passages")
        if not violations:
            return build(status, text, ())
        kept = without_violations(text, violations)
        if (
            kept
            and has_content(kept)
            and not await self._check(kept, evidence)
            and any(citations_in(x) for x in split_sentences(kept))
        ):
            return build(
                AnswerStatus.PARTIAL, kept, violations, "sentences that failed the checks were removed"
            )
        return Answer(
            question,
            AnswerStatus.UNVERIFIED,
            "",
            (),
            tuple(violations),
            attempts,
            trace,
            model,
            prompt_ref,
            retrieved,
            unverified,
            seconds,
            "the answer failed the checks and is withheld",
        )

    async def _check(self, text: str, evidence: Sequence[EvidencePassage]) -> list[Violation]:
        found = await self._check_rules(text, evidence)
        if found:
            self._observer.rules_failed([v.kind.value for v in found])
        return found

    async def _check_rules(self, text: str, evidence: Sequence[EvidencePassage]) -> list[Violation]:
        violations = verify(text, evidence)
        if self._settings.check_support and self._judge is not None and not violations:
            by_number = {e.number: e for e in evidence}
            claims = []
            for index, sentence in enumerate(split_sentences(text)):
                cited = [by_number[n] for n in dict.fromkeys(citations_in(sentence)) if n in by_number]
                if cited:
                    claims.append((index, sentence, cited))
            sentences = split_sentences(text)
            violations = [
                Violation(
                    ViolationKind.UNSUPPORTED_CLAIM,
                    i,
                    sentences[i],
                    "the cited passages do not support the sentence",
                )
                for i in await self._judge.unsupported(claims)
            ]
        return violations

    async def _observed(
        self,
        kind: str,
        run: Any,
        scope: AccessScope,
        question: str,
        trace_id: str | None,
        progress: Any,
        rerank: Any,
    ) -> Answer:
        """One span and one measurement around a whole answer, whatever way it ends."""
        trace = trace_id or str(uuid4())
        started = time.monotonic()
        try:
            with self._observer.span(f"rag.{kind}", kind=kind, answer_trace=trace):
                result: Answer = await run(scope, question, trace_id=trace, progress=progress, rerank=rerank)
        except asyncio.CancelledError:
            self._observer.answered(kind, "cancelled", 0, time.monotonic() - started, ())
            raise
        except Exception:
            self._observer.answered(kind, "error", 0, time.monotonic() - started, ())
            raise
        self._observer.answered(
            kind,
            result.status.value,
            result.attempts,
            time.monotonic() - started,
            [v.kind.value for v in result.violations],
        )
        return result

    async def _generate(
        self,
        rendered: Rendered,
        temperature: float,
        max_tokens: int,
        trace: str,
        purpose: str,
        evidence: Sequence[EvidencePassage],
    ) -> tuple[str, str]:
        details = {
            "passages": len(evidence),
            "numbers_unverified_passages": sum(1 for e in evidence if e.passage.numbers_unverified),
            "chunk_ids": [e.passage.chunk_id for e in evidence],
        }
        done = None
        for attempt in range(self._settings.retries + 1):
            started_at = datetime.now(UTC)
            begun = time.monotonic()
            try:
                done = await self._chat.complete(
                    self._settings.model,
                    [ChatMessage("system", rendered.system), ChatMessage("user", rendered.user)],
                    temperature=temperature,
                    max_tokens=max_tokens,
                    seed=self._settings.seed,
                )
                break
            except (DependencyUnavailableError, DependencyFailedError) as error:
                await self._record(
                    LlmCall(
                        uuid4(),
                        trace,
                        purpose,
                        self._settings.model,
                        rendered.prompt_id,
                        rendered.version,
                        rendered.sha256,
                        started_at,
                        round(time.monotonic() - begun, 3),
                        status="error",
                        error=error.detail[:500],
                        details={**details, "attempt": attempt + 1},
                    )
                )
                # Only "try again later" failures are tried again, and only as many times as the budget says.
                if not isinstance(error, DependencyUnavailableError) or attempt >= self._settings.retries:
                    raise
                await asyncio.sleep(self._settings.retry_wait_seconds * (attempt + 1))
        if done is None:  # unreachable: the loop returns a completion or raises
            raise DependencyUnavailableError("the model did not answer")
        await self._record(
            LlmCall(
                uuid4(),
                trace,
                purpose,
                done.model,
                rendered.prompt_id,
                rendered.version,
                rendered.sha256,
                started_at,
                round(time.monotonic() - begun, 3),
                done.prompt_tokens,
                done.completion_tokens,
                done.finish_reason,
                details=details,
            )
        )
        if done.finish_reason == "length":
            log.warning("the model's answer was cut by the token limit", extra={"trace_id": trace})
        return done.text.strip(), done.model

    async def _record(self, call: LlmCall) -> None:
        self._observer.model_call(
            call.purpose, call.model, call.status, call.seconds, call.prompt_tokens, call.completion_tokens
        )
        if self._calls is None:
            return
        try:
            await self._calls.record(call)
        except (DependencyUnavailableError, DependencyFailedError, OSError) as error:
            log.warning("a model call could not be recorded", extra={"reason": str(error)[:200]})
