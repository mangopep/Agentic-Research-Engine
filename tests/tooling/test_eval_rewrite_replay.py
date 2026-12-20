"""Two models compared in one run must search with the same words: the second gets the first's rewrites."""

import asyncio
from typing import Any

from eval_answers import ROOT, Tracing
from rag_engine.engine.core.chat import ChatMessage, Completion


class Inner:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def identity(self, model: str) -> str:
        return f"{model}@sha256:x"

    async def complete(self, model: str, messages: Any, **options: Any) -> Completion:
        self.asked.append(f"{model}:{messages[1].content[:20]}")
        return Completion(f"{model} wrote this", f"{model}@sha256:x", 10, 5, 0.1, "stop")


def rewrite_messages(question: str) -> list[ChatMessage]:
    import tomllib

    system = tomllib.loads((ROOT / "prompts" / "rewrite-1.toml").read_text())["system"]
    return [ChatMessage("system", system), ChatMessage("user", f"Question: {question}")]


def test_the_second_model_gets_the_first_models_rewrite_and_answers_are_never_replayed() -> None:
    inner = Inner()
    shared: dict[str, str] = {}
    first, second = Tracing(inner, shared), Tracing(inner, shared)  # type: ignore[arg-type]
    answer = [ChatMessage("system", "You answer questions."), ChatMessage("user", "Passages ... Question: q")]

    async def scenario() -> tuple[str, str, str, str]:
        a = await first.complete("small", rewrite_messages("q"))
        b = await second.complete("large", rewrite_messages("q"))  # the same question's rewrite
        c = await second.complete("large", rewrite_messages("another"))  # a different question: made for real
        d = await second.complete("large", answer)  # an answer is the model's own work
        return a.text, b.text, c.text, d.text

    a, b, c, d = asyncio.run(scenario())
    assert (a, b) == ("small wrote this", "small wrote this")
    assert (c, d) == ("large wrote this", "large wrote this")
    assert [x.split(":")[0] for x in inner.asked] == ["small", "large", "large"]
    assert second.replayed == 1
    assert len(shared) == 2  # one rewrite kept for each question the first model was asked
