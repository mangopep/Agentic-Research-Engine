# 0016. PDF extraction with pypdf, and OCR for pages without text

**Status:** Accepted

The decision is accepted for text, reading order, numbers, tables and headings, measured on real papers. Scanned documents are **not** accepted yet (see the end).

**Implementation:** `rag_engine.adapters.pdf` (`PdfExtractor`, `IsolatedPdfExtractor`) is implemented, tested on generated PDFs and on 36 real papers, and used by the processing stage.

## Context

Most scientific papers outside PubMed Central have no XML, only a PDF. The extractor must keep reading order, numbers (with their signs and units), table rows and the page each piece came from, and must never hand the index a document it could not read properly. A PDF is untrusted input.

## What was measured

Four candidates on the same 15 real PMC Open Access papers (8 with tables, 6 ordinary, 1 with display formulas), each scored against the publisher's own XML for the same paper. The targets were fixed before the runs. Details: `test-logs/2026-12-13-pdf-eval-4-summary.md`.

| | pdfminer.six | **pypdf** | Tesseract OCR | Docling |
|---|---|---|---|---|
| Table rows kept together (target 0.80) | 0.06 | **1.00** | 0.59 | 0.87 |
| Reading order (0.90) | 0.94 | **0.98** | 0.93 | 0.98 |
| Numbers found (0.97) | 1.00 | **1.00** | 0.96 | 0.97 |
| Seconds per page | 0.07 | **0.02** | 1.4 | 1.8 |
| Memory growth per paper (limit 512 MiB) | 23 | **17** | 143 | 3,285 |

pdfplumber was rejected in the first run (word recall 0.58, 1.4 GiB on one paper).

## Decision

1. **pypdf reads every PDF.** It meets the text, order, number and table targets and is the cheapest by far. Licence BSD-3-Clause, pure Python.
2. **OCR reads only pages with no text layer.** Pages are drawn with pypdfium2 and read by Tesseract when it is installed. The blocks say they came from OCR and carry the engine's own mean word confidence for the page, at most 0.85 (a text layer is 0.95). A page whose confidence is under 0.60 is not indexed: it counts as an unreadable page, and a document with more than 10 percent of those is quarantined. OCR is 60 times slower, so it is never the first choice.
3. **Docling is not used.** It reads tables well but needs 3.3 GiB per paper and is 90 times slower. It could be reconsidered as a separate worker with its own memory if a corpus needs it.
4. **A document that cannot be trusted is quarantined, never raised and never indexed.** Reasons: not a PDF, encrypted, too large or too many pages, more than 10 percent of pages unreadable, more than 30 percent of pages without text when OCR is not available, garbled text, glyph names left in the text, almost no words, or a number that changed.
5. **The parser runs in a separate process with a time limit** (`IsolatedPdfExtractor`), so a hostile or huge file cannot stall or exhaust the caller. A parser that hangs ends as a quarantined document.
6. **Digit glyph names are repaired.** Some fonts have no character code for digits in tabular, lining or old-style figures, and pypdf prints the name (`/two.tnum`). In the real papers there were 300 to 660 of these in a single paper, in running text and in numbers. They are digits, so they are replaced. Superscript and subscript names are not, because turning 10 to the power 2 into 102 would change the number. Any other glyph name is counted and flagged, and too many quarantine the document.

## What is not accepted or not tested

