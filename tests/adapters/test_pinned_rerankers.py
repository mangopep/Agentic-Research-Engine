"""Reranking models are pinned: a commit, every file hashed, only data files, nothing run from the repository.

The downloads are faked here (the hub is not reached); `test_manifest_matches_the_hub` in the network tests
checks the same manifest against the real hub.
"""

import hashlib
import json
from pathlib import Path

import pytest

from rag_engine.adapters.crossencoder import pinned
from rag_engine.engine.core.errors import DependencyFailedError

GOOD = b"onnx weights " * 100
FILES = {"onnx/model.onnx": GOOD, "tokenizer.json": b'{"a": 1}', "config.json": b"{}"}


def entry(**changes: object) -> pinned.PinnedModel:
    fields: dict[str, object] = {
        "name": "t/m", "repo": "t/m", "revision": "a" * 40, "license": "mit", "license_evidence": "the card",
        "files": tuple(pinned.PinnedFile(p, hashlib.sha256(b).hexdigest(), len(b)) for p, b in FILES.items()),
    }  # fmt: skip
    return pinned.PinnedModel(**{**fields, **changes})  # type: ignore[arg-type]


@pytest.fixture
def fake_manifest(monkeypatch: pytest.MonkeyPatch) -> pinned.PinnedModel:
    model = entry()
    monkeypatch.setattr(pinned, "manifest", lambda: {model.name: model})
    return model


def fetcher(contents: dict[str, bytes], calls: list[tuple[str, str, str]] | None = None):  # type: ignore[no-untyped-def]
    def download(repo: str, filename: str, revision: str, folder: Path) -> Path:
        if calls is not None:
            calls.append((repo, filename, revision))
        target = folder / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents[filename])
        return target

    return download


def test_the_real_manifest_is_well_formed_and_every_model_is_one_fastembed_can_load() -> None:
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    supported = {m["model"] for m in TextCrossEncoder.list_supported_models()}
    models = pinned.manifest()
    assert models, "no pinned model"
    for name, model in models.items():
        assert name in supported
        assert pinned.problems_with(model) == []
        assert not any(f.path.endswith((".bin", ".pt", ".pkl", ".py", ".safetensors")) for f in model.files)
        assert model.revision != "main"


def test_a_model_is_fetched_at_its_commit_and_only_the_listed_files(
    tmp_path: Path, fake_manifest: pinned.PinnedModel
) -> None:
    calls: list[tuple[str, str, str]] = []
    folder = pinned.ensure("t/m", tmp_path, fetcher(FILES, calls))
    assert sorted(c[1] for c in calls) == sorted(FILES)
    assert {c[2] for c in calls} == {"a" * 40}, "every file is asked for at the pinned commit, never a branch"
    assert (folder / "onnx" / "model.onnx").read_bytes() == GOOD
    assert not list(tmp_path.glob("pinned/*.partial")), "no half-written folder is left behind"


def test_a_second_start_needs_no_network_and_a_damaged_file_is_fetched_again(
    tmp_path: Path, fake_manifest: pinned.PinnedModel
) -> None:
    folder = pinned.ensure("t/m", tmp_path, fetcher(FILES))

    def refuse(*a: object) -> Path:
        raise AssertionError("the network was used for files that are already right")

    assert pinned.ensure("t/m", tmp_path, refuse) == folder
    (folder / "tokenizer.json").write_bytes(b'{"a": 2}')  # same size, different content
    calls: list[tuple[str, str, str]] = []
    pinned.ensure("t/m", tmp_path, fetcher(FILES, calls))
    assert [c[1] for c in calls] == ["tokenizer.json"]
    assert (folder / "tokenizer.json").read_bytes() == FILES["tokenizer.json"]


def test_a_file_that_does_not_match_its_hash_is_never_used(
    tmp_path: Path, fake_manifest: pinned.PinnedModel
) -> None:
    tampered = {**FILES, "onnx/model.onnx": GOOD[:-1] + b"X"}  # a swapped upstream file of the same size
    with pytest.raises(DependencyFailedError, match="does not match the pinned size and SHA-256"):
        pinned.ensure("t/m", tmp_path, fetcher(tampered))
    assert not (tmp_path / "pinned" / fake_manifest.folder / "onnx" / "model.onnx").exists()


def test_with_the_network_off_a_missing_file_is_an_error_not_a_download(
    tmp_path: Path, fake_manifest: pinned.PinnedModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")

    def refuse(*a: object) -> Path:
        raise AssertionError("downloaded while offline")

    with pytest.raises(DependencyFailedError, match="network is off"):
        pinned.ensure("t/m", tmp_path, refuse)


def test_a_model_that_is_not_in_the_manifest_is_refused_before_anything_is_fetched(tmp_path: Path) -> None:
    def refuse(*a: object) -> Path:
        raise AssertionError("fetched an unpinned model")

    with pytest.raises(DependencyFailedError, match="not a pinned reranking model"):
        pinned.ensure(
            "BAAI/bge-reranker-v2-m3", tmp_path, refuse
        )  # real, supported by fastembed, not reviewed


@pytest.mark.parametrize(
    ("changes", "fragment"),
    [
        ({"revision": "main"}, "40-character commit"),
        ({"revision": "a" * 39}, "40-character commit"),
        ({"license": ""}, "licence"),
        ({"license_evidence": ""}, "licence"),
        ({"files": (pinned.PinnedFile("pytorch_model.bin", "a" * 64, 5),)}, "not an allowed data file"),
        (
            {
                "files": (
                    pinned.PinnedFile("onnx/model.onnx", "a" * 64, 5),
                    pinned.PinnedFile("../x.json", "a" * 64, 5),
                )
            },
            "not an allowed",
        ),
        (
            {
                "files": (
                    pinned.PinnedFile("model.py", "a" * 64, 5),
                    pinned.PinnedFile("onnx/model.onnx", "a" * 64, 5),
                )
            },
            "not an allowed",
        ),
        ({"files": (pinned.PinnedFile("onnx/model.onnx", "nothex", 5),)}, "SHA-256"),
    ],
)
def test_an_entry_that_is_not_pinned_properly_is_refused(changes: dict[str, object], fragment: str) -> None:
    assert any(fragment in p for p in pinned.problems_with(entry(**changes)))


def test_no_code_path_turns_on_remote_code_or_loads_a_pickle() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "rag_engine"
    for path in root.rglob("*.py"):
        text = path.read_text()
        assert "trust_remote_code" not in text, path
        assert "register_custom_ops_library" not in text, path
        assert "pickle.load" not in text, path
        assert "torch.load" not in text, path


def test_the_manifest_json_is_the_one_the_loader_reads() -> None:
    raw = json.loads(pinned.MANIFEST.read_text())
    assert set(raw["models"]) == set(pinned.known_models())
