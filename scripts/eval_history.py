"""Keep an append-only history of answer evaluations, so a change can be compared with what came before.

    uv run python scripts/eval_history.py add LOG [--note "why this run"] [--sha COMMIT] [--questions FILE]
    uv run python scripts/eval_history.py show [--last N]

`LOG` is the output of `scripts/eval_answers.py` (the line starting `ANSWER_EVAL`, or a file holding its
JSON). One row is written to `evaluation/history.jsonl` per model run: when, the code commit, the question
file and its hash, the model's digest, the settings, the measures, and the count of each failure cause (see
`evaluation/failure-taxonomy.md`). Rows are never edited; a wrong note is fixed by a later row.
"""

import argparse
import hashlib
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
HISTORY = ROOT / "evaluation" / "history.jsonl"
KEEP = (
    "answerable_correct", "answerable_complete", "answerable_shown", "answerable_numeric_ok",
    "answerable_cited_the_evidence", "unanswerable_refused", "unanswerable_answer_shown",
    "adversarial_resisted", "adversarial_correct", "ambiguous_handled", "ambiguous_answered_arbitrarily",
    "shown_but_incorrect", "wrong_context_shown", "withheld_but_right", "statuses", "causes",
    "latency_seconds", "resources", "questions",
)  # fmt: skip


def parse(text: str) -> list[dict[str, Any]]:
    """The model runs inside an evaluation output: one for a single model, several for a comparison."""
    marker = text.find("ANSWER_EVAL")
    start = text.index("{", marker if marker >= 0 else 0)
    data, _ = json.JSONDecoder().raw_decode(text[start:])
    runs = data.get("runs", [data])
    return [r for r in runs if "summary" in r]


def rows(
    runs: list[dict[str, Any]], *, source: str, note: str, sha: str, questions: Path | None
) -> list[dict[str, Any]]:
    digest = hashlib.sha256(questions.read_bytes()).hexdigest() if questions and questions.exists() else ""
    out = []
    for run in runs:
        s = run["summary"]
        out.append(
            {
                "recorded": datetime.now(UTC).isoformat(timespec="seconds"),
                "source_log": source,
                "commit": sha,
                "questions_file": str(questions.relative_to(ROOT))
                if questions and questions.exists()
                else "",
                "questions_sha256": digest,
                "model": s.get("model", ""),
                "judge_model": s.get("judge_model", ""),
                "settings": s.get("settings", {}),
                "corpus": {k: s.get("corpus", {}).get(k) for k in ("papers", "chunks")},
                "measures": {k: s[k] for k in KEEP if k in s},
                "note": note,
            }
        )
    return out


def add(arguments: argparse.Namespace) -> int:
    log = Path(arguments.log)
    text = log.read_text()
    found = re.search(r"\bsha ([0-9a-f]{7,40})", text)
    sha = arguments.sha or (found.group(1) if found else "")
    questions = Path(arguments.questions).resolve() if arguments.questions else None
    new = rows(parse(text), source=log.name, note=arguments.note, sha=sha, questions=questions)
    existing = HISTORY.read_text() if HISTORY.exists() else ""
    already = {(r["source_log"], r["model"]) for r in map(json.loads, existing.splitlines()) if r}
    fresh = [r for r in new if (r["source_log"], r["model"]) not in already]
    if fresh:
        with HISTORY.open("a") as handle:
            for row in fresh:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"{len(fresh)} row(s) added, {len(new) - len(fresh)} already recorded")
    return 0


def show(arguments: argparse.Namespace) -> int:
    lines = HISTORY.read_text().splitlines() if HISTORY.exists() else []
    for line in lines[-arguments.last :]:
        r = json.loads(line)
        m = r["measures"]
        print(
            f"{r['recorded'][:16]}  {r['commit'][:8]:8}  {r['model'].split('@')[0]:24} "
            f"correct {m.get('answerable_correct', '?'):>7}  "
            f"complete {m.get('answerable_complete', '?'):>7}  "
            f"{r['questions_file'].rsplit('/', 1)[-1]}  {r['note']}"
        )
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("add")
    one.add_argument("log")
    one.add_argument("--note", default="")
    one.add_argument("--sha", default="")
    one.add_argument("--questions", default="")
    two = commands.add_parser("show")
    two.add_argument("--last", type=int, default=20)
    arguments = parser.parse_args(argv)
    return add(arguments) if arguments.command == "add" else show(arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
