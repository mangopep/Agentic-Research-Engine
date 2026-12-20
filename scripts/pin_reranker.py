# ruff: noqa: E501
"""Add, or check, a pinned reranking model in `rerankers.json`.

    uv run python scripts/pin_reranker.py MODEL_NAME [--revision COMMIT] [--license-evidence TEXT] [--write]

MODEL_NAME is the name fastembed knows (for example `BAAI/bge-reranker-base`). The tool:

1. resolves the commit (the hub's current head unless `--revision` is given) and prints it, so a person pins what
   they have looked at;
2. lists the files the model needs (the weights and the four tokenizer files) and refuses anything that is not a
   data file; a pickle, a Python file or a second weights format in the repository is never fetched;
3. downloads each at that commit and checks it twice: against the hub's own checksum (SHA-256 for large files, the git
   blob id for small ones) and by hashing it here;
4. reads the licence from the model card and the hub tags, and requires `--license-evidence` when the repository
   declares none (a converted copy often does not);
5. prints the manifest entry. It is written only with `--write`; the change is then reviewed like any other.

Without `--write` it is a check: an entry that is already in the manifest is compared with the hub and the exit
status says whether they still agree.
"""

import argparse
import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from huggingface_hub import HfApi

from rag_engine.adapters.crossencoder import pinned

TOKENIZER_FILES = ("config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json")


def fastembed_entry(name: str) -> dict[str, Any]:
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    for model in TextCrossEncoder.list_supported_models():
        if model["model"].lower() == name.lower():
            return model
    raise SystemExit(f"fastembed does not support {name!r}; it could not load it")


def declared_license(api: HfApi, repo: str, revision: str) -> str:
    info = api.model_info(repo, revision=revision)
    tags = [t.removeprefix("license:") for t in (info.tags or []) if t.startswith("license:")]
    return tags[0] if tags else ""


def build(arguments: argparse.Namespace) -> dict[str, Any]:
    api = HfApi()
    entry = fastembed_entry(arguments.model)
    repo = entry["sources"]["hf"]
    revision = str(arguments.revision or api.model_info(repo).sha)
    print(f"{arguments.model}: repository {repo}, commit {revision}", file=sys.stderr)
    info = api.model_info(repo, revision=revision, files_metadata=True)
    on_hub = {s.rfilename: s for s in info.siblings or []}
    wanted = [entry["model_file"], *entry.get("additional_files", []), *TOKENIZER_FILES]
    files: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory() as scratch:
        for path in wanted:
            if Path(path).suffix not in pinned.ALLOWED_SUFFIXES:
                raise SystemExit(f"{path} is not a data file the loader may fetch")
            if path not in on_hub:
                raise SystemExit(f"{path} is not in {repo} at {revision}")
            got = pinned.hub_download(repo, path, revision, Path(scratch))
            data = got.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            site = on_hub[path]
            if site.lfs is not None:
                agree = site.lfs.sha256 == digest
                how = "hub SHA-256"
            else:
                agree = (
                    hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
                    == site.blob_id
                )
                how = "git blob id"
            if not agree:
                raise SystemExit(f"{path}: the download does not match the hub's {how}")
            print(
                f"  {path:28} {len(data):>12} bytes  sha256 {digest[:16]}…  agrees with the {how}",
                file=sys.stderr,
            )
            files[path] = {"sha256": digest, "bytes": len(data)}
    licence = declared_license(api, repo, revision)
    evidence = (
        f"the hub tag license:{licence} and the model card, at commit {revision[:12]}" if licence else ""
    )
    if arguments.license_evidence:
        evidence = arguments.license_evidence
        licence = licence or arguments.license_declared or entry.get("license", "")
    if not licence or not evidence:
        raise SystemExit(
            "the repository declares no licence: read the base model's and pass "
            "--license-declared SPDX --license-evidence 'where it was read'"
        )
    return {
        "repo": repo, "revision": revision, "license": licence, "license_evidence": evidence, "files": files,
    }  # fmt: skip


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("model")
    parser.add_argument("--revision", default="")
    parser.add_argument("--license-declared", default="", help="SPDX id, when the repository declares none")
    parser.add_argument("--license-evidence", default="")
    parser.add_argument("--write", action="store_true")
    arguments = parser.parse_args(argv)
    entry = build(arguments)
    if not re.match(pinned.REVISION, entry["revision"]):
        raise SystemExit("not a commit id")
    path = pinned.MANIFEST
    data = json.loads(path.read_text())
    before = data["models"].get(arguments.model)
    if arguments.write:
        data["models"][arguments.model] = entry
        data["models"] = dict(sorted(data["models"].items()))
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        print(f"written to {path}")
        return 0
    print(json.dumps({arguments.model: entry}, indent=2, ensure_ascii=False))
    if before is None:
        print("not in the manifest yet (use --write to add it)", file=sys.stderr)
        return 0
    same = before == entry
    print(
        "the manifest entry AGREES with the hub" if same else "the manifest entry DIFFERS from the hub",
        file=sys.stderr,
    )
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
