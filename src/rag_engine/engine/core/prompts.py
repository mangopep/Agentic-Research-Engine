"""Prompt templates: an identity, a version, typed variables and a render that cannot be fooled by its inputs.

A prompt is code that a model runs, so it is versioned like code:

* `id@version` names one text for ever. `sha256` is the hash of the whole template (both messages, the
  variables and the settings), so changing a prompt without changing its version is detected, not trusted;
* the placeholders in the text and the declared variables must be the same set, checked when the template is
  loaded, so a typo cannot reach a model as the literal `{{questoin}}`;
* rendering is one pass: a value that itself contains `{{name}}` is not expanded, so content from a paper
  cannot reach another variable;
* a variable marked `untrusted` holds text from outside (a paper's passage, the user's question). It is length
  limited, and any of the template's own delimiters inside it are neutralised, so quoted material cannot close
  the quote it sits in and carry on as if it were instructions.

None of this makes a model obey. It makes sure the text that was sent is the text that was reviewed, and that
the answer can say which one that was.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

from rag_engine.engine.core.errors import InvalidInputError

PLACEHOLDER = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")
ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
VERSION_PATTERN = re.compile(r"^[1-9][0-9]{0,3}$")
DELIMITER = "<<<"  # the template wraps untrusted text in <<< >>>; the pair is removed from the text itself
DELIMITER_END = ">>>"


@dataclass(frozen=True)
class Variable:
    name: str
    max_chars: int
    untrusted: bool = False


@dataclass(frozen=True)
class Rendered:
    prompt_id: str
    version: int
    sha256: str
    system: str
    user: str


@dataclass(frozen=True)
class PromptTemplate:
    id: str
    version: int
    purpose: str
    system: str
    user: str
    variables: tuple[Variable, ...]
    max_tokens: int = 512
    temperature: float = 0.0
    notes: str = ""

    def __post_init__(self) -> None:
        if not ID_PATTERN.match(self.id):
            raise InvalidInputError(f"prompt id {self.id!r} must be lower-case words joined by hyphens")
        if self.version < 1:
            raise InvalidInputError("a prompt version starts at 1")
        declared = [v.name for v in self.variables]
        if len(set(declared)) != len(declared):
            raise InvalidInputError(f"{self.ref}: a variable is declared twice")
        used = set(PLACEHOLDER.findall(self.system)) | set(PLACEHOLDER.findall(self.user))
        if used != set(declared):
            raise InvalidInputError(
                f"{self.ref}: placeholders and declared variables differ "
                f"(only in text: {sorted(used - set(declared))}; "
                f"only declared: {sorted(set(declared) - used)})"
            )
        if any(v.max_chars < 1 for v in self.variables):
            raise InvalidInputError(f"{self.ref}: a variable needs a positive length limit")

    @property
    def ref(self) -> str:
        return f"{self.id}@{self.version}"

    @property
    def sha256(self) -> str:
        body = {
            "id": self.id, "version": self.version, "system": self.system, "user": self.user,
            "variables": [[v.name, v.max_chars, v.untrusted] for v in self.variables],
            "max_tokens": self.max_tokens, "temperature": self.temperature,
        }  # fmt: skip
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def render(self, values: Mapping[str, str]) -> Rendered:
        declared = {v.name: v for v in self.variables}
        if set(values) != set(declared):
            raise InvalidInputError(f"{self.ref}: expected {sorted(declared)}, got {sorted(values)}")
        safe: dict[str, str] = {}
        for name, value in values.items():
            variable = declared[name]
            if not isinstance(value, str):
                raise InvalidInputError(f"{self.ref}: {name} must be text")
            if len(value) > variable.max_chars:
                raise InvalidInputError(f"{self.ref}: {name} is longer than {variable.max_chars} characters")
            safe[name] = _neutralise(value) if variable.untrusted else value

        def fill(text: str) -> str:
            return PLACEHOLDER.sub(lambda match: safe[match.group(1)], text)

        return Rendered(self.id, self.version, self.sha256, fill(self.system), fill(self.user))


def _neutralise(text: str) -> str:
    """The template's delimiters cannot appear inside the text they enclose. Repeated until stable, so
    `<<<<<<` cannot leave a `<<<` behind after one removal."""
    previous = None
    while previous != text:
        previous = text
        text = text.replace(DELIMITER, "\u2039" * 3).replace(DELIMITER_END, "\u203a" * 3)
    return text


def neutralise(text: str) -> str:
    return _neutralise(text)


class PromptRegistry:
    """The prompts a process knows, by id and version. A version is immutable: registering the same
    `id@version` with different content is an error, not an update."""

    def __init__(self, templates: tuple[PromptTemplate, ...] = ()) -> None:
        self._by_ref: dict[str, PromptTemplate] = {}
        for template in templates:
            self.add(template)

    def add(self, template: PromptTemplate) -> None:
        known = self._by_ref.get(template.ref)
        if known is not None and known.sha256 != template.sha256:
            raise InvalidInputError(f"{template.ref} is already registered with different content")
        self._by_ref[template.ref] = template

    def get(self, prompt_id: str, version: int | None = None) -> PromptTemplate:
        """The given version, or the highest one."""
        versions = sorted(t.version for t in self._by_ref.values() if t.id == prompt_id)
        if not versions:
            raise InvalidInputError(f"there is no prompt called {prompt_id}")
        chosen = version if version is not None else versions[-1]
        if f"{prompt_id}@{chosen}" not in self._by_ref:
            raise InvalidInputError(f"prompt {prompt_id} has no version {chosen}")
        return self._by_ref[f"{prompt_id}@{chosen}"]

    def all(self) -> list[PromptTemplate]:
        return sorted(self._by_ref.values(), key=lambda t: (t.id, t.version))
