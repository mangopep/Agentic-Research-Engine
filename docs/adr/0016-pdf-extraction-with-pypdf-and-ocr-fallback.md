# 0016. PDF extraction with pypdf, and OCR for pages without text

**Status:** Accepted

The decision is accepted for text, reading order, numbers and tables. Heading detection is **not** accepted: it misses its targets (see below).

**Implementation:** `rag_engine.adapters.pdf` (`PdfExtractor`, `IsolatedPdfExtractor`) is implemented and tested on generated PDFs and on 15 real papers. It is not yet wired into ingestion. Real scanned documents have not been tested.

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
2. **OCR reads only pages with no text layer.** Pages are drawn with pypdfium2 and read by Tesseract when it is installed. The blocks say they came from OCR and carry a lower confidence (0.7, against 0.95 for text). OCR is 60 times slower, so it is never the first choice.
3. **Docling is not used.** It reads tables well but needs 3.3 GiB per paper and is 90 times slower. It could be reconsidered as a separate worker with its own memory if a corpus needs it.
4. **A document that cannot be trusted is quarantined, never raised and never indexed.** Reasons: not a PDF, encrypted, too large or too many pages, more than 10 percent of pages unreadable, more than 30 percent of pages without text when OCR is not available, garbled text, glyph names left in the text, almost no words, or a number that changed.
5. **The parser runs in a separate process with a time limit** (`IsolatedPdfExtractor`), so a hostile or huge file cannot stall or exhaust the caller. A parser that hangs ends as a quarantined document.
6. **Digit glyph names are repaired.** Some fonts have no character code for digits in tabular, lining or old-style figures, and pypdf prints the name (`/two.tnum`). In the real papers there were 300 to 660 of these in a single paper, in running text and in numbers. They are digits, so they are replaced. Superscript and subscript names are not, because turning 10 to the power 2 into 102 would change the number. Any other glyph name is counted and flagged, and too many quarantine the document.

## What is not accepted or not tested

* **Headings.** Headings are inferred from font size, boldness and font changes. On the 15 papers used while writing the rules, 90 percent of real headings were found, but only about 40 percent of the blocks marked as headings are real headings (target 70 percent). Sentences in unusual fonts and front matter are the main false ones. A false heading puts a wrong section name in a chunk's context. The test for this is kept with its targets and is an expected failure (`xfail`, strict). Until fixed, the section path of PDF chunks must be treated as a hint.
* **Formulas.** Only one of the 15 papers has display formulas, and formulas are not recognised as a block kind in PDF text. Their numbers are kept as text.
* **Real scanned documents.** OCR was measured only on pages drawn from born-digital papers, which is the best case for OCR. No scan, no skewed page and no photographed page has been measured.
* **A reference made by a machine.** The XML in PubMed Central is not checked by a person, and every paper in the test set is born digital.
* **Packaging.** The Tesseract program is not in the application image yet. Adding it adds a package and its vulnerabilities to the image and needs its own scan and decision.
* **Language.** OCR is set to English.

## Consequences

* The ingestion pipeline can take a PDF from any source, with page-level provenance on every block, and can show a clear reason when a document is refused.
* Section names from PDFs cannot yet be trusted for citations. Page numbers can.
* `fonttools` is a runtime dependency because pypdf needs it to decode some embedded fonts.