* **Headings are a good hint, not the source's own structure.** They are inferred from font size, boldness and font changes. On 36 real papers (the 15 used for the rules and 21 more that were not) 81 percent of real body headings are found (median, target 70) and 86 percent of the blocks marked as headings are real titles (target 70). The worst papers are not explained: one finds no heading at all, three find only 10 to 20 percent of theirs, and the worst paper has only 38 percent of its marked headings right. The 21 later papers were not used to write the rules, but the running-header fix came from looking at them, so they no longer count as untouched. A false heading puts a wrong section name in a chunk's context, so a citation shows the page for certain and the section as a best guess. Two defects found on the way: a running header with a page number (`Journal | 2022 13:5560 3`) differed on every page and was taken for a heading on every page (precision 0.82 to 0.86 once numbers are ignored when comparing); a heading with a ligature (`Identiﬁcation`) can be cut at the ligature. The second is not fixed.
* **Formulas.** Only one of the 15 papers has display formulas, and formulas are not recognised as a block kind in PDF text. Their numbers are kept as text.
* **Scanned pages: words are accepted, numbers are not.** Measured on damaged copies of real pages (`tests/integration/test_pdf_scans.py`, `scripts/eval_ocr.py`), with a development set (the 15 papers of `pmc-structure-v1`) and a held-out set of 19 papers that had never been read by OCR (56 pages, read once, `test-logs/2026-12-18-ocr-heldout-1.log`):

  | Held-out scenario | Words (target) | Numbers (target) | Pages refused |
  |---|---|---|---|
  | Clean 300 dpi | 0.951 (0.95) | **0.877 (0.95)** | 2 of 56 |
  | Office scan, 200 dpi, tilt, grain, JPEG | 0.949 (0.90) | **0.824 (0.90)** | 2 of 56 |
  | Photocopy, 200 dpi black and white | 0.944 (accepted pages at least 0.85) | 0.791 | 7 of 56 |
  | Poor, 150 dpi black and white, heavy grain | all refused | | 56 of 56 |

  The number targets are **not met and not hidden**: the two tests fail when run with a dataset, and are not marked as expected failures. Without the confidence checks, the poor scans would have a median word recall of 0.11.

  **Why numbers are wrong, measured on the development set.** (1) Preprocessing did not help: 400 dpi, contrast, deskew, a local threshold and a single-block layout mode changed number recall by less than 0.03, in both directions. (2) A second reading at another resolution does not predict correctness: numbers that both readings gave were right about as often as the others. (3) Checks for impossible numbers (two decimal points, leading zeros) did not either. (4) What did help is Tesseract's own confidence on the words that hold digits: precision of the numbers read rose from 0.80 to 0.89 to 0.93 as the threshold rose to 90, at the price of refusing 40 percent of the pages. (5) Most of the gap is the reference, not OCR: on pages that hold raster figures, 38 percent of the numbers OCR reads are not in the page's text layer (labels baked into images), against 11 percent on pages with none. What OCR really gets wrong is a column table whose neighbouring numbers merge (`47.3 49.7` read as `47.349.7`), a decimal point read as a comma, citation superscripts joined to the word before them, and chemical subscripts.

  **What the extractor does about it.** A page whose digit-holding words average under 0.70 confidence (when it has at least five of them) is refused as unreadable, whatever the confidence of its other words. Every OCR block that holds a digit carries `numbers_unverified`. OCR confidence is capped at 0.85. Nothing is corrected or guessed. A high confidence does not mean a number is right: even among pages with numeric confidence of 90 or more, about 7 percent of the numbers were not in the reference. **OCR text must not be used for a numeric fact without the page image.** The chunker and the chunk table do not yet carry `numbers_unverified` to the search index; that is a requirement of the index work (the chunk needs a flags column).

  **Genuine scans.** PubMed Central holds 1867 issues of the Chicago Medical Examiner as scans (`is_historical_ocr`, CC0) with PMC's own OCR text. Four to five pages each of five of them were drawn without their text layer and read by this extractor: no refusal, words agree with PMC's OCR text by 0.77 to 0.91 on the four articles read in full (`test-logs/2026-12-18-ocr-real-scans-2.log`). That is agreement between two OCR engines, not accuracy; there is no human-checked text for them. No phone photograph, folded page or handwriting was measured.

  **Packaging and isolation.** Tesseract stays optional and is not in the application image: it adds packages and findings that need their own decision, and the number result above means it should not be switched on for numeric content yet. When it is, the right place is a separate, resource-limited container profile (no network, read-only, a memory and time limit) that the processing job calls with one page image, because Tesseract is native code reading untrusted images. The PDF parser already runs in a child process with a time limit. No such service is built now.
* **A reference made by a machine.** The XML in PubMed Central is not checked by a person, and every paper in the test set is born digital.
* **Packaging.** The Tesseract program is not in the application image yet. Adding it adds a package and its vulnerabilities to the image and needs its own scan and decision.
* **Language.** OCR is set to English.

## Consequences

* The ingestion pipeline can take a PDF from any source, with page-level provenance on every block, and can show a clear reason when a document is refused.
* Section names from PDFs cannot yet be trusted for citations. Page numbers can.
* `fonttools` is a runtime dependency because pypdf needs it to decode some embedded fonts.
