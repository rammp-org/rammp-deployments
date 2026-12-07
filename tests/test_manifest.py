from __future__ import annotations

import re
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


def test_real_arm_default_contact_thresholds_are_the_drivers_loose():
    # The driver's stock `loose` profile and its ceiling (kinova-gen3-ros2 docs/interface.md).
    loose = [24.0, 24.0, 18.0, 18.0, 6.0, 6.0, 6.0]
    ceiling = [30.0, 30.0, 22.0, 22.0, 7.0, 7.0, 7.0]
    for alt_id in ("kinova_gen3_driver", "kinova_gen3_driver_nightly"):
        theta = _alternative("arm", alt_id)["params"]["contact_thresholds_default"]
        assert theta == loose
        # The node exits on an integer array, and on a threshold above the ceiling.
        assert all(isinstance(v, float) for v in theta)
        assert all(v <= c for v, c in zip(theta, ceiling))
    # The release arm, which the demo runs, enforces (the driver's default when unset).
    assert (
        _alternative("arm", "kinova_gen3_driver")["params"].get(
            "contact_detection", "enforce"
        )
        == "enforce"
    )


FORCE_TOPICS = [
    "/contact_monitor/residual",
    "/joint_states",
    "/ee_state",
    "/control_status",
    "/stream_status",
    "/diagnostics",
    "/gripper_state",
    "/setpoint/joint_position",
    "/tf",
    "/tf_static",
    "/rosout",
    "/rammp_orchestrator/progress",
    "/fridge/status",
    "/fridge/execute_action/_action/status",
    "/microwave_place/execute_action/_action/feedback",
]
IMAGES_KEPT = [
    "/scene_camera/color/image_raw/compressed",
    "/wrist_camera/color/image_raw/compressed",
    "/scene_camera/depth/image_rect_raw/compressedDepth",
    "/wrist_camera/depth/image_rect_raw/compressedDepth",
]
IMAGES_DROPPED = [
    "/scene_camera/color/image_raw",
    "/scene_camera/depth/image_rect_raw",
    "/wrist_camera/color/image_raw/ffmpeg",
    "/scene_camera/depth/image_rect_raw/theora",
    "/scene_camera/color/image_raw/compressedDepth",
    "/wrist_camera/depth/image_rect_raw/compressed",
    "/engine_overlay/image_raw",
    "/microwave_place/sam3_overlay",
    "/perception/scene_segmenter/overlay/compressed",
]


def _recorder_regex(alt_id: str, flag: str) -> re.Pattern:
    cmd = _alternative("recorder", alt_id)["container"]["command"][-1]
    return re.compile(re.search(rf"{flag} '([^']+)'", cmd).group(1))


def test_recorder_alternatives_differ_only_in_command():
    force, everything = (
        _alternative("recorder", a)["container"] for a in ("force", "everything")
    )
    assert {k: v for k, v in force.items() if k != "command"} == {
        k: v for k, v in everything.items() if k != "command"
    }
    assert force["user"] == "1000:1000" and force["stop_signal"] == "SIGINT"
    assert "/home/snorlax/rammp_bags:/bags" in force["volumes"]
    # As uid 1000 the container has no home: ROS fails to create //.ros/log and exits.
    assert force["environment"]["HOME"] == "/tmp"
    for alt_id, c in (("force", force), ("everything", everything)):
        assert f"-o /bags/{alt_id}/" in c["command"][-1]
        assert "--max-bag-duration 600" in c["command"][-1]
        assert "--include-hidden-topics" in c["command"][-1]
        # A /bags docker created root-owned (no mkdir first) must fail loudly, with the fix.
        assert c["command"][-1].startswith("test -w /bags ||")
        assert "chown 1000:1000 /home/snorlax/rammp_bags" in c["command"][-1]


def test_no_profile_selects_the_recorder():
    for p in (MANIFEST.parent / "profiles").glob("*.yaml"):
        assert "recorder" not in yaml.safe_load(p.read_text()).get(
            "selections", {}
        ), p.name


def test_force_records_force_topics_and_no_images():
    rx = _recorder_regex("force", "-e")
    assert [t for t in FORCE_TOPICS if not rx.search(t)] == []
    assert [t for t in IMAGES_KEPT + IMAGES_DROPPED if rx.search(t)] == []


def test_everything_keeps_only_compressed_color_and_png_depth():
    exclude = _recorder_regex("everything", "-x")
    assert [t for t in IMAGES_KEPT + FORCE_TOPICS if exclude.search(t)] == []
    assert [t for t in IMAGES_DROPPED if not exclude.search(t)] == []
