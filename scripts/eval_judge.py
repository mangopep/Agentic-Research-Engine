"""Score the entailment judge on evaluation/entailment-v1.json against a real local model.

    uv run python scripts/eval_judge.py [--model qwen2.5:7b-instruct] [--limit N]

Prints, for a range of thresholds, how many altered or unrelated claims the judge refuses (what it is for)
and how many unchanged claims it wrongly refuses (what it costs), per kind of change. The threshold that
ships is chosen from this table on the development papers only.
"""

import argparse
import asyncio
import json
import time
from collections import defaultdict
from pathlib import Path

from rag_engine.adapters.ollama.chat import OllamaChat
from rag_engine.adapters.ollama.support import OllamaSupportJudge

OLLAMA = "http://127.0.0.1:11434"
THRESHOLDS = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)


async def run(model: str, limit: int) -> dict[str, object]:
    items = json.loads(await asyncio.to_thread(Path("evaluation/entailment-v1.json").read_text))
    if limit:
        items = items[:limit]
    chat = OllamaChat(OLLAMA, read_timeout=300)
    judge = OllamaSupportJudge(chat, model)
    started = time.monotonic()
    try:
        scores = [await judge.probability(i["claim"], [i["passage"]]) for i in items]
    finally:
        await chat.aclose()
    table = {}
    for t in THRESHOLDS:
        by_kind: dict[str, list[bool]] = defaultdict(list)
        for item, score in zip(items, scores, strict=True):
            refused = score < t
            by_kind[item["kind"]].append(refused)
        altered = [r for k, v in by_kind.items() if k != "unchanged" for r in v]
        table[t] = {
            "altered_or_unrelated_refused": round(sum(altered) / len(altered), 3),
            "unchanged_wrongly_refused": round(sum(by_kind["unchanged"]) / len(by_kind["unchanged"]), 3),
            **{
                f"{k}_refused": round(sum(v) / len(v), 3)
                for k, v in sorted(by_kind.items())
                if k != "unchanged"
            },
        }
    return {
        "model": await _identity(model),
        "claims": len(items),
        "seconds_per_claim": round((time.monotonic() - started) / len(items), 2),
        "thresholds": table,
        "scores": [round(s, 4) for s in scores],
    }


async def _identity(model: str) -> str:
    chat = OllamaChat(OLLAMA)
    try:
        return await chat.identity(model)
    finally:
        await chat.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="qwen2.5:7b-instruct")
    parser.add_argument("--limit", type=int, default=0)
    a = parser.parse_args()
    print("JUDGE_EVAL", json.dumps(asyncio.run(run(a.model, a.limit)), indent=1))
