from __future__ import annotations

from pathlib import Path

import yaml

MANIFEST = (
    Path(__file__).resolve().parent.parent / "december_2026" / "sheppy-manifest.yaml"
)


def _wrist_alternatives() -> dict:
    data = yaml.safe_load(MANIFEST.read_text())
    (node,) = [n for n in data["nodes"] if n["name"] == "wrist_camera"]
    return {a["id"]: a for a in node["alternatives"]}


def test_puck_alternative_is_the_oak_plus_the_name_list():
    alts = _wrist_alternatives()
    base, puck = alts["oak_d_pro_docker"], alts["oak_d_pro_puck_docker"]
    # Through the Puck it runs at 10 fps; everything else follows the anchor.
    assert puck["params"] == {
        **base["params"],
        "color.i_fps": 10.0,
        "depth.i_fps": 10.0,
        "sync.sync_threshold": 50,
    }
    want = dict(base["container"])
    want["environment"] = {
        **base["container"]["environment"],
        "DEPTHAI_DEVICE_NAME_LIST": "10.20.0.50",
    }
    assert puck["container"] == want


def test_puck_environment_follows_the_oak_environment():
    # The Puck variant's env must be the anchored one, not a copy: editing the
    # anchor in the file text must reach both alternatives.
    text = MANIFEST.read_text()
    assert "environment: &oak_wrist_env" in text
    assert "<<: *oak_wrist_env" in text


def _alternative(node_name: str, alt_id: str) -> dict:
    data = yaml.safe_load(MANIFEST.read_text())
    (node,) = [n for n in data["nodes"] if n["name"] == node_name]
    (alt,) = [a for a in node["alternatives"] if a["id"] == alt_id]
    return alt


def test_nightly_arm_publishes_the_contact_residual():
    arm = _alternative("arm", "kinova_gen3_driver_nightly")
    assert arm["params"]["contact_debug_topic"] is True
    assert arm["params"]["contact_detection"] == "observe"
    assert "/contact_monitor/residual" in arm["publishes"]
