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
* **Scanned pages (measured on damaged copies of real pages, not on photographs).** 36 pages of 12 real papers were drawn as images and damaged the way scanners do (`tests/integration/test_pdf_scans.py`, logs `2026-12-18-ocr-scans-*.log`). Words: 0.955 of the words of a clean 300 dpi page are read (target 0.95), 0.948 at 200 dpi with tilt, blur, grain and JPEG (target 0.90), 0.93 for a 200 dpi black and white photocopy. **Numbers are not accepted**: 0.88 clean and 0.85 for the office scan against targets of 0.95 and 0.90 (single digits are not counted; the test fails when run with a dataset, and is not marked as an expected failure). What is missed is mostly citation superscripts, chemical subscripts (`1O2`, `ZnCr2O4`) and signs, so OCR text must not be used for numeric facts without the page image. The 150 dpi black and white scan with heavy grain is refused (every page): without the confidence check its median word recall would be 0.11, which is garbage. Three faults of the measure (hyphen against en dash, minus and plus signs, single digits) were corrected after the first run and are listed in the test's docstring. No phone photograph, folded page or handwriting was measured.
* **A reference made by a machine.** The XML in PubMed Central is not checked by a person, and every paper in the test set is born digital.
* **Packaging.** The Tesseract program is not in the application image yet. Adding it adds a package and its vulnerabilities to the image and needs its own scan and decision.
* **Language.** OCR is set to English.

## Consequences

* The ingestion pipeline can take a PDF from any source, with page-level provenance on every block, and can show a clear reason when a document is refused.
* Section names from PDFs cannot yet be trusted for citations. Page numbers can.
* `fonttools` is a runtime dependency because pypdf needs it to decode some embedded fonts.
