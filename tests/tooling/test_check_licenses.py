from email.message import Message
from importlib.metadata import PackageMetadata
from typing import cast

import pytest

import check_licenses


def metadata(expression: str = "", classifiers: tuple[str, ...] = (), text: str = "") -> PackageMetadata:
    message = Message()
    if expression:
        message["License-Expression"] = expression
    for classifier in classifiers:
        message["Classifier"] = f"License :: OSI Approved :: {classifier}"
    if text:
        message["License"] = text
    return cast("PackageMetadata", message)  # the parsed form importlib.metadata returns


@pytest.mark.parametrize(
    "found",
    [
        metadata("MIT"),
        metadata("Apache-2.0 OR BSD-2-Clause"),
        metadata("GPL-3.0-only OR MIT"),
        metadata(classifiers=("Mozilla Public License 2.0 (MPL 2.0)",)),
        metadata(text="PSFL"),
    ],
)
def test_allowed_license(found: PackageMetadata) -> None:
    assert check_licenses.problem("pkg", found) is None


@pytest.mark.parametrize(
    "found",
    [
        metadata(),
        metadata("GPL-3.0-only"),
        metadata("AGPL-3.0-or-later"),
        metadata("SSPL-1.0"),
        metadata("LGPL-3.0-only"),
        metadata("MIT AND GPL-2.0-only"),
        metadata("(MIT OR Apache-2.0) AND GPL-2.0-only"),
        metadata(classifiers=("MIT License", "GNU General Public License v3 (GPLv3)")),
        metadata(text="Proprietary"),
    ],
)
def test_license_needing_review(found: PackageMetadata) -> None:
    assert check_licenses.problem("pkg", found) is not None


def test_reviewed_exception_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(check_licenses.EXCEPTIONS, "pkg", "reviewed")
    assert check_licenses.problem("pkg", metadata("LGPL-3.0-only")) is None
