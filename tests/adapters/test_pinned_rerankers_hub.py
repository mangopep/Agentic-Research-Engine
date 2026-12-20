"""The pinned manifest against the real hub: the commit exists, every file is what the manifest says.

Reads metadata only (no model is downloaded). Run with `make test-network`.
"""

import pytest

from rag_engine.adapters.crossencoder import pinned

pytestmark = pytest.mark.network


@pytest.mark.parametrize("name", pinned.known_models())
def test_the_pinned_commit_and_files_are_what_the_hub_has(name: str) -> None:
    from huggingface_hub import HfApi

    model = pinned.manifest()[name]
    info = HfApi().model_info(model.repo, revision=model.revision, files_metadata=True)
    assert info.sha == model.revision, "the hub resolves the pinned commit to itself"
    on_hub = {s.rfilename: s for s in info.siblings or []}
    for file in model.files:
        site = on_hub[file.path]
        assert site.size == file.size, file.path
        if site.lfs is not None:  # large files: the hub publishes their SHA-256
            assert site.lfs.sha256 == file.sha256, file.path
    declared = [t.removeprefix("license:") for t in (info.tags or []) if t.startswith("license:")]
    if declared:
        assert model.license in declared, "the manifest's licence differs from the model's tag"
