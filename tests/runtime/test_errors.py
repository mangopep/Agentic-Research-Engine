import json

import pytest

from rag_engine.apps import problems
from rag_engine.apps.logs import Redactor
from rag_engine.engine.core import errors
from rag_engine.engine.core.context import request_context

KINDS = errors.EngineError.__subclasses__()


def test_every_core_error_has_a_status_and_a_unique_code() -> None:
    core = [kind for kind in KINDS if kind.__module__ == errors.__name__]
    assert set(core) == set(problems.STATUS)
    assert len({kind.code for kind in core}) == len(core)


@pytest.mark.parametrize(("kind", "status"), problems.STATUS.items(), ids=lambda value: str(value))
def test_error_serialises_to_problem_details(kind: type[errors.EngineError], status: int) -> None:
    returned, body = problems.problem_details(kind("something specific"))
    assert returned == body["status"] == status
    assert body["type"] == f"urn:rag-engine:error:{kind.code}"
    assert (body["title"], body["detail"], body["retryable"]) == (
        kind.title,
        "something specific",
        kind.retryable,
    )
    assert json.loads(json.dumps(body)) == body


@pytest.mark.parametrize("error", [RuntimeError("db password is hunter2"), errors.EngineError("hunter2")])
def test_unexpected_error_reveals_nothing(error: Exception) -> None:
    status, body = problems.problem_details(error)
    assert status == 500
    assert "hunter2" not in json.dumps(body)
    assert body["detail"] == "Internal error"


def test_subclass_inherits_the_status_of_its_parent() -> None:
    class MissingDocumentError(errors.NotFoundError):
        pass

    assert problems.problem_details(MissingDocumentError())[0] == 404


def test_optional_members_and_request_id() -> None:
    with request_context("req-9"):
        _, invalid = problems.problem_details(
            errors.InvalidInputError(errors=[errors.FieldError("query", "is required")])
        )
        _, busy = problems.problem_details(errors.OverloadedError(retry_after_seconds=5))
    assert invalid["errors"] == [{"field": "query", "message": "is required"}]
    assert (invalid["request_id"], invalid["instance"]) == ("req-9", "urn:rag-engine:request:req-9")
    assert busy["retry_after_seconds"] == 5
    assert "request_id" not in problems.problem_details(errors.NotFoundError())[1]


def test_known_secret_is_removed_from_client_messages() -> None:
    secret = "synthetic-value-0123456789abcdef"  # noqa: S105
    error = errors.InvalidInputError(f"bad {secret}", [errors.FieldError("f", f"got password={secret}")])
    _, body = problems.problem_details(error, Redactor([secret]))
    assert secret not in json.dumps(body)
