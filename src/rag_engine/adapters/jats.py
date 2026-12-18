"""JATS XML, the structured format PubMed Central and many publishers provide, as extracted blocks.

The source already says what is a heading, a paragraph, a table, a caption, an equation and a
reference, so nothing is reconstructed from page layout and every block has confidence 1.0. The XML
is untrusted: entity declarations and external references are refused, depth and block counts are
bounded, and a document that cannot be read is returned as quarantined with reasons, never raised
and never indexed as empty. Equations keep their TeX or MathML source unchanged. The only change
to text is `normalise_text`, and a check proves no number, sign or unit differs afterwards.
"""

import hashlib
import re
from collections.abc import Callable
from xml.etree import ElementTree as StdElementTree
from xml.etree.ElementTree import Element

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.extraction import (
    Block,
    BlockKind,
    ExtractedDocument,
    QualityReport,
    SourceSpan,
    normalise_text,
    numeric_tokens,
)

# Keep the prefixes JATS documents use, so MathML and links are written back as the source had them.
for _prefix, _uri in (
    ("mml", "http://www.w3.org/1998/Math/MathML"),
    ("xlink", "http://www.w3.org/1999/xlink"),
    ("xsi", "http://www.w3.org/2001/XMLSchema-instance"),
    ("ali", "http://www.niso.org/schemas/ali/1.0/"),
):
    StdElementTree.register_namespace(_prefix, _uri)

MEDIA_TYPES = {"application/xml", "text/xml", "application/jats+xml"}
MAX_BYTES = 50 * 1024 * 1024
MAX_BLOCKS = 200_000
MAX_DEPTH = 64
REPLACEMENT = "�"
_ARTICLE_TYPES_OF_NOTE = {"retraction", "correction", "expression-of-concern"}
_RELATED = {"retracted-article": "retraction", "corrected-article": "correction"}


class _LimitError(Exception):
    pass


