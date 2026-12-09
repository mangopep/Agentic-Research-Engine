"""The memory profile reports safe, useful write refusal categories."""

from botocore.exceptions import ClientError

from memory_trend_storage import write_refusal_category
from rag_engine.engine.core.errors import DependencyUnavailableError


def test_write_refusal_category_reports_engine_error_without_a_cause() -> None:
    error = DependencyUnavailableError("safe detail")

    assert write_refusal_category(error) == "dependency-unavailable:no-cause"


def test_write_refusal_category_reports_s3_code_without_leaking_message() -> None:
    cause = ClientError(
        {
            "Error": {"Code": "SlowDown", "Message": "sensitive server detail"},
            "ResponseMetadata": {"HTTPStatusCode": 503},
        },
        "PutObject",
    )
    error = DependencyUnavailableError("safe detail")
    error.__cause__ = cause

    category = write_refusal_category(error)

    assert category == "dependency-unavailable:ClientError:SlowDown"
    assert "sensitive" not in category
