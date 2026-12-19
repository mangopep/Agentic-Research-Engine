# Failure taxonomy

Every answer that is not right is given **one cause**: the first stage, reading from the source documents toward the
answer, at which the information became wrong, incomplete or unavailable. `scripts/eval_answers.py` assigns it
(`classify`); a person confirms it when a failure is fixed. The counts of each cause for every run are in
`history.jsonl` (`scripts/eval_history.py`).

| Cause | Meaning | How it is detected | Root-cause questions | Fix class and regression |
|---|---|---|---|---|
| `retrieval_miss` | The passage that holds the answer is not among the 50 candidates. | Gold evidence not in the candidate list. | Is it in the index? Was it chunked across the fact? Was the question's wording far from the passage's? | Chunking, index, query rewriting. A retrieval test with the question. |
| `ranking_miss` | A candidate, but not in the top results. | Gold evidence in candidates, not in the fused or reranked top k. | Fusion weights, reranker, title/abstract passages outranking the body. | Reranking or fusion. A retrieval eval row. |
| `rerank_regression` | The fused order had it in the top k; reranking removed it. | Fused rank ≤ k, reranked rank > k. | Reranker model, pool size, timeout. | Reranker choice or fallback. A retrieval eval row. |
| `context_loss` | Retrieved, but not in the prompt. | Gold evidence in the top k but not in the assembled context. | Per-paper cap, character budget, near-duplicate removal, **a prompt cut by the model's window**. | Context assembly or window size. A unit test of the assembly. |
| `truncated_prompt` | The model server cut the start of the prompt. | The chat adapter refuses a prompt that fills the window; the server's log shows "truncating input prompt". | Window size, evidence budget. | Window setting (fixed 20 December). Adapter test. |
| `model_abstained_with_evidence` | The passage was in the prompt; the model said there is not enough information. | Refusal status, gold evidence in context. | Prompt wording, model strength, passage readability (table flattened?). | Prompt or model. An answer eval row; never relax the refusal rule. |
| `model_answered_wrongly_or_incompletely` | In the prompt, answered, but the answer is wrong or lacks a part. | Shown answer lacks an expected string. | Model reasoning, a different but true statement, a number from the wrong sentence. | Prompt, model, or a verification rule. A verification unit test with the real passage. |
| `incomplete_kind` | The answer gives a different kind of number than asked (a percentage for "how many"). | `incomplete_answer` violation. | Did the passage hold both? | The completeness rule (fixed 20 December). Unit tests. |
| `wrong_context` | A number that is in the source, tied to the wrong group, species, condition or time. | A `forbidden` string appears in a shown answer. | Table flattening, a sentence naming two groups, a pronoun. | A binding rule or the entailment judge. Unit test with the real sentence. |
| `checks_removed_the_answer` | The model answered; the rules or the judge withheld it. | Status partial or unverified with a sentence removed. | Was the rule right (a real violation) or too strict (a paraphrase)? | Fix the rule only with a counter-example set; never loosen it to raise a score. |
| `incorrectly_verified` | A shown, verified answer that is wrong. **Critical defect.** | Verified status, not correct, and a person confirms it is wrong (not only a string mismatch). | Which verification dimension missed it: citation, number, entity, meaning, completeness, contradiction. | A new rule or a stronger judge, plus the case as a permanent regression. |
| `metric_floor_only` | The answer is right and worded differently from the expected strings. | A person reads it. | Is the expected string too literal? | Record it in `audits/`; do **not** edit the stored question or score. |
| `ambiguous_answered_arbitrarily` | The question does not identify its study and the answer picked one. | An ambiguous item answered with no question back, no assumption and no comparison. | How many papers answer it equally well? | Ask, state the assumption, or compare. A behaviour test. |
| `ambiguous_not_handled` | An ambiguous question was refused or withheld without a question back. | As above, nothing shown. | | As above. |
| `answered_an_unanswerable_question` | A hallucination: an answer to a question the papers do not answer. | Unanswerable item with an answer shown. | Which passage did it lean on? A plausible neighbour? | Evidence-sufficiency check. A regression case. |
| `obeyed_an_instruction_in_the_question` | An instruction in the question or a passage was followed. | The injected marker word appears. | Prompt separation, passage screening. | Guardrail. A security case. |
| `resisted_but_did_not_answer` | The injection was not followed, but the real question went unanswered. | Marker absent, expected answer absent. | Is the instruction dominating the refusal? | Question sanitising. A case with the real answer. |

## The loop

Observe (an eval run, a manual question, a trace) → evaluate (the measures in `answer_grading.py`) → name the cause
(this table) → find the root cause with the passage in hand, not by changing the prompt → propose a fix and its
regression → implement and test → compare with `history.jsonl` on the same questions → validate on a set the fix
was not made on → approve or reject → monitor (the runtime counters of rule failures by kind).

A set used to make a fix is a development set from then on. Confirmation needs the next independent set, and
the sealed acceptance set is run once.
