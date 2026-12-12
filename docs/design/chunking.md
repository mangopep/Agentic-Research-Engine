# Chunking

!!! info "Status: partly implemented"
    The chunker is implemented and unit-tested on constructed documents, random documents and one JATS article. It has not been run on real extracted documents, no model tokenizer is connected, and its effect on retrieval quality is not measured. The size defaults are starting values, not tuned.

## The problem

Search and answer generation work on pieces of text, not on whole papers. A piece must be small enough for the embedding model, yet large enough to make sense alone. Cut badly and you get a sentence torn in half, a table without its header, or a number that lost its unit. A citation must also point at the exact place in the source the text came from.

## What the chunker does

Input: an `ExtractedDocument` (blocks with their section path and source span). Output: a list of `Chunk`s. Code: `engine/core/chunking.py` (contract), `engine/services/chunker.py` (rules). It has no framework dependency and no I/O.

| Rule | Why |
|---|---|
| A chunk never crosses a section | A passage is judged by its section; mixing "Methods" and "Results" confuses both retrieval and citation |
| Title and abstract are chunks of their own | They answer different questions than body text |
| Prose is cut between sentences | A whole sentence keeps its meaning. Abbreviations such as "et al." and "Fig." do not end a sentence |
| A sentence too long for a chunk is cut between words, never between two digits, never inside a word | A number written `1 234` must not be split in half |
| A table is one chunk. If it is too large it is cut between rows and every part repeats the header row | A row without its header is meaningless |
| An equation is one chunk and is never cut | Half an equation is a different equation |
| The next chunk may start with the last sentences of the one before (default 15 percent of the target size) | A statement across a boundary is whole in at least one chunk. Never across a section, table or equation |
| Headings and bibliography entries are not chunked, and are counted in `skipped_blocks` | References would dominate similarity search; a heading is already in each chunk's path |

`text` holds only slices of the original blocks, joined by a blank line. `embed_text` is the heading path (`Results > Dose`) followed by `text`: this is what is embedded. `spans` list, for every slice, the block's locator, page and the character range inside the block, so a citation can be checked against the source exactly. A table's text is built from its cells, so its span has no character range.

## Sizes

| Setting | Default | Meaning |
|---|---|---|
| `max_tokens` | 512 | Hard limit on `embed_text`, counted by the embedding model's own tokenizer |
| `target_tokens` | 400 | A chunk is closed before a sentence would pass this |
| `overlap_ratio` | 0.15 | Share of the target repeated at the start of the next chunk, in whole sentences only. If one sentence is longer than that share, there is no overlap |

The tokenizer is supplied by the embedding provider (milestone 8). `ApproximateTokenizer` (one token per six letters, one per punctuation mark) is for tests and development. It can differ from a real tokenizer, so the real one must be used before the limit is trusted.

## Identifiers and versions

`chunk_id = "ch_" + first 32 hex of sha256(source_sha256, chunker_version, ordinal)`. The same document and chunker give the same IDs, so writing again changes nothing. A changed document or a new chunker version gives new IDs. `content_sha256` is the hash of `text` alone, so an unchanged chunk can be recognised after a re-run. The current version is `chunker-1`. Any change to the rules that changes output must change this version, and the index records it (see [Ingestion](ingestion.md#indexing)).

## When something does not fit

| Case | What happens |
|---|---|
| An equation, a table row or a single word is longer than `max_tokens` | It is kept whole and the chunk carries the flag `oversize`. The embedding stage must decide: truncate openly or keep it out of vector search. Nothing is cut silently |
| A table is split | Each part has the flag `table-split` |
| A chunk begins with repeated sentences | Flag `overlap` and `overlap_tokens` say how many tokens |
| A document has no usable blocks | No chunks. The extraction stage has already quarantined it |

## How it connects

Extraction produces blocks; the chunker reads them; the embedding stage reads `embed_text`; the index stores `text`, `spans`, the section path and the IDs; citation checking compares an answer's quoted text with `text` and `spans`. The chunker never reads the original file or the database.

## How it was tested

`tests/runtime/test_chunker.py`, 26 tests, run in under a second:

- Hand-built cases for each rule above, including the abbreviation, the digit separator, the oversize cases, the table split and the equation.
- Property tests on 150 random documents: limits hold or the chunk is flagged; each chunk lies in one section; each chunk's text equals the slices its spans name; no number in the input is missing from the output; the same input gives the same chunks. A second property checks that, without overlap, no word is lost.
- One end-to-end case through the real JATS extractor: table, equation and abstract chunks, and the minus sign and thousands separator unchanged.

Measured: all pass. Not measured: speed on large documents, retrieval quality, behaviour on PDF-derived blocks (reconstructed reading order, lower confidence), and sentence splitting beyond English-style text.

## Limits and trade-offs

- Sentence splitting uses punctuation and a short abbreviation list. It will mis-split some text (for example, a sentence ending in an unlisted abbreviation). The size limit still holds; only the cut falls in a poorer place.
- Overlap costs extra storage and some duplicate hits, and helps statements that cross a boundary. Whether 15 percent is right needs the retrieval evaluation.
- Chunk sizes of 400 tokens are a common starting point, not a result from this project's data.
- A table is flattened to `a | b` lines. Merged cells and nested tables are not represented.
