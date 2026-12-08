"""Reports what a source adapter does as metrics, under the source's name."""

from rag_engine.apps.telemetry import Telemetry


class SourceObserver:
    """Implements the adapters' `Observer` for one source."""

    def __init__(self, source: str, telemetry: Telemetry) -> None:
        self._source = source
        self._telemetry = telemetry

    def request(self, kind: str, status_class: str, seconds: float) -> None:
        self._telemetry.source_request(self._source, kind, status_class, seconds)

    def retry(self, kind: str, reason: str) -> None:
        self._telemetry.source_retry(self._source, kind, reason)

    def rate_limited(self, kind: str) -> None:
        self._telemetry.source_rate_limited(self._source, kind)

    def discovery(self, outcome: str, seconds: float, yielded: int, duplicates: int, rejected: int) -> None:
        self._telemetry.source_discovery(self._source, outcome, seconds, yielded, duplicates, rejected)

    def download(self, outcome: str, seconds: float, size: int) -> None:
        self._telemetry.source_download(self._source, outcome, seconds, size)
