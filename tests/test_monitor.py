"""The monitor: its sessions, the versions part, the summary of every part, and its wiring in
the manifest and in scripts/monitor.sh.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_monitor.py -q

No ROS: monitor.py imports rclpy only in watch().
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
import yaml

from conftest import load_script

REPO = Path(__file__).resolve().parent.parent
DECEMBER = REPO / "december_2026"
SH = REPO / "scripts" / "monitor.sh"
WALL = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone(timedelta(hours=-5)))

monitor = load_script("monitor")
timer = monitor.task_timer
load = monitor.engine_load


def manifest_node() -> dict:
    manifest = yaml.safe_load((DECEMBER / "sheppy-manifest.yaml").read_text())
    (node,) = [n for n in manifest["nodes"] if n["name"] == "monitor"]
    return node


# --- sessions ---------------------------------------------------------------------------------


def test_a_session_starts_recording_under_the_days_next_session_or_dry_run(tmp_path):
    (tmp_path / monitor.today() / "session_1").mkdir(parents=True)
    for args, label in (
        ((), "session_2"),
        (("", True), "dry_run_1"),
        (("rehearsal", True), "rehearsal"),  # a label given wins
        (("morning run",), "morning_run"),
    ):
        (tmp_path / monitor.RECORDING_NAME).write_text("off\n")
        assert monitor.start_session(tmp_path, *args) == label
        assert monitor.read_session(tmp_path) == (label, monitor.today())
        assert monitor.recording(tmp_path)  # a stop does not outlive a start
    assert (tmp_path / monitor.LABEL_NAME).stat().st_mode & 0o777 == 0o666


def test_the_default_label_is_the_days_next_session(tmp_path):
    day = tmp_path / "2026-12-08"
    assert (
        monitor.next_label(tmp_path, "2026-12-08") == "session_1"
    )  # no day folder yet
    for name in ("session_1", "session_3", "session_x", "morning_run", "session_10"):
        (day / name).mkdir(parents=True)
    (day / "session_99").write_text("")  # a file, not a session
    (tmp_path / "2026-12-07" / "session_40").mkdir(parents=True)  # another day's
    assert monitor.next_label(tmp_path, "2026-12-08") == "session_11"
    assert monitor.next_label(tmp_path, "2026-12-09") == "session_1"
    # Official dry runs are numbered apart from the sessions.
    assert (
        monitor.next_label(tmp_path, "2026-12-08", monitor.DRY_RUN_LABEL) == "dry_run_1"
    )
    (day / "dry_run_2").mkdir()
    assert monitor.next_label(tmp_path, "2026-12-08", "dry_run_") == "dry_run_3"
    assert monitor.next_label(tmp_path, "2026-12-08") == "session_11"


def test_a_session_past_midnight_stays_in_the_day_it_began(tmp_path):
    (tmp_path / monitor.LABEL_NAME).write_text("dry run 2\n2026-12-08\n")
    assert monitor.read_session(tmp_path) == ("dry_run_2", "2026-12-08")
    assert monitor.session_folder(tmp_path) == tmp_path / "2026-12-08" / "dry_run_2"
    # A label file with no day (or not a day): today's.
    for text in ("dry_run_2\n", "dry_run_2\nyesterday\n"):
        (tmp_path / monitor.LABEL_NAME).write_text(text)
        assert monitor.read_session(tmp_path) == ("dry_run_2", None)
        assert (
            monitor.session_folder(tmp_path) == tmp_path / monitor.today() / "dry_run_2"
        )
    (tmp_path / monitor.LABEL_NAME).write_text("")
    assert monitor.read_session(tmp_path) == ("", None)
    monitor.write_session(tmp_path, "session_4", "2026-12-10")
    assert monitor.read_session(tmp_path) == ("session_4", "2026-12-10")


def test_a_label_is_read_as_one_safe_folder_name(tmp_path):
    assert monitor.read_label(tmp_path) == ""  # no label file
    for text, label in (("dry run 2\n", "dry_run_2"), ("../../etc", "etc"), ("\n", "")):
        (tmp_path / monitor.LABEL_NAME).write_text(text)
        assert monitor.read_label(tmp_path) == label


def test_recording_is_on_unless_the_file_says_off(tmp_path):
    assert monitor.recording(tmp_path)  # no file
    for text, on in (("on\n", True), ("off\n", False), ("", True), (" off ", False)):
        (tmp_path / monitor.RECORDING_NAME).write_text(text)
        assert monitor.recording(tmp_path) is on


# --- versions ---------------------------------------------------------------------------------


def diag(name, **values):
    return NS(name=name, values=[NS(key=k, value=v) for k, v in values.items()])


def test_a_container_is_versioned_by_its_image_and_build():
    found = monitor.container_versions(
        [
            load.Container(
                "1", "sheppy-arm", "ghcr.io/x/kinova:2.3.0", "", "sha256:" + "ab" * 32
            ),
            load.Container("2", "fridge_peering_mode", "f6e2ee7442e5"),
        ]
    )
    assert found == {
        ("container", "sheppy-arm"): "ghcr.io/x/kinova:2.3.0 (abababababab)",
        ("container", "fridge_peering_mode"): "f6e2ee7442e5",
    }


def test_a_build_time_is_read_in_this_hosts_time(monkeypatch):
    import time as time_module

    monkeypatch.setenv("TZ", "America/New_York")
    time_module.tzset()
    try:
        assert (
            monitor.local_minute("2026-12-05T18:07:08.309707708Z") == "2026-12-05 13:07"
        )
        assert (
            monitor.local_minute("2026-12-09T20:26:20.002223748-05:00")
            == "2026-12-09 20:26"
        )
        assert monitor.local_minute("2026-12-09T20:26:20Z") == "2026-12-09 15:26"
        assert monitor.local_minute("") == "" and monitor.local_minute("soon") == ""
    finally:
        monkeypatch.undo()
        time_module.tzset()


def test_a_container_says_its_images_commit_and_build_time_where_the_image_does(
    monkeypatch,
):
    monkeypatch.setattr(
        monitor, "local_minute", lambda stamp: stamp[:16].replace("T", " ")
    )
    Image = load.Image
    containers = [
        load.Container(
            "1",
            "sheppy-planner",
            "ghcr.io/x/rammp-curobo:2.1.0",
            "",
            "sha256:" + "aa" * 32,
        ),
        load.Container(
            "2", "sheppy-fridge", "ghcr.io/x/fridge_hook:dev", "", "sha256:" + "bb" * 32
        ),
        load.Container(
            "3",
            "yl-microwave_place",
            "x/microwave_place:pr137",
            "",
            "sha256:" + "cc" * 32,
        ),
        load.Container(
            "4", "sheppy-arm", "ghcr.io/x/kinova:2.3.0", "", "sha256:" + "dd" * 32
        ),
    ]
    base = "https://github.com/rammp-org/RAMMP-docker"
    images = {
        # Its own labels: the commit and the repository.
        "sha256:" + "aa" * 32: Image(
            "c98879b9410d5b64895cc454a88d561a30e28eb5",
            "https://github.com/rammp-org/RAMMP-CuRobo",
            "2026-12-05T18:07:08.309707708Z",
        ),
        # Only the base's labels: no commit, and the base is not its repository.
        "sha256:" + "bb" * 32: Image("", base, "2026-12-09T23:05:48.277976124Z"),
        # Its own commit over the base's repository: the commit, without the base's name.
        "sha256:" + "cc" * 32: Image(
            "33c2a30e73472747bb32ef540c03e5bc1670e981", base, ""
        ),
    }
    found = monitor.container_versions(containers, images)
    assert found[("container", "sheppy-planner")] == (
        "ghcr.io/x/rammp-curobo:2.1.0 (aaaaaaaaaaaa), built 2026-12-05 18:07,"
        " commit c98879b9410d of RAMMP-CuRobo"
    )
    assert found[("container", "sheppy-fridge")] == (
        "ghcr.io/x/fridge_hook:dev (bbbbbbbbbbbb), built 2026-12-09 23:05"
    )
    assert found[("container", "yl-microwave_place")] == (
        "x/microwave_place:pr137 (cccccccccccc), commit 33c2a30e7347"
    )
    # An image not asked about yet: as without `images`.
    assert found[("container", "sheppy-arm")] == "ghcr.io/x/kinova:2.3.0 (dddddddddddd)"


def test_only_diagnostic_values_named_like_a_version_are_kept():
    found = monitor.diagnostic_versions(
        [
            diag(
                "kinova_gen3_node: Arm",
                fault="False",
                firmware_version="2.5.2",
                driver_uptime_s="1",
            ),
            diag("mib", fw="1.4.0", git_sha="abc123", fwd_speed="0.3", build_id="77"),
        ]
    )
    assert found == {
        ("diagnostics", "kinova_gen3_node: Arm / firmware_version"): "2.5.2",
        ("diagnostics", "mib / fw"): "1.4.0",
        ("diagnostics", "mib / git_sha"): "abc123",
        ("diagnostics", "mib / build_id"): "77",
    }


def test_a_session_starts_with_every_version_then_records_only_changes():
    v = monitor.Versions()
    v.update(
        "container",
        {("container", "sheppy-arm"): "kinova:2.3.0", ("container", "a"): "x:1"},
    )
    v.update("diagnostics", {("diagnostics", "mib / fw"): "1.4.0"})
    start = v.changes("2026-12-09/dry_run_1", WALL)
    assert [(r["change"], r["name"]) for r in start] == [
        ("start", "a"),
        ("start", "sheppy-arm"),
        ("start", "mib / fw"),
    ]
    assert v.changes("2026-12-09/dry_run_1", WALL) == []
    # A container restarted on a new image, one gone, one up; diagnostics quiet (kept).
    v.update(
        "container",
        {("container", "sheppy-arm"): "kinova:2.4.0", ("container", "b"): "y:2"},
    )
    changed = v.changes("2026-12-09/dry_run_1", WALL)
    assert [(r["change"], r["name"], r["version"]) for r in changed] == [
        ("gone", "a", "x:1"),
        ("up", "b", "y:2"),
        ("changed", "sheppy-arm", "kinova:2.4.0"),
    ]
    assert all(r["time"] == "2026-12-09T10:00:00-05:00" for r in changed)
    # A new session writes everything again.
    assert len(v.changes("2026-12-09/dry_run_2", WALL)) == 3
    assert "mib / fw" in v.text(WALL) and "kinova:2.4.0" in v.text(WALL)


def test_a_board_reflashed_between_sessions_is_a_changed_row():
    v = monitor.Versions()
    fw = monitor.firmware
    v.update(
        "firmware",
        fw.board_versions({"192.168.4.1": {"product": "RAMMP MIB", "version": "a"}}),
    )
    assert [r["name"] for r in v.changes("dry_run_1", WALL)] == [
        "RAMMP MIB (192.168.4.1)"
    ]
    v.update(
        "firmware",
        fw.board_versions({"192.168.4.1": {"product": "RAMMP MIB", "version": "b"}}),
    )
    v.update(
        "firmware",
        fw.board_versions({"192.168.4.1": {"product": "RAMMP MIB", "version": "b"}}),
    )
    assert [(r["change"], r["version"]) for r in v.changes("dry_run_1", WALL)] == [
        ("changed", "b")
    ]
    assert (
        v.text(WALL).splitlines()[2].startswith("RAMMP MIB (192.168.4.1)")
    )  # firmware first


# --- summary ----------------------------------------------------------------------------------


def test_the_summary_covers_every_part_and_says_which_recorded_nothing(tmp_path):
    session = tmp_path / "2026-12-09" / "dry_run_1"
    run = timer.Run(
        "feeding", "start_meal", WALL, 0.0, 30.0, outcome="succeeded", end=30.0
    )
    timer.write_run(tmp_path, run, "dry_run_1")
    text = monitor.summary(tmp_path)
    assert text.startswith("Tasks\n") and "feeding / start_meal" in text
    assert "Engine load: " in text and "no engine_load.csv" in text
    load.append_rows(
        session / load.CSV_NAME,
        [
            {
                "time": "t",
                "container": "sheppy-feeding",
                "engine": "feeding",
                "state": "idle",
                "cpu_pct": "2.0",
                "mem_mb": "100",
            }
        ],
    )
    (session / monitor.VERSIONS_TEXT).write_text("what was running\n")
    (session / monitor.firmware.NAME).write_text(
        '{"asked": "t", "boards": [{"ip": "192.168.4.1", "product": "RAMMP MIB", "version": "bd7af08"}]}'
    )
    text = monitor.summary(session)
    assert "Engine load\n" in text and "feeding / sheppy-feeding" in text
    assert "Versions (" in text and text.endswith("what was running\n")
    assert (
        "Firmware (" in text and "RAMMP MIB (192.168.4.1)" in text and "bd7af08" in text
    )


# --- wiring -----------------------------------------------------------------------------------


def test_the_node_runs_every_part_from_this_checkout_by_default():
    (alt,) = manifest_node()["alternatives"]
    container = alt["container"]
    assert alt["ros_node_name"] == "monitor"
    assert container["command"] == [
        "python3",
        "-u",
        "/scripts/monitor.py",
        "--out",
        "/monitor",
    ]
    volumes = container["volumes"]
    assert "../scripts:/scripts:ro" in volumes
    for script in (
        "monitor.py",
        "task_timer.py",
        "task_reasons.py",
        "engine_load.py",
        "firmware.py",
        "network_load.py",
    ):
        assert (REPO / "scripts" / script).is_file()
    assert "/home/snorlax/daily/data/monitor:/monitor" in volumes
    assert f"/sys/fs/cgroup:{load.CGROUP_ROOT}:ro" in volumes
    assert f"{load.DOCKER_SOCKET}:{load.DOCKER_SOCKET}" in volumes
    # The host's time zone: the files' times are local, not the image's UTC.
    assert "/etc/localtime:/etc/localtime:ro" in volumes
    params = alt["params"]
    assert all(params[part] is True for part in monitor.PARTS)
    assert params["idle_cpu_limit"] == load.IDLE_CPU_LIMIT
    assert params["load_interval_s"] == load.INTERVAL_S
    assert params["board_net"] == monitor.firmware.BOARD_NET
    assert params["dry_run"] is False
    # A listener: it declares no topics of its own.
    assert alt["publishes"] == []


def test_both_demo_profiles_run_the_monitor_and_no_separate_timer():
    manifest = yaml.safe_load((DECEMBER / "sheppy-manifest.yaml").read_text())
    names = {n["name"] for n in manifest["nodes"]}
    assert "task_timer" not in names and "engine_load" not in names
    for name in ("0_december_2026_demo_launch", "0_december_2026_demo_launch_dev"):
        profile = yaml.safe_load((DECEMBER / "profiles" / f"{name}.yaml").read_text())
        assert profile["selections"]["monitor"] == "monitor_docker", name
    # The pinned demo launch is for official dry runs; the dev one records sessions.
    demo = yaml.safe_load(
        (DECEMBER / "profiles" / "0_december_2026_demo_launch.yaml").read_text()
    )
    assert demo["overrides"]["monitor"]["dry_run"] is True
    dev = yaml.safe_load(
        (DECEMBER / "profiles" / "0_december_2026_demo_launch_dev.yaml").read_text()
    )
    assert "monitor" not in dev.get("overrides", {})


def test_the_host_script_runs_the_manifests_container_under_sheppys_name():
    """`start` must be the node sheppy would start, so a later `sheppy up` replaces it."""
    script = SH.read_text()
    container = manifest_node()["alternatives"][0]["container"]
    assert f"image={container['image']}\n" in script
    assert "name=sheppy-monitor\n" in script
    for key, value in container["environment"].items():
        assert f"-e {key}={value}" in script
    for flag in (
        "--network host",
        "--ipc host",
        "--pid host",
        "--cap-add SYS_PTRACE",
        "python3 -u /scripts/monitor.py --out /monitor",
    ):
        assert flag in script
    for mount in (
        ":/etc/cyclonedds/robot.xml:ro",
        '"$here:/scripts:ro"',
        "/var/run/docker.sock:/var/run/docker.sock",
        "/sys/fs/cgroup:/host_cgroup:ro",
        '"$data:/monitor"',
        "/etc/localtime:/etc/localtime:ro",
    ):
        assert mount in script
    assert (
        len(container["volumes"]) == script.count(" -v ") - 1
    )  # as_container's is the other
    assert SH.stat().st_mode & 0o111


def test_the_host_script_labels_sessions_as_the_monitor_does(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    # `ps` lists a container only while tmp_path/up exists; `logs` shows the monitor started.
    (fake / "docker").write_text(
        "#!/bin/sh\n"
        f"case $1 in ps) [ ! -e {tmp_path}/up ] || echo abc ;;"
        ' logs) echo "monitor: session session_1" ;; esac\n'
    )
    (fake / "docker").chmod(0o755)
    data = tmp_path / "monitor"
    data.mkdir()
    (data / "label").write_text("")
    (data / "recording").write_text("on\n")
    env = {
        "PATH": f"{fake}:/usr/bin:/bin",
        "MONITOR_DIR": str(data),
        "HOME": str(tmp_path),
    }

    def run(*args):
        return subprocess.run([str(SH), *args], env=env, capture_output=True, text=True)

    def label_after(*args):
        assert run(*args).returncode == 0
        return monitor.read_label(data)

    for text in ("  Tuesday 8b ", "../../etc", "ok-1.2_z", "dry run 2"):
        assert label_after("label", text) == monitor.read_label_text(text)
        # Read as the monitor reads it: the label, and the day the session began.
        assert monitor.read_session(data) == (
            monitor.read_label_text(text),
            monitor.today(),
        )
    assert run("stop").returncode == 0 and not monitor.recording(data)

    # The monitor already up: `start` and a bare `label` begin the day's next session_<n>.
    (tmp_path / "up").write_text("")
    today = data / monitor.today()
    assert label_after("start") == "session_1" and monitor.recording(data)
    assert label_after("start") == "session_1"  # nothing was recorded in it
    (today / "session_1").mkdir(parents=True)
    assert label_after("start") == "session_2"
    (today / "session_2").mkdir()
    assert label_after("label") == "session_3"
    # `dry-run`: the day's next dry_run_<n>, numbered apart from the sessions.
    assert label_after("dry-run") == "dry_run_1" and monitor.recording(data)
    (today / "dry_run_1").mkdir()
    assert label_after("dry-run") == "dry_run_2"
    assert label_after("start", "dry run 7") == "dry_run_7"
    (today / "session_2" / "task_times.csv").write_text("h\n1\n2\n")
    (today / "session_2" / "idle_alerts.txt").write_text("over\nback under\nover\n")
    status = run("status").stdout
    assert "recording stopped" not in status
    assert "session_2: 2 tasks, 2 idle-load alerts" in status
    assert f"(began {monitor.today()})" in status

    # Renaming the session being recorded carries on under the new name, in its own day,
    # even when that day is not today (a session past midnight).
    (data / "2026-12-08" / "dry_run_2").mkdir(parents=True)
    monitor.write_session(data, "dry_run_2", "2026-12-08")
    (fake / "docker").write_text(
        "#!/bin/sh\n"
        f"case $1 in ps) [ ! -e {tmp_path}/up ] || echo abc ;;"
        ' logs) echo "monitor: session session_1" ;;'
        # as_container's `run` runs its command here, on tmp_path's folder.
        ' run) case "$*" in *--entrypoint*) for a; do last=$a; done;'
        f' sh -c "$(printf %s "$last" | sed "s#/monitor#{data}#g")" ;; esac ;; esac\n'
    )
    renamed = run("rename", "dry_run_2", "dry_run_1", "2026-12-08")
    assert renamed.returncode == 0, renamed.stderr
    assert (data / "2026-12-08" / "dry_run_1").is_dir()
    assert monitor.read_session(data) == ("dry_run_1", "2026-12-08")

    # Not up: `start` runs the container, which names the session itself (a fake here).
    monitor.write_session(data, "dry_run_7", monitor.today())
    (tmp_path / "up").unlink()
    assert label_after("start") == "dry_run_7"

    assert run("rename", "nope", "x").returncode == 1
    assert run("bogus").returncode == 2
    for args in (("help",), ("--help",), ("-h",), ()):
        shown = run(*args)
        assert shown.returncode == 0 and shown.stdout.startswith("Usage: monitor.sh")
        for command in (
            "start",
            "dry-run",
            "stop",
            "label",
            "rename",
            "status",
            "summary",
            "publish",
            "help",
        ):
            assert f"\n  {command}" in shown.stdout
    assert "Unknown command 'bogus'" in run("bogus").stderr


def test_publish_builds_the_page_from_the_robots_own_records(tmp_path):
    """`publish` runs monitor_publish.sh --here on the monitor's folder and the task timer's."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "monitor.sh").write_text(SH.read_text())
    (scripts / "monitor.sh").chmod(0o755)
    (scripts / "monitor_publish.sh").write_text(
        '#!/bin/sh\necho "$@ $MONITOR_ROBOT_DIRS"\n'
    )
    (scripts / "monitor_publish.sh").chmod(0o755)
    data = tmp_path / "data" / "monitor"
    env = {"PATH": "/usr/bin:/bin", "MONITOR_DIR": str(data), "HOME": str(tmp_path)}
    ran = subprocess.run(
        [str(scripts / "monitor.sh"), "publish"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == f"--here {data} {data.parent}/task_times\n"


@pytest.mark.parametrize("command", [["summary", "--help"], ["next-label", "--help"]])
def test_the_commands_that_need_no_ros_run_with_plain_python(command):
    shown = subprocess.run(
        ["python3", str(REPO / "scripts" / "monitor.py"), *command],
        capture_output=True,
        text=True,
    )
    assert shown.returncode == 0, shown.stderr
