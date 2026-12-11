"""The daily demo: every kitchen engine from engines `dev`, and the profile that brings them up.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_daily.py -q

sheppy's loader (scripts/validate_manifest.py) checks that all of it loads; these pin the
rules it can't know: which image and pull policy, dry runs by default, the fleet DDS config,
where each engine's runs land, and what the daily profile overrides.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

DECEMBER = Path(__file__).resolve().parent.parent / "december_2026"

ENGINES = (
    "box_opening",
    "button_press",
    "fridge",
    "grab_container",
    "microwave",
    "microwave_grab",
    "microwave_place",
    "place_container",
)

FLEET_DDS_URI = "file:///etc/cyclonedds/fleet.xml,file:///etc/cyclonedds/robot.xml"
DDS_VOLUMES = (
    "./config/robots/current/cyclonedds.xml:/etc/cyclonedds/robot.xml:ro",
    "./config/dds/cyclonedds-fleet.xml:/etc/cyclonedds/fleet.xml:ro",
)


def _manifest() -> dict:
    return yaml.safe_load((DECEMBER / "sheppy-manifest.yaml").read_text())


def node(name: str) -> dict:
    found = [n for n in _manifest()["nodes"] if n["name"] == name]
    assert found, f"no node {name!r} in the manifest"
    return found[0]


def alt(node_name: str, alt_id: str) -> dict:
    found = [a for a in node(node_name)["alternatives"] if a["id"] == alt_id]
    assert found, f"no alternative {alt_id!r} on node {node_name!r}"
    return found[0]


def daily() -> dict:
    return yaml.safe_load((DECEMBER / "profiles" / "daily.yaml").read_text())


def data_host(cap: str) -> str:
    # box_opening keeps the folder it already has on snorlax (its reach-zone cache and run
    # history); every other engine's runs land under the daily tree, out of /tmp.
    if cap == "box_opening":
        return "/home/snorlax/.ros/box_opening"
    return f"/home/snorlax/daily/data/{cap}"


@pytest.mark.parametrize("cap", ENGINES)
def test_every_engine_has_dev_and_mock(cap):
    ids = {a["id"] for a in node(cap)["alternatives"]}
    assert {f"{cap}_dev", f"{cap}_mock"} <= ids


@pytest.mark.parametrize("cap", ENGINES)
def test_dev_alternatives_run_dev_with_prefer_latest(cap):
    container = alt(cap, f"{cap}_dev")["container"]
    assert (
        container["image"]
        == f"ghcr.io/rammp-org/rammp-kitchen-capability-engines/{cap}:dev"
    )
    assert container["pull_policy"] == "prefer_latest"


@pytest.mark.parametrize("cap", ENGINES)
def test_dev_alternatives_armed_by_default(cap):
    params = alt(cap, f"{cap}_dev")["params"]
    assert params["allow_execute"] is True
    assert params["use_orchestrator"] is True


@pytest.mark.parametrize("cap", ENGINES)
def test_dev_command_is_installed_executable(cap):
    command = alt(cap, f"{cap}_dev")["container"]["command"]
    assert command == [f"/module_ws/install/{cap}/lib/{cap}/{cap}_node"]


@pytest.mark.parametrize("cap", ENGINES)
def test_dev_alternatives_speak_fleet_dds(cap):
    container = alt(cap, f"{cap}_dev")["container"]
    assert container["environment"]["CYCLONEDDS_URI"] == FLEET_DDS_URI
    assert container["environment"]["ROS_DOMAIN_ID"] == "0"
    for volume in DDS_VOLUMES:
        assert volume in container["volumes"]


@pytest.mark.parametrize("cap", ENGINES)
def test_dev_data_dir_on_daily_tree(cap):
    dev = alt(cap, f"{cap}_dev")
    volumes = dev["container"]["volumes"]
    for key in ("data_dir", "state_dir", "log_dir"):
        if key in dev["params"]:
            assert f"{data_host(cap)}:{dev['params'][key]}" in volumes
    assert not [v for v in volumes if v.startswith(f"/tmp/{cap}")]


def test_arm_observes_contact():
    assert (
        alt("arm", "kinova_gen3_driver_nightly")["params"]["contact_detection"]
        == "observe"
    )


def test_daily_selects_every_engine_dev():
    selections = daily()["selections"]
    for cap in ENGINES:
        assert selections[cap] == f"{cap}_dev"
    assert selections["sam3"] == "sam3_docker"
    assert selections["arm"] == "kinova_gen3_driver_nightly"


def test_daily_runs_engines_standalone():
    overrides = daily()["overrides"]
    for cap in ENGINES:
        assert overrides[cap]["use_orchestrator"] is False


def test_daily_never_enables_execute():
    for node_name, params in daily()["overrides"].items():
        assert not params.get("allow_execute"), node_name


def test_fridge_real_runs_a_local_tag_daily_never_pulls():
    # fridge_dev pulls ghcr's :dev at every start; a local build on the same tag would be replaced.
    container = alt("fridge", "fridge_real")["container"]
    assert (
        container["image"]
        == "ghcr.io/rammp-org/rammp-kitchen-capability-engines/fridge:local"
    )
    assert container["pull_policy"] == "never"


# The eating tasks: capability engines outside the engines repo, published to GHCR by the rammp-org
# forks on every merge to main. The default alternative pins a release (the daily profile runs it);
# rammp_<name>_latest follows `:latest` and pulls it at every start.
EATING = {"feeding": "rammp_feeding_docker", "drinking": "rammp_drinking_docker"}


@pytest.mark.parametrize("name", EATING)
def test_eating_engines_pin_a_release(name):
    for alt_id in (EATING[name], f"{name}_mock"):
        image = alt(name, alt_id)["container"]["image"]
        assert re.fullmatch(
            rf"ghcr\.io/rammp-org/rammp-{name}:\d+\.\d+\.\d+", image
        ), image


@pytest.mark.parametrize("name", EATING)
def test_eating_engines_latest_follows_main(name):
    pinned = alt(name, EATING[name])
    latest = alt(name, f"rammp_{name}_latest")
    assert latest["container"]["image"] == f"ghcr.io/rammp-org/rammp-{name}:latest"
    assert latest["container"]["pull_policy"] == "prefer_latest"
    # Everything but the image is the pinned alternative's.
    for key in ("params", "subscribes", "publishes"):
        assert latest[key] == pinned[key], key
    rest = {
        k: v
        for k, v in latest["container"].items()
        if k not in ("image", "pull_policy")
    }
    assert rest == {k: v for k, v in pinned["container"].items() if k != "image"}
    if name == "feeding":
        assert pinned["container"]["runtime"] == "nvidia"
        assert latest["container"]["runtime"] == "nvidia"


@pytest.mark.parametrize("name", EATING)
def test_eating_engines_have_a_mock(name):
    assert alt(name, f"{name}_mock")


@pytest.mark.parametrize("name", EATING)
def test_eating_engines_speak_fleet_dds(name):
    container = alt(name, EATING[name])["container"]
    assert container["environment"]["CYCLONEDDS_URI"] == FLEET_DDS_URI
    for volume in DDS_VOLUMES:
        assert volume in container["volumes"]


@pytest.mark.parametrize("name", EATING)
def test_eating_engines_share_the_feeding_state(name):
    container = alt(name, EATING[name])["container"]
    assert "/srv/rammp_feeding/config:/config" in container["volumes"]
    assert "/srv/rammp_feeding/runs:/runs" in container["volumes"]
    assert alt(name, EATING[name])["params"]["use_orchestrator"] is True


def _profiles_running_the_eating_engines() -> list[tuple[str, str, str]]:
    # (profile, node, alternative) for every profile that selects feeding or drinking
    # on a real image (not the mocks, which plan nothing).
    out = []
    for path in sorted((DECEMBER / "profiles").glob("*.yaml")):
        selections = yaml.safe_load(path.read_text()).get("selections") or {}
        for name in EATING:
            chosen = selections.get(name)
            if chosen and not chosen.endswith("_mock"):
                out.append((path.stem, name, chosen))
    return out


def test_the_eating_engines_run_in_daily_and_gen_1_5_full():
    found = {(p, n) for p, n, _ in _profiles_running_the_eating_engines()}
    assert {("daily", n) for n in EATING} | {
        ("gen_1_5_full", n) for n in EATING
    } <= found


@pytest.mark.parametrize(
    "profile,name,chosen",
    _profiles_running_the_eating_engines(),
    ids=lambda v: v if isinstance(v, str) else None,
)
def test_eating_engines_hand_the_planner_no_world_file(profile, name, chosen):
    # Feeding and drinking send their boxes over /rammp_curobo/update_scene
    # (planner.world_via update_scene, #271): no world folder mounted, no world
    # paths in RAMMP_SET. Checked on the alternative each profile selects
    # (gen_1_5_full: the :latest ones, which take the pinned ones' container
    # through its YAML anchor).
    container = alt(name, chosen)["container"]
    assert not [v for v in container["volumes"] if "task_worlds" in v]
    sets = container["environment"].get("RAMMP_SET", "")
    assert "planner.world_file" not in sets


def test_every_robot_has_a_task_worlds_folder():
    for robot in (DECEMBER / "config" / "robots").iterdir():
        if robot.is_dir() and not robot.is_symlink():
            assert (robot / "curobo" / "task_worlds" / ".gitignore").is_file(), robot


def test_daily_runs_the_eating_engines_standalone():
    profile = daily()
    for name, alt_id in EATING.items():
        assert profile["selections"][name] == alt_id
        assert profile["overrides"][name]["use_orchestrator"] is False


def _engine_alternatives() -> list[dict]:
    return [
        a
        for n in _manifest()["nodes"]
        if n["name"] in ENGINES
        for a in n["alternatives"]
    ]


def test_no_engine_keeps_its_runs_in_tmp():
    # /tmp is cleared at every boot: the rosbags, run logs and saved door went with it.
    in_tmp = [
        (a["id"], v)
        for a in _engine_alternatives()
        for v in a["container"]["volumes"]
        for key in ("data_dir", "state_dir", "log_dir")
        if v.startswith("/tmp/") and v.endswith(f":{a.get('params', {}).get(key)}")
    ]
    assert not in_tmp


def test_record_bags_switch_reaches_every_engine_that_records():
    text = (DECEMBER / "sheppy-manifest.yaml").read_text()
    assert text.count("&record_bags false") == 1
    assert "&record_bags true" not in text
    off = yaml.safe_load(text)
    values = {
        a["id"]: a["params"]["record_bag"]
        for n in off["nodes"]
        for a in n["alternatives"]
        if "record_bag" in a.get("params", {})
    }
    # 19, and the demo launch's pins of the six engines that record (button_press, microwave,
    # microwave_grab, microwave_place, place_container, place_mug), whose params are the same anchors.
    assert len(values) == 25
    assert not any(values.values())


DEMO, DEMO_DEV = "0_december_2026_demo_launch", "0_december_2026_demo_launch_dev"


def _profile(name: str) -> dict:
    return yaml.safe_load((DECEMBER / "profiles" / f"{name}.yaml").read_text())


def test_demo_launch_records_no_bags_and_its_dev_profile_records_them():
    demo, dev = _profile(DEMO), _profile(DEMO_DEV)
    recording = [
        n
        for n, a in demo["selections"].items()
        if "record_bag" in alt(n, a).get("params", {})
    ]
    assert recording
    for name in recording:
        assert demo["overrides"][name]["record_bag"] is False
        assert dev["overrides"][name]["record_bag"] is True


# The nodes the dev profile runs from their default branch's image where the demo pins one:
# node -> (the demo's pinned alternative, the dev profile's development one).
DEV_IMAGES = {
    "orchestrator": ("orchestrator_pinned", "orchestrator"),
    "ui_bridge": ("ui_bridge_pinned", "ui_bridge"),
    "fridge": ("fridge_hook", "fridge_hook_dev"),
    "box_opening": ("box_opening_pinned", "box_opening_dev"),
    "microwave": ("microwave_pinned", "microwave_dev"),
    "microwave_place": ("microwave_place_pinned", "microwave_place_dev"),
    "grab_container": ("grab_container_pinned", "grab_container_dev"),
    "place_container": ("place_container_pinned", "place_container_dev"),
    "place_mug": ("place_mug_pinned", "place_mug_dev"),
    "button_press": ("button_press_pinned", "button_press_dev"),
    "microwave_grab": ("microwave_grab_pinned", "microwave_grab_dev"),
    "go_home": ("go_home_pinned", "go_home_dev"),
    "feeding": ("rammp_feeding_pinned", "rammp_feeding_latest"),
    "drinking": ("rammp_drinking_pinned", "rammp_drinking_latest"),
    "sam3": ("sam3_pinned", "sam3_dev"),
    "fridge_peering_mode": ("fridge_peering_mode_pinned", "fridge_peering_mode_dev"),
}
# The nodes the demo launch pins by digest where the local profile keeps the alternative with the tag (the same
# build): node -> (the demo's pinned alternative, the local profile's tagged one). Its dev profile is DEV_IMAGES'.
DEMO_PINS = {
    "sam3": ("sam3_pinned", "sam3_docker"),
    "object_tracker": ("odom3d_pinned", "odom3d"),
    "scene_segmenter": ("rfdetr_tracking_pinned", "rfdetr_tracking"),
    "arm": ("kinova_gen3_driver_pinned", "kinova_gen3_driver"),
    "arm_control_panel": ("kinova_gen3_panel_pinned", "kinova_gen3_panel"),
    "arm_state_publisher": (
        "kinova_gen3_description_pinned",
        "kinova_gen3_description",
    ),
    "static_tf": ("static_tf_docker_pinned", "static_tf_docker"),
    "planner": ("curobo_planner_pinned", "curobo_planner"),
    "scene_camera": ("oak_d_pro_w_pinned", "oak_d_pro_w_docker"),
    "wrist_camera": ("oak_d_pro_puck_pinned", "oak_d_pro_puck_docker"),
    **{
        f"fisheye_{side}": ("tevs_gmsl_pinned", "tevs_gmsl_docker")
        for side in (
            "front_left",
            "front_right",
            "side_left",
            "side_right",
            "rear_left",
            "rear_right",
        )
    },
}
LOCAL = "demo_launch_local"


@pytest.mark.parametrize("name", DEMO_PINS)
def test_the_demo_launch_pins_by_digest_what_the_local_profile_runs_by_tag(name):
    pinned, tagged = DEMO_PINS[name]
    assert _profile(DEMO)["selections"][name] == pinned
    assert _profile(LOCAL)["selections"][name] == tagged
    assert "@sha256:" in alt(name, pinned)["container"]["image"]
    # Only the image differs: the same container, parameters and topics.
    assert {**alt(name, pinned)["container"], "image": None} == {
        **alt(name, tagged)["container"],
        "image": None,
    }
    for key in ("params", "publishes", "subscribes"):
        assert alt(name, pinned).get(key) == alt(name, tagged).get(key)


@pytest.mark.parametrize("name", DEV_IMAGES)
def test_demo_launch_dev_runs_the_development_image(name):
    pinned, development = DEV_IMAGES[name]
    assert _profile(DEMO)["selections"][name] == pinned
    assert _profile(DEMO_DEV)["selections"][name] == development
    assert alt(name, development)["container"]["pull_policy"] == "prefer_latest"
    # Only the image differs: the same parameters, so the profiles' overrides mean the same.
    assert alt(name, development).get("params") == alt(name, pinned).get("params")


# What a run writes to disk only for debugging: the demo launch turns these off, and its dev profile may
# leave them on.
DEBUG_OUTPUT = {"record_bag", "mission_frames", "video", "log_dir", "stage_viz_enabled"}


def test_demo_launch_dev_differs_only_in_debug_output_development_images_and_dry_run():
    # The monitor's dry_run: the demo launch records official dry runs, the dev profile sessions.
    def rest(profile: dict) -> dict:
        overrides = {
            node: {
                k: v
                for k, v in params.items()
                if k not in DEBUG_OUTPUT and (node, k) != ("monitor", "dry_run")
            }
            for node, params in profile["overrides"].items()
        }
        return {
            "selections": {
                n: a
                for n, a in profile["selections"].items()
                if n not in DEV_IMAGES and n not in DEMO_PINS
            },
            "overrides": {n: p for n, p in overrides.items() if p},
        }

    assert rest(_profile(DEMO)) == rest(_profile(DEMO_DEV))


# Parameters a local build may set ahead of the dev image: the hook open's speed-ups (engines #162).
LOCAL_ONLY_PARAMS = {
    "fridge": {
        "open_hook_lags_deg",
        "open_swing_checks",
        "open_jaws_on_approach",
        "open_hook_home_ahead",
        "open_hook_approach_plan_s",
    },
}


def test_demo_launch_local_is_the_demo_launch_on_local_engine_builds():
    demo, dev, local = _profile(DEMO), _profile(DEMO_DEV), _profile(LOCAL)
    # DEMO_PINS: the local profile keeps the tagged build there, the dev profile its development image.
    swapped = {
        n
        for n in dev["selections"]
        if dev["selections"][n] != local["selections"][n] and n not in DEMO_PINS
    }
    assert local["selections"].keys() == dev["selections"].keys()
    for name in swapped:
        local_alt, dev_alt = (
            alt(name, local["selections"][name]),
            alt(name, dev["selections"][name]),
        )
        assert local_alt["container"]["image"].endswith(":local")
        assert local_alt["container"]["pull_policy"] == "never"
        # Only the image differs from the dev alternative.
        assert {**local_alt["container"], "image": None, "pull_policy": None} == {
            **dev_alt["container"],
            "image": None,
            "pull_policy": None,
        }
        ahead = LOCAL_ONLY_PARAMS.get(name, set())
        assert {
            k: v for k, v in (local_alt.get("params") or {}).items() if k not in ahead
        } == {k: v for k, v in (dev_alt.get("params") or {}).items() if k not in ahead}
    # Every kitchen engine the dev profile runs on :dev, and feeding and drinking, are on local builds here.
    assert swapped == {
        n
        for n, a in dev["selections"].items()
        if alt(n, a)
        .get("container", {})
        .get("image", "")
        .startswith("ghcr.io/rammp-org/rammp-kitchen-capability-engines/")
        and a.endswith("_dev")
    } | {"feeding", "drinking"}
    # Otherwise the demo launch, but for the orchestrator and UI bridge on the dev profile's images
    # (test_demo_launch_dev_runs_the_development_image checks only the image differs).
    assert {
        n for n in demo["selections"] if demo["selections"][n] != local["selections"][n]
    } == swapped | {"orchestrator", "ui_bridge"} | set(DEMO_PINS)
    for name in ("orchestrator", "ui_bridge"):
        assert local["selections"][name] == DEV_IMAGES[name][1]
    # The demo launch's overrides exactly: no bags, frames, video, stage view or run folders.
    # ... and no official dry runs: the demo launch alone has the monitor record dry_run_<n>,
    # a local build's sessions are session_<n>, as the dev profile's.
    assert local["overrides"] == {
        k: v for k, v in demo["overrides"].items() if k != "monitor"
    }
    assert demo["overrides"]["monitor"] == {"dry_run": True}
