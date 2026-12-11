"""The engine load (the monitor's engine_load part): matching containers to engines, an
interval's state, the idle alert, the cgroup reading and the summary.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_engine_load.py -q

No ROS in engine_load.py. The node's wiring: tests/test_monitor.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import load_script

REPO = Path(__file__).resolve().parent.parent
DECEMBER = REPO / "december_2026"
WALL = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
ENGINES = {
    "fridge",
    "fridge_peering_mode",
    "microwave",
    "microwave_grab",
    "feeding",
    "button_press",
}

load = load_script("engine_load")
C = load.Container


@pytest.mark.parametrize(
    "name, image, engine",
    [
        (
            "sheppy-fridge",
            "ghcr.io/rammp-org/rammp-kitchen-capability-engines/fridge_hook:dev",
            "fridge",
        ),
        ("sheppy-fridge_peering_mode", "f6e2ee7442e5", "fridge_peering_mode"),
        ("claude-button_press", "x/button_press:dev", "button_press"),
        ("ui-microwave", "ghcr.io/x/microwave:mw-ui", "microwave"),
        ("fridge_peering_mode", "abc", "fridge_peering_mode"),
        ("mwtest", "ghcr.io/x/microwave_grab:mwgrab-1208-pos", "microwave_grab"),
        ("sheppy-feeding", "ghcr.io/rammp-org/rammp-feeding:latest", "feeding"),
        ("feed2", "ghcr.io/rammp-org/rammp-feeding@sha256:abc", "feeding"),
        ("sheppy-planner", "ghcr.io/rammp-org/rammp-curobo:2.1.0", None),
        (
            "sheppy-microwave_place",
            "x/microwave_place:dev",
            None,
        ),  # not among the engines
    ],
)
def test_a_container_serves_the_engine_its_name_or_image_names(name, image, engine):
    assert load.engine_of(C("id", name, image), ENGINES) == engine


def test_an_interval_is_idle_only_when_every_status_in_it_was():
    states = load.EngineStates()
    assert states.interval("fridge", 0.0) == "unknown"
    states.on_status("fridge", "idle", 1.0)
    assert states.interval("fridge", 2.0) == "idle"
    states.end_interval()
    states.on_status("fridge", "executing", 3.0)
    states.on_status("fridge", "paused", 3.5)
    states.on_status("fridge", "idle", 4.0)
    assert states.interval("fridge", 5.0) == "executing"  # a task ran in it
    states.end_interval()
    assert states.interval("fridge", 6.0) == "idle"
    states.end_interval()
    assert (
        states.interval("fridge", 4.0 + load.LOST_AFTER_S + 0.1) == "unknown"
    )  # gone quiet


def test_a_status_that_is_not_an_engines_is_skipped():
    assert load.parse_state('{"state": "idle", "action": ""}') == "idle"
    for data in ("ok", "[1]", '{"action": "x"}', ""):
        assert load.parse_state(data) is None


def run_load(
    load_, states_and_cpu, container=C("abc", "sheppy-fridge", "x/fridge_hook:dev")
):
    """Feed one container through intervals of (state, % of a core); returns (rows, alerts)."""
    rows, alerts, usec, now = [], [], 0, 0.0
    got = load_.sample(
        ENGINES, [container], {container.id: (usec, 100 * 2**20)}, now, WALL
    )
    assert got == ([], [])  # the first sample has nothing to compare with
    for state, cpu in states_and_cpu:
        load_.states.on_status("fridge", state, now + 1.0)
        now += load.INTERVAL_S
        usec += round(cpu * load.INTERVAL_S * 1e4)
        r, a = load_.sample(
            ENGINES,
            [container],
            {container.id: (usec, 100 * 2**20)},
            now,
            WALL,
        )
        rows += r
        alerts += a
    return rows, alerts


def test_a_row_is_the_containers_cpu_and_memory_with_its_engines_state():
    rows, _ = run_load(load.EngineLoad(), [("idle", 2.0), ("executing", 150.0)])
    assert rows == [
        {
            "time": "2026-12-09T10:00:00-05:00",
            "container": "sheppy-fridge",
            "engine": "fridge",
            "state": "idle",
            "cpu_pct": "2.0",
            "mem_mb": "100",
        },
        {**rows[0], "state": "executing", "cpu_pct": "150.0"},
    ]


def test_an_engine_idle_for_the_window_above_the_limit_is_flagged_once_then_cleared():
    window = round(load.ALERT_WINDOW_S / load.INTERVAL_S)
    watcher = load.EngineLoad(idle_cpu_limit=10.0)
    _, alerts = run_load(watcher, [("idle", 30.0)] * (window - 1))
    assert alerts == []  # not a full window yet
    _, alerts = run_load(watcher, [("idle", 30.0)] * (window + 3))
    assert (
        len(alerts) == 1
        and "fridge (sheppy-fridge): idle at 30% of a core" in alerts[0]
    )


def test_busy_time_is_never_flagged_and_ends_an_alert():
    window = round(load.ALERT_WINDOW_S / load.INTERVAL_S)
    watcher = load.EngineLoad(idle_cpu_limit=10.0)
    _, alerts = run_load(watcher, [("executing", 300.0)] * (window * 2))
    assert alerts == []
    _, alerts = run_load(
        watcher,
        [("idle", 50.0)] * window
        + [("executing", 300.0)]
        + [("idle", 50.0)] * (window - 1),
    )
    assert [a.split(": ", 1)[1].split(" (")[0] for a in alerts] == [
        "idle at 50% of a core over the last 60 s",
        "back under",
    ]


def test_now_text_marks_two_containers_serving_one_engine():
    watcher = load.EngineLoad()
    one = C("a", "sheppy-microwave_grab", "x", "Up 9 hours")
    two = C("b", "claude-microwave_grab", "x", "Up 16 hours")
    for now, usec in ((0.0, 0), (5.0, 50_000)):
        watcher.states.on_status("microwave_grab", "idle", now)
        watcher.sample(
            ENGINES, [one, two], {"a": (usec, 2**30), "b": (usec, 2**20)}, now, WALL
        )
    text = watcher.now_text({"microwave_grab": "retrieve 12.0 s"})
    lines = [line for line in text.splitlines() if line.startswith("microwave_grab")]
    assert len(lines) == 2 and all(line.endswith("shared") for line in lines)
    assert "1024" in lines[1] and "9 hours" in lines[1]
    assert "retrieve 12.0 s" in lines[0]


def test_a_container_that_goes_away_is_forgotten():
    watcher = load.EngineLoad()
    c = C("a", "sheppy-fridge", "x")
    watcher.sample(ENGINES, [c], {"a": (0, 0)}, 0.0, WALL)
    watcher.sample(ENGINES, [], {}, 5.0, WALL)
    # Back under the same id: a first sample again, no CPU from the gap.
    assert watcher.sample(ENGINES, [c], {"a": (10**9, 0)}, 10.0, WALL) == ([], [])


def test_usage_is_cgroup_cpu_and_memory_less_inactive_file(tmp_path):
    scope = tmp_path / "system.slice" / "docker-abc.scope"
    scope.mkdir(parents=True)
    (scope / "cpu.stat").write_text("usage_usec 1234\nuser_usec 1000\n")
    (scope / "memory.current").write_text("1000000\n")
    (scope / "memory.stat").write_text("anon 5\nfile 9\ninactive_file 250000\n")
    assert load.cgroup_dir(tmp_path, "abc") == scope
    assert load.read_usage(scope) == (1234, 750000)
    assert load.cgroup_dir(tmp_path, "gone") is None
    assert load.read_usage(tmp_path / "gone") is None
    (tmp_path / "docker" / "def").mkdir(parents=True)  # the cgroupfs driver's layout
    assert load.cgroup_dir(tmp_path, "def") == tmp_path / "docker" / "def"


def test_summary_splits_idle_from_busy_and_flags_idle_above_the_limit(tmp_path):
    day = tmp_path / "2026-12-09"
    rows = [
        {
            "time": "t",
            "container": "sheppy-fridge",
            "engine": "fridge",
            "state": state,
            "cpu_pct": cpu,
            "mem_mb": mem,
        }
        for state, cpu, mem in (
            ("idle", "20", "100"),
            ("idle", "30", "120"),
            ("executing", "200", "300"),
        )
    ]
    rows.append(
        {
            **rows[0],
            "container": "sheppy-feeding",
            "engine": "feeding",
            "cpu_pct": "1",
        }
    )
    load.append_rows(day / "dry_run_1" / load.CSV_NAME, rows[:3])
    load.append_rows(day / "dry_run_2" / load.CSV_NAME, rows[3:])
    text = load.summary(tmp_path)
    (fridge,) = [
        line for line in text.splitlines() if line.startswith("fridge / sheppy-fridge")
    ]
    assert (
        "25.0!" in fridge
        and "100-120" in fridge
        and "200.0" in fridge
        and "300" in fridge
    )
    assert "fridge / sheppy-fridge: idle at 25.0% of a core" in text
    assert "feeding" in text
    assert "feeding" not in load.summary(day / "dry_run_1")
    with pytest.raises(SystemExit):
        load.summary(day / "nope")


def test_the_monitors_own_container_is_a_row_that_is_never_idle(tmp_path):
    """scripts/monitor.py adds itself to the engines, with a state of its own."""
    engine_load = load.EngineLoad(idle_cpu_limit=10.0)
    own = C("m1", "claude-monitor", "ghcr.io/rammp-org/rammp-tools/foxglove:0.3.3")
    rows = []
    for n in range(20):  # past the alert window, at 50% of a core throughout
        engine_load.states.on_status("monitor", "watching", n * 5.0)
        found, alerts = engine_load.sample(
            ENGINES | {"monitor"},
            [own],
            {"m1": (n * 2_500_000, 50 * 2**20)},
            n * 5.0,
            WALL + timedelta(seconds=5 * n),
        )
        assert alerts == []
        rows += found
    assert {(r["engine"], r["state"], r["cpu_pct"]) for r in rows} == {
        ("monitor", "watching", "50.0")
    }
    load.append_rows(tmp_path / load.CSV_NAME, rows)
    (entry,) = load.load_stats([tmp_path / load.CSV_NAME])
    assert entry["idle"] is None and entry["busy"]["cpu"] == 50.0
    assert entry["busy"]["mem"] == 50
