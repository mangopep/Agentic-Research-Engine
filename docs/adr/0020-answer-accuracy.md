# 0020. How answer accuracy is measured and what the numbers are

**Status:** Proposed

**Implementation:** The measurement is built (`scripts/eval_answers.py`, `scripts/eval_judge.py`, the sets in `evaluation/`). Results are being added as each run completes; until then this page records the method only.

## Context

Citations that exist and numbers that appear in a cited passage do not make an answer correct. The first real evaluation showed this: an answer was marked verified with rounded figures taken from a coarser passage while the exact values sat in a passage that had been dropped before the prompt was built.

## Method

See [evaluation/README.md](https://github.com/mangopep/Agentic-Research-Engine/blob/main/evaluation/README.md): three kinds of set, one run per frozen configuration, thresholds never moved after a result, every benchmark answer also read by a person.
