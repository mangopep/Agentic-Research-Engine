"""The alert rules, run against promtool's unit tests with the real rules file.

Needs Docker and the Prometheus image named in compose.yaml. Run with `make test-stack`.
"""

import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.stack

ROOT = Path(__file__).resolve().parents[2]
PROMETHEUS = re.search(r"image: (prom/prometheus:\S+)", (ROOT / "compose.yaml").read_text())


@pytest.mark.parametrize("name", ["telemetry", "backup", "answers"])
def test_the_alert_rules_pass_their_promtool_unit_tests(name: str) -> None:
    assert PROMETHEUS is not None
    rules = ROOT / "deploy/observability/alerts.yaml"
    test = ROOT / f"tests/integration/alerts_{name}.test.yaml"
    done = subprocess.run(
        [
            "docker", "run", "--rm", "--entrypoint", "promtool",
            "-v", f"{rules}:/t/alerts.yaml:ro", "-v", f"{test}:/t/test.yaml:ro",
            PROMETHEUS.group(1), "test", "rules", "/t/test.yaml",
        ],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert "SUCCESS" in done.stdout, done.stdout + done.stderr
