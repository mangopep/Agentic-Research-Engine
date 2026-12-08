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
    assert trust_groups.main(["add", "../x", "--actor", "me"], tmp_path / "secrets") == 1
    assert not (tmp_path / "x").exists()


def test_rotating_replaces_only_the_named_role_and_needs_an_existing_group(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    create(directory)
    with pytest.raises(trust_groups.ProvisioningError):
        trust_groups.rotate(directory, "red")
    trust_groups.add(directory, "red")
    before = {role: (directory / "groups" / role / "red").read_text() for role in ROLES}
    trust_groups.rotate(directory, "red", ("maint",))
    after = {role: (directory / "groups" / role / "red").read_text() for role in ROLES}
    assert after["maint"] != before["maint"]
    assert (after["rw"], after["ro"]) == (before["rw"], before["ro"])
    assert not list((directory / "groups" / "maint").glob(".*"))  # no temporary file is left
    assert (directory / "groups" / "maint" / "red").stat().st_mode & 0o777 == 0o644


def test_revoking_deletes_every_key_and_nothing_else(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    create(directory)
    trust_groups.add(directory, "red")
    trust_groups.add(directory, "blue")
    assert trust_groups.revoke(directory, "red") == len(ROLES)
    assert trust_groups.revoke(directory, "red") == 0
    assert all((directory / "groups" / role / "blue").exists() for role in ROLES)
    assert not any((directory / "groups" / role / "red").exists() for role in ROLES)


def test_a_change_is_refused_when_it_cannot_be_recorded(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    create(directory)
    # Nothing listens on this port, so the record fails and no key may be created.
    assert trust_groups.main(["add", "red", "--actor", "me", "--database-port", "1"], directory) == 1
    assert not any((directory / "groups" / role / "red").exists() for role in ROLES)
