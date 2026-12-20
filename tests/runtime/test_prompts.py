"""Prompt templates: what makes a version trustworthy, and what a render will and will not do."""

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from rag_engine.adapters.prompt_files import load_directory, load_file
from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.prompts import PromptRegistry, PromptTemplate, Variable

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"


def template(**changes: object) -> PromptTemplate:
    fields: dict[str, object] = {
        "id": "demo", "version": 1, "purpose": "test", "system": "Be brief.",
        "user": "Q: <<<{{question}}>>> Context: {{context}}",
        "variables": (Variable("question", 100, untrusted=True), Variable("context", 50)),
    }  # fmt: skip
    return PromptTemplate(**{**fields, **changes})  # type: ignore[arg-type]


def test_a_render_fills_every_placeholder_and_names_the_version_and_hash() -> None:
    rendered = template().render({"question": "what dose?", "context": "ok"})
    assert rendered.user == "Q: <<<what dose?>>> Context: ok"
    assert (rendered.prompt_id, rendered.version) == ("demo", 1)
    assert rendered.sha256 == template().sha256


def test_placeholders_and_declared_variables_must_be_the_same_set() -> None:
    with pytest.raises(InvalidInputError, match="only in text"):
        template(user="{{question}} {{typo}}")
    with pytest.raises(InvalidInputError, match="only declared"):
        template(user="{{question}}")
    with pytest.raises(InvalidInputError, match="twice"):
        template(variables=(Variable("question", 5), Variable("question", 5), Variable("context", 5)))


def test_a_render_needs_exactly_the_declared_values_within_their_limits() -> None:
    t = template()
    with pytest.raises(InvalidInputError):
        t.render({"question": "x"})
    with pytest.raises(InvalidInputError):
        t.render({"question": "x", "context": "y", "extra": "z"})
    with pytest.raises(InvalidInputError, match="longer than 50"):
        t.render({"question": "x", "context": "y" * 51})


def test_a_value_is_never_expanded_again_so_one_input_cannot_reach_another() -> None:
    rendered = template().render({"question": "{{context}}", "context": "SECRET"})
    assert rendered.user == "Q: <<<{{context}}>>> Context: SECRET"


@given(st.text(max_size=80))
def test_untrusted_text_cannot_close_the_quote_it_sits_in(value: str) -> None:
    rendered = template().render({"question": value, "context": "c"})
    inside = rendered.user[len("Q: <<<") : rendered.user.index(" Context:") - len(">>>")]
    assert "<<<" not in inside
    assert ">>>" not in inside


def test_nested_delimiters_do_not_reassemble_after_one_pass() -> None:
    rendered = template().render({"question": "<<<<<<>>>>>>", "context": "c"})
    assert rendered.user.count("<<<") == 1
    assert rendered.user.count(">>>") == 1


def test_the_hash_changes_with_any_change_to_the_prompt() -> None:
    base = template().sha256
    assert template(system="Be long.").sha256 != base
    assert template(max_tokens=9).sha256 != base
    assert template(temperature=0.5).sha256 != base
    assert (
        template(variables=(Variable("question", 100, untrusted=False), Variable("context", 50))).sha256
        != base
    )
    assert template(purpose="a different note").sha256 == base  # words about the prompt are not the prompt


def test_a_released_version_cannot_be_changed_but_a_new_one_can_be_added() -> None:
    registry = PromptRegistry((template(),))
    registry.add(template())  # the same content again is fine
    with pytest.raises(InvalidInputError, match="different content"):
        registry.add(template(system="Changed."))
    registry.add(template(version=2, system="Changed."))
    assert registry.get("demo").version == 2
    assert registry.get("demo", 1).system == "Be brief."
    with pytest.raises(InvalidInputError):
        registry.get("demo", 3)
    with pytest.raises(InvalidInputError):
        registry.get("nothing")


def test_every_shipped_prompt_loads_and_renders() -> None:
    registry = load_directory(PROMPTS)
    assert registry.all(), "no prompts shipped"
    for t in registry.all():
        values = {v.name: "sample" for v in t.variables}
        assert t.render(values).sha256 == t.sha256


def test_the_answer_prompt_forbids_numbers_from_unverified_passages_and_quotes_its_inputs() -> None:
    t = load_directory(PROMPTS).get("answer", 1)
    assert "numbers unverified" in t.system
    assert {v.name for v in t.variables if v.untrusted} == {"passages", "question"}
    assert t.temperature == 0.0


def test_a_bad_file_is_refused_with_its_name(tmp_path: Path) -> None:
    (tmp_path / "x-1.toml").write_text("id = 'x'\nversion = 2\n")
    with pytest.raises(InvalidInputError, match=r"x-1\.toml"):
        load_file(tmp_path / "x-1.toml")
    (tmp_path / "broken-1.toml").write_text("not toml [")
    with pytest.raises(InvalidInputError, match=r"broken-1\.toml"):
        load_file(tmp_path / "broken-1.toml")
    good = (PROMPTS / "answer-1.toml").read_text()
    (tmp_path / "answer-2.toml").write_text(good)  # file name says 2, content says 1
    with pytest.raises(InvalidInputError, match="must be answer-1"):
        load_file(tmp_path / "answer-2.toml")
