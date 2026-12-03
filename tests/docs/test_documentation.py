"""Checks the strict site build does not cover: Markdown outside docs/ and implementation status."""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "https://github.com/mangopep/Agentic-Research-Engine/"
DESIGN_PAGES = [
    path
    for folder in ("architecture", "design", "production", "development", "reference")
    for path in sorted((ROOT / "docs" / folder).glob("*.md"))
]


def markdown_files() -> list[Path]:
    command = ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.md"]
    listed = subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True).stdout
    return [ROOT / name for name in listed.splitlines() if (ROOT / name).is_file()]


def prose(path: Path) -> str:
    return re.sub(r"^```.*?^```", "", path.read_text(), flags=re.M | re.S)


def anchors(path: Path) -> set[str]:
    headings = re.findall(r"^#{1,6} (.+)$", prose(path), re.M)
    return {re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-") for heading in headings}


def broken_links(source: Path, text: str) -> list[str]:
    broken = []
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if target.startswith(REPOSITORY):
            match = re.match(r"(?:blob|tree)/main/([^#?]+)", target.removeprefix(REPOSITORY))
            if match and not (ROOT / match.group(1)).exists():
                broken.append(target)
        elif not re.match(r"[a-z]+:", target):
            path, _, anchor = target.partition("#")
            found = (source.parent / path).resolve() if path else source
            if not found.exists() or (anchor and found.suffix == ".md" and anchor not in anchors(found)):
                broken.append(target)
    return broken


@pytest.mark.parametrize("path", markdown_files(), ids=lambda path: str(path.relative_to(ROOT)))
def test_links_resolve(path: Path) -> None:
    assert broken_links(path, prose(path)) == []


@pytest.mark.parametrize(
    "link",
    ["nope.md", "#nope", "../README.md#nope", f"{REPOSITORY}blob/main/nope.md"],
)
def test_broken_link_is_reported(link: str) -> None:
    assert broken_links(ROOT / "docs" / "index.md", f"[x]({link})") == [link]


@pytest.mark.parametrize("path", DESIGN_PAGES, ids=lambda path: str(path.relative_to(ROOT)))
def test_page_declares_implementation_status(path: Path) -> None:
    assert re.search(
        r'^!!! \w+ "Status: (implemented|partly implemented|target design)"$', path.read_text(), re.M
    )


@pytest.mark.parametrize("path", sorted((ROOT / "docs" / "adr").glob("0*.md")), ids=lambda path: path.name)
def test_decision_record_separates_decision_from_implementation(path: Path) -> None:
    text = path.read_text()
    assert re.search(r"^\*\*Status:\*\* (Accepted|Proposed)$", text, re.M)
    assert re.search(r"^\*\*Implementation:\*\* \S", text, re.M)


def test_site_loads_no_third_party_script() -> None:
    config = (ROOT / "mkdocs.yml").read_text()
    block = re.search(r"^extra_javascript:\n((?:  - .+\n)+)", config, re.M)
    assert block
    assert "://" not in block.group(1)
