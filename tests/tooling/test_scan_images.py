from pathlib import Path

import scan_images

DIGEST = "@sha256:" + "a" * 64


def test_finds_every_pinned_image_in_the_compose_file() -> None:
    compose = (scan_images.ROOT / "compose.yaml").read_text()
    names = [image.split(":")[0] for image in scan_images.pinned_images(compose)]
    assert names == [
        "otel/opentelemetry-collector",
        "prom/prometheus",
        "prom/alertmanager",
        "grafana/grafana",
    ]


def test_accepted_findings_apply_only_to_their_own_image(tmp_path: Path) -> None:
    accepted = tmp_path / "deploy" / "accepted" / "grafana.yaml"
    accepted.parent.mkdir(parents=True)
    accepted.write_text("vulnerabilities: []\n")
    listed = scan_images.command(f"grafana/grafana:1{DIGEST}", "linux/arm64", tmp_path)
    other = scan_images.command(f"prom/prometheus:1{DIGEST}", "linux/arm64", tmp_path)
    assert str(accepted) in listed
    assert "--ignorefile" not in other
    assert "--exit-code=1" in other


def test_every_accepted_finding_expires() -> None:
    for path in (scan_images.ROOT / "deploy" / "accepted").glob("*.yaml"):
        lines = path.read_text().splitlines()
        ids = sum(line.strip().startswith("- id:") for line in lines)
        assert ids == sum(line.strip().startswith("expired_at:") for line in lines), path.name
