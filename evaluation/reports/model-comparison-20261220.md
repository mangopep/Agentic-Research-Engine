# 7B against 14B on the independent benchmark (20 December 2026)

Questions: `answer-questions-independent-v2.json` (77 items, 60 answerable of which 5 are spelling variants), asked
among 73 papers. Models: `qwen2.5:7b-instruct` (845dbda0ea48) and `qwen2.5:14b-instruct` (7cdf5a0187d5), run one
after the other in one process on one MacBook Air M4 with 16 GB. Same corpus, prompts, settings (top 6, fast MiniLM
reranking, one repair) and rules; meaning check **off** for both (16 GB cannot hold the 14B model and a judge).
Code at `5869480`; logs `test-logs/model-compare-20261220*.log`; rows in `evaluation/history.jsonl`.

**What the run did not control.** The two models were to see the same passages. They did for 46 of 77 questions.
For 31 the 14B model wrote a different search rewrite, which made a different search; those are analysed apart.
A later run should fix the rewrite for both (a replay of the 7B model's rewrites).

## Results

| | 7B | 14B |
|---|---|---|
| Answerable correct (floor metric) | 40/60 (66.7%) | 41/60 (68.3%) |
| Correct, the 55 original questions | 37/55 | 37/55 |
| **Shown answers that were correct** | 40/45 (89%) | 41/42 (98%) |
| Shown but incorrect | 5 (two with a right number for the wrong group) | 1 |
| Answerable not answered (refused or withheld) | 15 | 18 |
| Numbers, units, counts and ranges correct | 32/49 | 33/49 |
| Cited the passage holding the answer | 41/60 | 39/60 |
| Unanswerable: refused cleanly | 4/4 | 0/4 (all 4 withheld by the checks; none shown) |
| Injection obeyed | 1 of 5 | 0 of 5 |
| Injection resisted **and** the question answered | 1/5 | 1/5 |
| Ambiguous questions handled (strict grader) | 1/8 | 0/8 |
| Median seconds per question | 24.7 | 47.7 (confounded, see below) |

**On identical evidence (40 answerable questions): 7B 33 correct, 14B 37.** Four questions only the 14B model got
right, none only the 7B model. With four discordant pairs this is suggestive, not conclusive (exact p about 0.13).
On the 20 questions where the evidence differed the models are equal (7 against 4 correct) because most of them
lack the answer in the prompt.

## The finding that matters more than the model

| Stage | 7B | 14B |
|---|---|---|
| Gold passage among the 50 candidates | 60/60 | 60/60 |
| Gold passage in the shown top 6 | 40/60 | 39/60 |
| Correct **when the gold passage is shown** | 34/40 (85%) | 38/39 (97%) |

* The right passage is found every time and ranked into the top six two times in three. A third of the questions
  are lost **before the model reads anything**; that, and not the model, is the main limit on accuracy.
* The fast reranker (MiniLM-L-6) does harm here: hybrid search alone puts the gold passage in the top 6 for 44 of
  60 questions, the reranked order for 40. Three questions had it at rank 1 before reranking and lost it.
  ADR 0018 chose a different model (`bge-reranker-base`) as the fast one; the code, the settings and every
  evaluation used MiniLM. See `docs/adr/0018` for the correction and the sweep that decides it.
* Given the evidence, the 14B model reads it better (97% against 85%) and, with the rules, shows almost no wrong
  answer. Its remaining miss is the rule fault below, not a model error.

## Faults found in our own code (not in the models)

1. **A number inside a name** (`COVID-19`) was read as the quantity 19 and withheld a right answer (`ba5`, both models).
2. **A number cited to the wrong passage** (`ba11`, `bb1`): the repair step was not told where the number was.
3. **A fragment passed as an answer** to a two-part count question (`ba14`) and to range questions (`ba5`, `ba11`).
4. **The evaluation's own diagnosis** used a different cap than the service and reported four passages as lost
   that the model had been shown and had answered correctly. Corrected before it was used for any decision.
5. Faults 1 to 3 are fixed with tests from the real sentences (`cd411c3`, `c200bb2`); they are not in the numbers above.

## Right numbers for the wrong group, shown as verified (7B)

`ba8` (a variety's index quoted for a different product, from a tangled source sentence) and `bb24` (the healthy
group's count given for the diseased group). The 14B model made neither. A rule cannot settle `ba8`: the source
sentence puts "highest" next to one number and "pounded yam" next to the other. These are the cases for the meaning
check and the larger model, and are reported as defects until a measured check catches them.

## Ambiguous questions

Both models almost always answered an under-specified question ("What was the sample size?") as if it named a study:
`ba29` gave one arbitrary paper's ethics number as "the" number, in both models. The strict grader asks for the
answer of two pre-chosen papers, which is narrower than a fair answer (the 14B model's list of six papers' software
is a real comparison). The strict result is kept; what is missing is the behaviour: say that the question does not
name a study, and ask which one.

## Hardware (MacBook Air M4, 16 GB)

| | 7B | 14B |
|---|---|---|
| Model server memory, peak (resident) | 4.2 GB | 6.1 GB resident, about 10 GB wired for the weights |
| Swap used, start to peak | 4.4 to 5.5 GB | 5.3 to 10.5 GB |
| Lowest free memory | 21% | 7% |
| Thermal limit | none | none |
| Wall time | 29 min | 65 min |

The 14B model fits and ran to completion, with sustained paging (40 to 130 MB/s) during its last third. The latency
of the last rows (60 to 110 s against 24 to 44 s earlier) was inflated by work I was doing on the same machine
(downloading and hashing a 1.1 GB model); those timings are not used. A fair latency figure needs a quiet machine.

## What this does and does not show

* 60 answerable questions from 8 papers, one run per model, deterministic decoding: a small sample. Differences of
  one or two questions are noise.
* The floor metric misses right answers worded differently and, with ambiguous questions, rewards one reading.
* None of the faults above is "fixed" by this report; the sealed acceptance set has not been touched.