def _local(element: Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


_LATEX_BODY = re.compile(r"\\begin\{document\}(.*?)\\end\{document\}", re.DOTALL)


def _latex_formula(source: str) -> str:
    """The formula of a TeX block. PubMed Central wraps each one in a page set-up (`\\documentclass`,
    `\\usepackage`, ...) that is not part of the formula and would read as words in the text."""
    found = _LATEX_BODY.search(source)
    return (found.group(1) if found else source).strip().strip("$").strip()


def _plain(element: Element) -> str:
    """The text under an element, in order, without the second copy of a formula.

    JATS gives an inline formula as `<alternatives>` holding its MathML, its TeX and a picture. Reading all
    of it twice puts the TeX set-up lines and the formula, twice, into the text. One copy is kept: the MathML
    when there is one, else the TeX."""
    name = _local(element)
    if name == "alternatives":
        children = list(element)
        chosen = next((c for c in children if _local(c) == "math"), None)
        chosen = (
            chosen if chosen is not None else next((c for c in children if _local(c) == "tex-math"), None)
        )
        return _plain(chosen) if chosen is not None else ""
    if name == "tex-math":
        return _latex_formula("".join(element.itertext()))
    return (element.text or "") + "".join(_plain(c) + (c.tail or "") for c in element)


def _text(element: Element) -> str:
    """All the text under an element, in order. Inline math keeps its text; nothing is dropped."""
    return normalise_text(_plain(element))


def _children(element: Element, name: str) -> list[Element]:
    return [c for c in element if _local(c) == name]


def _raw_text(element: Element | None) -> str:
    return _plain(element) if element is not None else ""


def _first(element: Element, path: list[str]) -> Element | None:
    node: Element | None = element
    for name in path:
        found = [c for c in (node if node is not None else []) if _local(c) == name]
        node = found[0] if found else None
    return node


def _has_cells(block: Block) -> bool:
    rows = block.attributes.get("rows")
    return isinstance(rows, list) and any(rows)


class JatsExtractor:
    name = "jats"
    version = "2"  # 2: a formula is read once, without its TeX page set-up

    def extract(self, content: bytes, media_type: str) -> ExtractedDocument:
        if media_type.split(";")[0].strip().lower() not in MEDIA_TYPES:
            raise InvalidInputError("not an XML document")
        digest = hashlib.sha256(content).hexdigest()

        def quarantined(reason: str, metadata: dict[str, object] | None = None) -> ExtractedDocument:
            report = QualityReport(0.0, ("quarantined",), True, (reason,))
            return ExtractedDocument(digest, self.name, self.version, (), report, metadata or {})

        if len(content) > MAX_BYTES:
            return quarantined("the document is larger than allowed")
        try:
            root = ElementTree.fromstring(content, forbid_dtd=False)  # a DOCTYPE is normal; entities are not
        except DefusedXmlException:
            return quarantined("the document uses XML features that are refused")
        except ElementTree.ParseError:
            return quarantined("the document is not well-formed XML")
        if _local(root) != "article":
            return quarantined("the document is not a JATS article")
        try:
            return self._read(root, digest)
        except _LimitError as limit:
            return quarantined(str(limit))

    # --- reading ---------------------------------------------------------------------------

    def _read(self, root: Element, digest: str) -> ExtractedDocument:
        blocks: list[Block] = []
        raw_numbers: dict[str, int] = {}  # numbers in the source text of everything kept

        def add(
            kind: BlockKind,
            element: Element,
            text: str,
            path: tuple[str, ...],
            locator: str,
            raw: list[str] | None = None,
            **attrs: object,
        ) -> None:
            if len(blocks) >= MAX_BLOCKS:
                raise _LimitError("the document has more blocks than allowed")
            if not text and kind not in {BlockKind.TABLE, BlockKind.EQUATION}:
                return
            blocks.append(Block(kind, text, path, SourceSpan("jats", locator), 1.0, attrs))
            # The numbers of exactly the source text this block was made from, to be compared later
            # with the numbers in what was kept.
            for piece in raw if raw is not None else [_plain(element)]:
                for token, count in numeric_tokens(piece).items():
                    raw_numbers[token] = raw_numbers.get(token, 0) + count

        front = _first(root, ["front"])
        meta = _first(front, ["article-meta"]) if front is not None else None
        metadata = self._metadata(root, meta)
        if meta is not None:
            title = _first(meta, ["title-group", "article-title"])
            if title is not None:
                add(
                    BlockKind.TITLE,
                    title,
                    _text(title),
                    (),
                    "/article/front/article-meta/title-group/article-title",
                )
            for index, abstract in enumerate(_children(meta, "abstract"), start=1):
                kind = str(abstract.get("abstract-type") or "abstract")
                for n, paragraph in enumerate(abstract.iter(), start=1):
                    if _local(paragraph) == "p":
                        add(
                            BlockKind.ABSTRACT, paragraph, _text(paragraph), (kind,),
                            f"/article/front/article-meta/abstract[{index}]/p[{n}]",
                        )  # fmt: skip
        body = _first(root, ["body"])
        if body is not None:
            self._walk(body, (), "/article/body", 0, add)
        back = _first(root, ["back"])
        if back is not None:
            for number, ref in enumerate((r for r in back.iter() if _local(r) == "ref"), start=1):
                citation = next(
                    (c for c in ref if _local(c) in {"mixed-citation", "element-citation", "citation"}), ref
                )
                ids = {
                    str(p.get("pub-id-type")): (p.text or "").strip()
                    for p in citation.iter()
                    if _local(p) == "pub-id" and p.get("pub-id-type")
                }
                add(
                    BlockKind.REFERENCE,
                    ref,
                    _text(citation),
                    ("references",),
                    f"/article/back/ref-list/ref[{number}]",
                    raw=[_plain(citation)],
                    ids=ids,
                )
        return self._finish(digest, blocks, raw_numbers, metadata)

    def _walk(
        self, node: Element, path: tuple[str, ...], locator: str, depth: int, add: Callable[..., None]
    ) -> None:
        if depth > MAX_DEPTH:
            raise _LimitError("the document is nested deeper than allowed")
        counters: dict[str, int] = {}
        for child in node:
            name = _local(child)
            counters[name] = counters.get(name, 0) + 1
            here = f"{locator}/{name}[{counters[name]}]"
            if name == "sec":
                heading = _first(child, ["title"])
                title = _text(heading) if heading is not None else ""
                if heading is not None and title:
                    add(BlockKind.HEADING, heading, title, path, f"{here}/title")
                self._walk(child, (*path, title) if title else path, here, depth + 1, add)
            elif name == "p":
                add(BlockKind.PARAGRAPH, child, _text(child), path, here)
            elif name == "list":
                for n, item in enumerate((i for i in child.iter() if _local(i) == "list-item"), start=1):
                    add(BlockKind.LIST_ITEM, item, _text(item), path, f"{here}/list-item[{n}]")
            elif name == "table-wrap":
                caption = _first(child, ["caption"])
                label = _first(child, ["label"])
                rows = [
                    [_text(cell) for cell in row if _local(cell) in {"td", "th"}]
                    for row in child.iter()
                    if _local(row) == "tr"
                ]
                raw = [_plain(x) for x in (caption, label) if x is not None]
                raw += [
                    _plain(cell)
                    for row in child.iter()
                    if _local(row) == "tr"
                    for cell in row
                    if _local(cell) in {"td", "th"}
                ]
                add(
                    BlockKind.TABLE, child, _text(caption) if caption is not None else "", path, here,
                    raw=raw, label=_text(label) if label is not None else "", rows=rows,
                )  # fmt: skip
            elif name == "fig":
                caption = _first(child, ["caption"])
                label = _first(child, ["label"])
                text = " ".join(
                    t
                    for t in (
                        _text(label) if label is not None else "",
                        _text(caption) if caption is not None else "",
                    )
                    if t
                )
                # The numbers to check are those of the label and caption that were kept, not of the whole
                # figure: a credit line or link in it is left out on purpose, and its digits are not "lost".
                used = [_raw_text(label), _raw_text(caption)]
                add(BlockKind.FIGURE_CAPTION, child, text, path, here, raw=used)
            elif name == "disp-formula":
                tex = next((_text(e) for e in child.iter() if _local(e) == "tex-math"), "")
                mathml = next(
                    (
                        StdElementTree.tostring(e, encoding="unicode")
                        for e in child.iter()
                        if _local(e) == "math"
                    ),
                    "",
                )
                source = [next((e for e in child.iter() if _local(e) == "tex-math"), child)]
                add(
                    BlockKind.EQUATION,
                    child,
                    tex or _text(child),
                    path,
                    here,
                    raw=[_plain(e) for e in source],
                    tex=tex,
                    mathml=mathml,
                )
            elif name in {"fn", "fn-group", "boxed-text", "disp-quote", "app", "ack"}:
                self._walk(child, path, here, depth + 1, add)

    def _metadata(self, root: Element, meta: Element | None) -> dict[str, object]:
        data: dict[str, object] = {"article_type": root.get("article-type")}
        flags: list[str] = []
        if root.get("article-type") in _ARTICLE_TYPES_OF_NOTE:
            flags.append(str(root.get("article-type")))
        for element in root.iter():
            if _local(element) == "related-article" and element.get("related-article-type") in _RELATED:
                flags.append(_RELATED[str(element.get("related-article-type"))])
        data["status_flags"] = sorted(
            set(flags)
        )  # a retraction is a judgement on the work, not a rights change
        if meta is None:
            return data
        data["ids"] = {
            str(e.get("pub-id-type")): (e.text or "").strip()
            for e in meta
            if _local(e) == "article-id" and e.get("pub-id-type")
        }
        dates = [d for d in meta.iter() if _local(d) == "pub-date"]
        if dates:
            parts = {_local(p): (p.text or "").strip() for p in dates[0]}
            data["published"] = {k: parts[k] for k in ("year", "month", "day") if parts.get(k)}
        data["authors"] = [
            " ".join(
                (n.text or "").strip()
                for n in contrib.iter()
                if _local(n) in {"given-names", "surname"} and (n.text or "").strip()
            )
            for contrib in meta.iter()
            if _local(contrib) == "contrib" and contrib.get("contrib-type") == "author"
        ]
        return data

    def _finish(
        self, digest: str, blocks: list[Block], raw_numbers: dict[str, int], metadata: dict[str, object]
    ) -> ExtractedDocument:
        kinds = [b.kind for b in blocks]
        flags: list[str] = []
        reasons: list[str] = []
        if BlockKind.TITLE not in kinds:
            flags.append("no-title")
        if BlockKind.ABSTRACT not in kinds:
            flags.append("no-abstract")
        body = sum(k in {BlockKind.PARAGRAPH, BlockKind.LIST_ITEM} for k in kinds)
        if body == 0:
            reasons.append("the document has no body text")
        if any(REPLACEMENT in b.text for b in blocks):
            flags.append("replacement-characters")
        if any(b.kind is BlockKind.TABLE and not _has_cells(b) for b in blocks):
            flags.append("table-without-cells")
        # No number, sign or unit may differ from the source text.
        kept: dict[str, int] = {}
        for block in blocks:
            rows = block.attributes.get("rows")
            pieces = [block.text, str(block.attributes.get("label", ""))]
            pieces += [cell for row in rows for cell in row] if isinstance(rows, list) else []
            for piece in pieces:
                for token, count in numeric_tokens(piece).items():
                    kept[token] = kept.get(token, 0) + count
        if kept != {k: v for k, v in raw_numbers.items() if v}:
            reasons.append("a number differs from the source text")
        score = max(0.0, 1.0 - 0.15 * len([f for f in flags if f != "quarantined"]))
        counts = {kind.value: kinds.count(kind) for kind in BlockKind if kinds.count(kind)}
        report = QualityReport(0.0 if reasons else score, tuple(flags), bool(reasons), tuple(reasons), counts)
        return ExtractedDocument(digest, self.name, self.version, tuple(blocks), report, metadata)
