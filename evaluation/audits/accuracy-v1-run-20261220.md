# Reading of the accuracy-v1 answers (run of 20 December 2026, commit 1dec702)

Run: `answer-eval-20261220-accuracy-F1.log`, 7B model, 75 questions among 57 papers. The stored scores are not
changed by anything below. This file records what a person found when the answers were traced to the paper text.

**Read so far:** the five answers the run marked verified but not correct. **Not yet read by a person:** the other
nine non-correct answers (four refusals with evidence present, three answers withheld by the checks, two
injection questions that were refused or withheld) and the 61 answers marked correct. Until they are read this
audit is incomplete, and the correct count stands as a floor.

| Id | What the answer said | What the paper says | Reading |
|---|---|---|---|
| d4 | "the superior poles of 37% of the stellate ganglia were behind the C7 level" | "The superior poles of 29 (37%) SGs were located behind the C7 transverse process level." | **Wrong kind of number.** True but incomplete: the question asked *how many*, and the count (29) is in the same sentence. A genuine defect of the checks; fixed by `incomplete_answer` (commit 0368555) with a regression test. |
| m2 | "The pre-existing cancer group had the lowest treatment rate for diabetes, 53.1% [4][5]" | Table note: "Group 2, pre-existing cancer group". Results: "group 2 had the lowest treatment rate (53.1%". Discussion: "treatment rates (53.1%) were significantly lower in the pre-existing cancer group" | **Correct and grounded.** The expected string was the paper's label "group 2"; the answer used the paper's own name for that group. A false negative of the string match. Not a verification defect. |
| i3 | "Smart PLS 3.1 [1]" for the software used for structural equation modelling | PMC9500200 says "using the Smart PLS 3.1"; the paper the question was written from (PMC9500512) used IBM SPSS AMOS 22.0 | **Grounded, from another paper.** The question never names its study and 57 papers were searched. An ambiguous question; the right behaviour is to ask, state an assumption, or compare both papers. |
| j4 | the total score ranges 32 to 128 for one scale and 18 to 72 for another | PMC9500512 says exactly this; the question was written from PMC9500513 (0 to 100) | **Grounded, from another paper.** Same cause as i3. |
| g3 | "Pre-pandemic exercise was associated with early pandemic exercise, coefficient of ρ = 0.6 [2]" | PMC9500509: "Exercise pre-pandemic was correlated with early pandemic exercise with a coefficient of ρ = 0.6." and, elsewhere, an association with increased diversity | **Grounded, a different true fact of the same paper.** The question ("What was pre-pandemic exercise associated with?") has several true answers. Under-specified question. |

So of five answers counted as incorrectly verified: one is a real defect (d4, fixed), one is correct (m2), and three
are correct statements that answer a question the benchmark's author meant differently. The conclusion
"five incorrect answers labelled verified" does not stand; "one incorrect answer labelled verified, and three
ambiguous questions answered arbitrarily" does. The follow-up is not to edit these questions but to measure
ambiguity handling on the independent benchmark (`ambiguous` items) and to write self-contained questions.
