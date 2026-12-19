"""Check that a running Langfuse really received the application's model calls (not just that we sent them).

    uv run python scripts/verify_langfuse.py URL PUBLIC_KEY SECRET_KEY TRACE_ID

Reads the trace back through Langfuse's own API and prints what is stored: the generation, its model, token
counts, latency and level, and confirms no prompt or passage text was sent (only ids, counts and timings).
Exit 0 when the trace and a generation are there and nothing looks like text from a question or a paper.
"""

import json
import sys
import time
import urllib.request
from base64 import b64encode


def get(base: str, path: str, auth: str) -> dict[str, object]:
    request = urllib.request.Request(f"{base}{path}", headers={"Authorization": f"Basic {auth}"})  # noqa: S310
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
        return dict(json.load(response))


def main(base: str, public: str, secret: str, trace_id: str) -> int:
    auth = b64encode(f"{public}:{secret}".encode()).decode()
    trace: dict[str, object] = {}
    for _ in range(30):  # ingestion is asynchronous inside Langfuse
        try:
            trace = get(base, f"/api/public/traces/{trace_id}", auth)
            if trace.get("observations"):
                break
        except OSError:
            pass
        time.sleep(2)
    observations = trace.get("observations") or []
    if not observations or not isinstance(observations, list):
        print("no generation found for", trace_id)
        return 1
    for o in observations:
        usage = o.get("usage") or {}
        print(
            {k: o.get(k) for k in ("name", "type", "model", "level", "startTime", "endTime")}, "usage:", usage
        )
        print("  metadata:", o.get("metadata"))
    blob = json.dumps(trace)
    leaked = [w for w in ("Passages (quoted material)", "<<<", "Question (quoted material)") if w in blob]
    print("prompt text found in Langfuse:", leaked or "none")
    return 0 if not leaked else 2


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:5]))
