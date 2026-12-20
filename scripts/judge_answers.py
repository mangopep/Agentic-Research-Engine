# ruff: noqa: E501, ASYNC240
"""Judge the meaning of stored answers: does each sentence follow from the passages it cites?

    uv run python scripts/judge_answers.py RESULT_LOG --judge-model qwen2.5:14b-instruct [--out judged.json]

RESULT_LOG is the output of `scripts/eval_answers.py` (rows need `cited_by_number`). It runs after the answering
models are done and unloaded, because 16 GB cannot hold an answering model and a judge at once. The judge is a
different run from the answerer, so no model only approves its own work unless you choose the same model.

For every shown answer it scores each cited sentence (a probability that the cited passages support it) and
keeps the raw scores. The report is a table over thresholds:

* caught: of the shown answers the grader marks incorrect, how many have a sentence below the threshold;
* false alarm: of the shown answers the grader marks correct, how many do;
* and the share of cited sentences scoring at or above the threshold (semantic claim support).

A threshold is chosen on development questions and written down before the sealed set is judged.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from eval_history import parse
from rag_engine.adapters.ollama.chat import OllamaChat
from rag_engine.adapters.ollama.support import OllamaSupportJudge
from rag_engine.engine.core.answering import citations_in, split_sentences, strip_citations

OLLAMA = "http://127.0.0.1:11434"
THRESHOLDS = (0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)


async def judge_run(run: dict[str, Any], judge: OllamaSupportJudge) -> None:
    for row in run["answers"]:
        scores: list[dict[str, Any]] = []
        if row.get("shown") and row.get("cited_by_number"):
            for sentence in split_sentences(row["answer"]):
                numbers = [n for n in citations_in(sentence) if row["cited_by_number"].get(str(n))]
                if not numbers:
                    continue
                texts = [row["cited_by_number"][str(n)] for n in dict.fromkeys(numbers)]
                score = await judge.probability(strip_citations(sentence), texts)
                scores.append({"sentence": sentence, "score": round(float(score), 4)})
        row["judge_scores"] = scores


def table(run: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [
        r for r in run["answers"] if r.get("shown") and r.get("judge_scores") and r["kind"] == "answerable"
    ]
    wrong = [r for r in rows if not r["correct"]]
    right = [r for r in rows if r["correct"]]
    every = [s["score"] for r in rows for s in r["judge_scores"]]
    out = []
    for t in THRESHOLDS:

        def flagged(r: dict[str, Any], t: float = t) -> bool:
            return any(s["score"] < t for s in r["judge_scores"])

        out.append(
            {
                "threshold": t,
                "caught_of_shown_incorrect": f"{sum(map(flagged, wrong))}/{len(wrong)}",
                "false_alarm_of_shown_correct": f"{sum(map(flagged, right))}/{len(right)}",
                "claim_support": round(sum(s >= t for s in every) / max(1, len(every)), 3),
            }
        )
    return out


async def main(arguments: argparse.Namespace) -> int:
    runs = parse(Path(arguments.log).read_text())
    chat = OllamaChat(OLLAMA, read_timeout=600)
    judge = OllamaSupportJudge(chat, arguments.judge_model)
    try:
        for run in runs:
            await judge_run(run, judge)
            print(f"\n{run['summary']['model'].split('@')[0]} judged by {arguments.judge_model}")
            for line in table(run):
                print("  ", line)
    finally:
        await chat.aclose()
    if arguments.out:
        Path(arguments.out).write_text(json.dumps({"judge": arguments.judge_model, "runs": runs}, indent=1))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("log")
    parser.add_argument("--judge-model", default="qwen2.5:14b-instruct")
    parser.add_argument("--out", default="")
    sys.exit(asyncio.run(main(parser.parse_args())))
