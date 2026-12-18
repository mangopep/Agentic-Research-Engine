"""Formulas in JATS. PubMed Central gives each one as TeX (inside a page set-up), MathML and a picture.

Reading all three put the page set-up lines (`\\usepackage{amsmath}` and the like) into paragraphs and table
rows, from where they went into chunks and embeddings. Found on real papers: up to 20 of 112 blocks of one
paper held them.
"""

from rag_engine.adapters.jats import JatsExtractor
from rag_engine.engine.core.extraction import BlockKind

PMC_TEX = (
    "\\documentclass[12pt]{minimal}\n\\usepackage{amsmath}\n\\usepackage{wasysym}\n"
    "\\setlength{\\oddsidemargin}{-69pt}\n\\begin{document}$${{0}^e}$$\\end{document}"
)
MATHML = "<mml:math><mml:msup><mml:mn>0</mml:mn><mml:mi>e</mml:mi></mml:msup></mml:math>"


def article(body: str) -> str:
    return f"""<?xml version="1.0"?>
<article article-type="research-article" xmlns:mml="http://www.w3.org/1998/Math/MathML">
<front><article-meta>
  <title-group><article-title>Formulas</article-title></title-group>
</article-meta></front>
<body><sec><title>Results</title><p>Some text to read.</p>{body}</sec></body>
</article>"""


def blocks(body: str, kind: BlockKind) -> list:  # type: ignore[type-arg]
    document = JatsExtractor().extract(article(body).encode(), "application/xml")
    assert not document.quality.quarantine, document.quality.reasons
    return [b for b in document.blocks if b.kind is kind]


def test_an_inline_formula_is_read_once_and_without_the_tex_page_set_up() -> None:
    formula = (
        f"<inline-formula><alternatives><tex-math>{PMC_TEX}</tex-math>{MATHML}"
        "<inline-graphic/></alternatives></inline-formula>"
    )
    paragraph = blocks(f"<p>The current is {formula} at rest.</p>", BlockKind.PARAGRAPH)[-1]
    assert paragraph.text == "The current is 0e at rest."


def test_a_formula_given_only_as_tex_keeps_the_formula_and_drops_the_set_up() -> None:
    formula = f"<inline-formula><tex-math>{PMC_TEX}</tex-math></inline-formula>"
    paragraph = blocks(f"<p>Value {formula} here.</p>", BlockKind.PARAGRAPH)[-1]
    assert paragraph.text == "Value {{0}^e} here."


def test_a_formula_in_a_table_cell_adds_no_tex_set_up_to_the_row() -> None:
    formula = f"<alternatives><tex-math>{PMC_TEX}</tex-math>{MATHML}</alternatives>"
    cell = f"<td><inline-formula>{formula}</inline-formula></td>"
    table = (
        f"<table-wrap id='t1'><label>Table 1</label><caption><p>Rates</p></caption>"
        f"<table><tr><th>Dose</th><th>n</th></tr><tr>{cell}<td>3</td></tr></table></table-wrap>"
    )
    [block] = blocks(table, BlockKind.TABLE)
    assert block.attributes["rows"][1] == ["0e", "3"]


def test_a_displayed_equation_keeps_its_formula_and_drops_the_tex_set_up() -> None:
    formula = f"<alternatives><tex-math>{PMC_TEX}</tex-math>{MATHML}</alternatives>"
    equation = f"<disp-formula id='e1'>{formula}</disp-formula>"
    [block] = blocks(equation, BlockKind.EQUATION)
    assert block.attributes["tex"] == "{{0}^e}"
    assert "documentclass" not in block.text
    assert "<mml:math" in str(block.attributes["mathml"])  # the MathML is kept unchanged
