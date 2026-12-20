"""The demo starts services by name: Compose itself must find every one with the profiles the demo passes.

Found when the pipeline moved to the `models` profile: CI does not run the demo, and the demo, with only the
`app` profile, could not have found the service. This asks Compose which services the demo's profiles enable.
Needs the Docker CLI (not a running daemon), so it runs with the stack tests.
"""

import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.stack
ROOT = Path(__file__).resolve().parents[2]


def compose_services(*profiles: str) -> set[str]:
    command = ["docker", "compose", *[f"--profile={p}" for p in profiles], "config", "--services"]
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=True, timeout=120)
    return set(done.stdout.split())


def test_every_service_the_demo_names_is_enabled_by_a_profile_it_passes() -> None:
    script = (ROOT / "scripts" / "demo.py").read_text()
    passed = re.findall(r'"--profile=(\w+)"', script)
    assert passed, "the demo passes no profile"
    everything = compose_services(*(p for p in ("app", "models", "maintenance", "airflow", "observability")))
    named = {n for n in re.findall(r'"([a-z][a-z-]*)"', script) if n in everything}
    assert {"api", "pipeline", "postgres"} <= named  # the check is looking at the right words
    enabled = compose_services(*passed, "maintenance")  # the demo also runs maintenance commands by name
    assert sorted(named - enabled) == []
