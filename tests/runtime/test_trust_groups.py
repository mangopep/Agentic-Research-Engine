import pytest

from rag_engine.engine.core.errors import InvalidInputError, StorageNotConfiguredError
from rag_engine.engine.core.storage import check_trust_group


@pytest.mark.parametrize("name", ["a", "research", "team-2", "a" * 31])
def test_plain_names_are_accepted(name: str) -> None:
    assert check_trust_group(name) == name


@pytest.mark.parametrize("name", ["", "A", "2a", "-a", "a/b", "a..b", "a b", "a*", "a\n", "a" * 32])
def test_names_that_could_change_a_path_or_a_policy_are_refused(name: str) -> None:
    with pytest.raises(InvalidInputError):
        check_trust_group(name)


def test_a_missing_assignment_is_not_retried() -> None:
    assert not StorageNotConfiguredError.retryable
