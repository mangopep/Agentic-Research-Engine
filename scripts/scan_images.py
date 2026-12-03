"""Scan the third-party images the Compose file refers to, failing on new fixable findings.

Findings listed in deploy/accepted/<image>.yaml are allowed until their expiry date.
"""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGE = re.compile(r"^\s*image:\s*(\S+@sha256:[0-9a-f]{64})\s*$", re.MULTILINE)


def pinned_images(compose: str) -> list[str]:
    return IMAGE.findall(compose)


def command(image: str, platform: str, root: Path = ROOT) -> list[str]:
    name = image.split("@")[0].split(":")[0].rsplit("/", 1)[-1]
    accepted = root / "deploy" / "accepted" / f"{name}.yaml"
    options = ["--ignorefile", str(accepted)] if accepted.is_file() else []
    return [
        str(root / ".tools" / "trivy"),
        "image",
        "--image-src=remote",
        f"--platform={platform}",
        "--scanners=vuln",
        "--severity=HIGH,CRITICAL",
        "--ignore-unfixed",
        "--exit-code=1",
        *options,
        image,
    ]


def main(argv: list[str]) -> int:
    platform = argv[0] if argv else "linux/amd64"
    images = pinned_images((ROOT / "compose.yaml").read_text())
    if not images:
        raise SystemExit("no pinned images found in compose.yaml")
    failed = []
    for image in images:
        print(f"scanning {image.split('@')[0]} ({platform})", flush=True)
        if subprocess.run(command(image, platform), check=False).returncode:
            failed.append(image.split("@")[0])
    if failed:
        print(f"findings that need action: {', '.join(failed)}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
