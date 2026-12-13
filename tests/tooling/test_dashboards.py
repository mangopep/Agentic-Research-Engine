"""The provisioned dashboards are valid, their panels are unique and every file is mounted."""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILES = sorted((ROOT / "deploy/observability/grafana").glob("*.json"))


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_a_dashboard_has_unique_panels_a_query_each_and_is_mounted(path: Path) -> None:
    dashboard = json.loads(path.read_text())
    panels = dashboard["panels"]
    assert len({p["id"] for p in panels}) == len(panels)
    assert len({dashboard["uid"]}) == 1
    for panel in panels:
        assert panel["targets"], panel["title"]
        assert all(t["expr"].strip() for t in panel["targets"])
        assert panel["datasource"] == {"type": "prometheus", "uid": "prometheus"}
    mounted = f"/var/lib/grafana-dashboards/{path.name}"
    assert mounted in (ROOT / "compose.yaml").read_text()


def test_dashboard_uids_are_different() -> None:
    uids = [json.loads(p.read_text())["uid"] for p in FILES]
    assert len(uids) == len(set(uids))
