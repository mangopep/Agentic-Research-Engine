"""Fail if an installed package has a license the dependency policy does not allow outright.

Policy: docs/development/dependencies.md. Reads the metadata of the locked environment, so it runs offline.
"""

import importlib.metadata
import re
import sys
from importlib.metadata import PackageMetadata

ALLOWED = frozenset({"Apache-2.0", "BSD", "BSD-2-Clause", "BSD-3-Clause", "ISC", "MIT", "MPL-2.0", "PSF-2.0"})
# Spellings used by packages that predate SPDX expressions in metadata.
ALIASES = {
    "3-Clause BSD License": "BSD-3-Clause",
    "Apache 2.0": "Apache-2.0",
    "Apache License": "Apache-2.0",
    "Apache Software License": "Apache-2.0",
    "BSD 2-Clause License": "BSD-2-Clause",
    "BSD License": "BSD",
    "MIT License": "MIT",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "PSFL": "PSF-2.0",
    "Python Software Foundation License": "PSF-2.0",
}
# {package: why it is acceptable}. Only for cases the maintainer has reviewed.
EXCEPTIONS: dict[str, str] = {
    "pillow": (
        "MIT-CMU is a permissive notice equal in effect to MIT. Optional OCR extra and tests. "
        "Reviewed 2026-12-13"
    ),
    "pypdfium2": (
        "BSD-3-Clause and Apache-2.0 for the wrapper. The wheel bundles PDFium and its libraries, all "
        "permissive (Apache, BSD, MIT, Boost, FreeType, ICU, libpng); the only GPL-family file is the GCC "
        "runtime library exception, in musl wheels only, which permits use. Optional OCR extra and tests. "
        "Reviewed 2026-12-13"
    ),
}


def declared(metadata: PackageMetadata) -> list[str]:
    """Return the declared license as alternatives of one preferred metadata source."""
    if expression := metadata.get_all("License-Expression"):
        return [str(value) for value in expression]
    classifiers = [
        value.rsplit(" :: ", 1)[1]
        for value in metadata.get_all("Classifier") or []
        if value.startswith("License :: ") and value != "License :: OSI Approved"
    ]
    if classifiers:
        return classifiers
    text = "".join(str(value) for value in metadata.get_all("License") or []).strip()
    return [text] if text else []


def is_allowed(expression: str) -> bool:
    """Accept simple SPDX expressions. Anything more complex needs review."""
    if "(" in expression and expression not in ALIASES:
        return False
    return any(
        all(ALIASES.get(term, term) in ALLOWED for term in re.split(r"\s+AND\s+", alternative))
        for alternative in re.split(r"\s+OR\s+", expression)
    )


def problem(name: str, metadata: PackageMetadata) -> str | None:
    if name in EXCEPTIONS:
        return None
    licenses = declared(metadata)
    if not licenses:
        return f"{name}: no license declared"
    # Several classifiers do not say whether they are alternatives, so all must be allowed.
    if not all(is_allowed(value) for value in licenses):
        return f"{name}: needs review, declares {'; '.join(value[:60] for value in licenses)}"
    return None


def main() -> int:
    packages = {dist.metadata["Name"]: dist.metadata for dist in importlib.metadata.distributions()}
    problems = [found for name in sorted(packages) if (found := problem(name, packages[name]))]
    for line in problems:
        print(f"license check: {line}", file=sys.stderr)
    print(f"license check: {len(packages)} packages, {len(problems)} need review")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
