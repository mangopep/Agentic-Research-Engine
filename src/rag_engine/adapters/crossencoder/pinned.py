"""Reranking models that are pinned: one commit of one repository, every file checked, nothing else loaded.

A model is not "whatever the hub serves today". `rerankers.json` names, for each model the application may
use, the repository, the **commit** (a 40-character id, which the hub can never change), the licence and where
it was read, and every file with its size and SHA-256. A model that is not in the file is refused, so adding
one is a reviewed change to that file (made with `scripts/pin_reranker.py`), never a setting somebody types.

* Only data files are fetched: `.onnx`, `.json`, `.txt`. A pickle (`pytorch_model.bin`), a Python file or
  anything else in the repository is never downloaded, and a file the manifest does not list is never read.
* Each file is downloaded at the pinned commit, checked against its size and SHA-256 before it is used, and
  moved into place only when it matches. A file that does not match is deleted and the model is refused.
* Once the files are present and match, loading needs no network at all (`HF_HUB_OFFLINE=1` is enough).
* The loader gets a directory, never a name to download, and no code from the repository is run: the tokenizer
  is a JSON file, the weights an ONNX graph for onnxruntime, which refuses operators it does not know.
"""

import hashlib
import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from rag_engine.engine.core.errors import DependencyFailedError

MANIFEST = Path(__file__).with_name("rerankers.json")
ALLOWED_SUFFIXES = frozenset({".onnx", ".json", ".txt"})
REVISION = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
CHUNK = 1024 * 1024

Download = Callable[[str, str, str, Path], Path]  # repository, file, commit, folder to put it in -> the file


@dataclass(frozen=True)
class PinnedFile:
    path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class PinnedModel:
    name: str
    repo: str
    revision: str
    license: str
    license_evidence: str
    files: tuple[PinnedFile, ...]

    @property
    def folder(self) -> str:
        return f"{self.repo.replace('/', '--')}@{self.revision}"


@cache
def manifest() -> dict[str, PinnedModel]:
    """The models that may be loaded, checked for shape: a bad manifest stops the application at start."""
    raw = json.loads(MANIFEST.read_text())
    models: dict[str, PinnedModel] = {}
    for name, entry in raw["models"].items():
        files = tuple(PinnedFile(p, f["sha256"], int(f["bytes"])) for p, f in entry["files"].items())
        model = PinnedModel(
            name, entry["repo"], entry["revision"], entry["license"], entry["license_evidence"], files
        )
        problems = problems_with(model)
        if problems:
            raise DependencyFailedError(f"rerankers.json entry {name!r} is not usable: {'; '.join(problems)}")
        models[name] = model
    return models


def problems_with(model: PinnedModel) -> list[str]:
    found = []
    if not REVISION.match(model.revision):
        found.append("the revision is not a 40-character commit id")
    if not model.license or not model.license_evidence:
        found.append("the licence and where it was read must both be recorded")
    if not any(f.path.endswith(".onnx") for f in model.files):
        found.append("no model file")
    for f in model.files:
        if (
            Path(f.path).suffix not in ALLOWED_SUFFIXES
            or f.path.startswith(("/", ".."))
            or ".." in f.path.split("/")
        ):
            found.append(f"{f.path} is not an allowed data file")
        if not DIGEST.match(f.sha256) or f.size <= 0:
            found.append(f"{f.path} has no valid size and SHA-256")
    return found


def known_models() -> list[str]:
    return sorted(manifest())


def digest_of(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(CHUNK):
            sha.update(block)
    return sha.hexdigest()


def intact(path: Path, file: PinnedFile) -> bool:
    return path.is_file() and path.stat().st_size == file.size and digest_of(path) == file.sha256


def hub_download(repo: str, filename: str, revision: str, folder: Path) -> Path:
    """Fetch one file at one commit. The commit is the only thing that selects what comes back."""
    from huggingface_hub import hf_hub_download

    return Path(hf_hub_download(repo_id=repo, filename=filename, revision=revision, local_dir=folder))


def ensure(name: str, cache_dir: str | os.PathLike[str] | None, download: Download = hub_download) -> Path:
    """The folder holding a verified copy of the model, fetching and checking what is missing."""
    models = manifest()
    if name not in models:
        raise DependencyFailedError(
            f"{name!r} is not a pinned reranking model (known: {', '.join(known_models())}); "
            "add it to rerankers.json after review with scripts/pin_reranker.py"
        )
    model = models[name]
    root = Path(cache_dir) if cache_dir else Path.home() / ".cache" / "rag-engine" / "rerankers"
    target = root / "pinned" / model.folder
    offline = os.environ.get("HF_HUB_OFFLINE", "").upper() in {"1", "TRUE", "YES", "ON"}
    for file in model.files:
        place = target / file.path
        if intact(place, file):
            continue
        if offline:
            raise DependencyFailedError(f"{name}: {file.path} is missing or damaged and the network is off")
        place.unlink(missing_ok=True)
        staging = target.with_name(target.name + ".partial")
        try:
            fetched = download(model.repo, file.path, model.revision, staging)
            if not intact(fetched, file):
                raise DependencyFailedError(
                    f"{name}: {file.path} does not match the pinned size and SHA-256; it was not used"
                )
            place.parent.mkdir(parents=True, exist_ok=True)
            fetched.replace(place)
        except DependencyFailedError:
            raise
        except Exception as error:
            raise DependencyFailedError(f"{name}: {file.path} could not be fetched: {error}") from error
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return target
