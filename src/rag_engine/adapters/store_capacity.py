"""How full the object store is, read from the store's own metrics.

The store reports a failed write for lack of room exactly as it reports any internal error, so the
only reliable evidence is its volume count against its volume limit. The metrics address is on the
private storage network and carries no object names or credentials.
"""

import asyncio
import re
import urllib.request

from rag_engine.engine.core.storage import Capacity

_SERIES = re.compile(r"^(?P<name>SeaweedFS_[A-Za-z_]+)(?P<labels>\{[^}]*\})?\s+(?P<value>\S+)$")


def parse(text: str) -> Capacity | None:
    """Read the three series; None if the text is not the store's metrics."""
    volumes = maximum = failures = 0
    seen = False
    for line in text.splitlines():
        match = _SERIES.match(line)
        if not match:
            continue
        name, labels, value = match["name"], match["labels"] or "", match["value"]
        try:
            number = int(float(value))
        except ValueError:
            continue
        if name == "SeaweedFS_volumeServer_max_volumes":
            maximum, seen = maximum + number, True
        elif name == "SeaweedFS_volumeServer_volumes" and 'type="volume"' in labels:
            volumes += number
        elif name == "SeaweedFS_master_volume_creation_total" and 'result="failure"' in labels:
            failures += number
    return Capacity(volumes, maximum, failures) if seen else None


def _fetch(url: str, timeout: float) -> str:
    if not url.startswith(("http://", "https://")):
        raise ValueError("the capacity address must be http or https")
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310  scheme checked above
        return str(response.read(4_000_000).decode("utf-8", "replace"))


async def read_capacity(url: str, seconds: float = 2.0) -> Capacity | None:
    """The store's capacity, or None if its metrics cannot be read. Never raises."""
    try:
        return parse(await asyncio.to_thread(_fetch, url, seconds))
    except (OSError, ValueError):
        return None
