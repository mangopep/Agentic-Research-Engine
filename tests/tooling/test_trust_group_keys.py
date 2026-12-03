from pathlib import Path

import pytest

import trust_groups
from local_secrets import ROLES, create


def test_adding_a_group_creates_a_key_per_role_once(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    create(directory)
    assert trust_groups.add(directory, "red")
    keys = {role: (directory / "groups" / role / "red").read_text() for role in ROLES}
    assert len(set(keys.values())) == len(ROLES)
    assert not trust_groups.add(directory, "red")
    assert {role: (directory / "groups" / role / "red").read_text() for role in ROLES} == keys
    (directory / "groups" / "ro" / "red").unlink()
    with pytest.raises(trust_groups.ProvisioningError):
        trust_groups.add(directory, "red")


def test_a_bad_name_creates_nothing(tmp_path: Path) -> None:
    assert trust_groups.main(["add", "../x"], tmp_path / "secrets") == 1
    assert not (tmp_path / "x").exists()
