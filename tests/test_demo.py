"""The gen_1_5 demo profile and its mocked twin: the touchscreen stack with every engine it offers.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_demo.py -q

sheppy's loader (scripts/validate_manifest.py) checks that both load; these pin what it can't
know: that the demo is gen_1_5_full plus engines, that every engine registers with the
orchestrator, that the arm enforces arbitration, and that the mock selects the same engines.
"""

from __future__ import annotations

import pytest
import yaml

from test_daily import DECEMBER, alt

# The demo follows the forks' `:latest`: the fixes it needs are merged to their main and not
# in the 0.7.2 / 0.1.6 pins.
EATING = {"feeding": "rammp_feeding_latest", "drinking": "rammp_drinking_latest"}
# gen_1_5_full's additions the demo leaves out (see the demo profile's header).
NOT_IN_DEMO = {
    "arm_control_panel",
    *(f"fisheye_{a}_{b}" for a in ("front", "side", "rear") for b in ("left", "right")),
}
KITCHEN = ("button_press", "fridge", "grab_container", "microwave", "place_container")
ENGINES = (*EATING, *KITCHEN)


def profile(name: str) -> dict:
    return yaml.safe_load((DECEMBER / "profiles" / f"{name}.yaml").read_text())


def test_demo_is_gen_1_5_full_plus_engines():
    full, demo = profile("gen_1_5_full"), profile("gen_1_5_demo")
    for node_name, alt_id in full["selections"].items():
        if node_name not in NOT_IN_DEMO:
            assert demo["selections"][node_name] == alt_id, node_name
    assert not NOT_IN_DEMO & set(demo["selections"])
    extra = set(demo["selections"]) - set(full["selections"])
    assert extra == set(ENGINES)
    for node_name, params in full["overrides"].items():
        assert demo["overrides"][node_name] == params, node_name


def test_demo_selects_the_engines_real_alternatives():
    selections = profile("gen_1_5_demo")["selections"]
    for name, alt_id in EATING.items():
        assert selections[name] == alt_id
    for cap in KITCHEN:
        assert selections[cap] == f"{cap}_dev"


@pytest.mark.parametrize("name", EATING)
def test_demo_eating_engines_follow_latest(name):
    # The pinned alternatives lack the fixes the demo depends on.
    container = alt(name, EATING[name])["container"]
    assert container["image"] == f"ghcr.io/rammp-org/rammp-{name}:latest"


def test_demo_engines_register_with_the_orchestrator():
    demo = profile("gen_1_5_demo")
    for name in ENGINES:
        alt_id = demo["selections"][name]
        override = demo["overrides"].get(name, {}).get("use_orchestrator")
        default = alt(name, alt_id)["params"]["use_orchestrator"]
        assert (default if override is None else override) is True, name


def test_demo_arm_enforces_arbitration():
    demo = profile("gen_1_5_demo")
    assert demo["selections"]["arm"] == "kinova_gen3_driver_nightly"
    assert demo["overrides"]["arm"]["arbitration_mode"] == "enforced"


def test_demo_leaves_out_box_opening_while_arbitration_is_enforced():
    # box_opening's goals carry no token; an enforcing arm refuses them all.
    assert "box_opening" not in profile("gen_1_5_demo")["selections"]


def test_demo_never_enables_execute():
    for node_name, params in profile("gen_1_5_demo")["overrides"].items():
        assert not params.get("allow_execute"), node_name


@pytest.mark.parametrize("name", ENGINES)
def test_mock_selects_each_engines_mock(name):
    assert profile("gen_1_5_demo_mock")["selections"][name] == f"{name}_mock"


def test_mock_has_the_demo_engines_and_no_hardware():
    selections = profile("gen_1_5_demo_mock")["selections"]
    engines = {n for n in selections if n in ENGINES}
    assert engines == set(ENGINES)
    assert selections["arm"] == "arm_mock"
    for hardware in ("planner", "sam3", "object_tracker", "unreal_ui"):
        assert hardware not in selections, hardware
    assert selections["orchestrator"] == "orchestrator"
    assert selections["ui_bridge"] == "ui_bridge"
