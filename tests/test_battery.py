"""The battery log: the logger's files, the report's statistics, and the host scripts' wiring.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_battery.py -q

No ROS: battery_logger.py imports rclpy only in main(), and the host script is checked as text.
"""

from __future__ import annotations

import csv
import json
import re
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import load_script

REPO = Path(__file__).resolve().parent.parent
HOSTS = REPO / "december_2026" / "config" / "hosts" / "jetson-agx-orin"
EST = timezone(timedelta(hours=-5))

logger = load_script("battery_logger")
report = load_script("battery_report")


# ------------------------------------------------------------------ logger


def test_logger_starts_a_file_per_local_day_with_one_header(tmp_path):
    files = logger.DayFiles(tmp_path)
    before = datetime(2026, 11, 30, 23, 59, 59, tzinfo=EST)
    after = before + timedelta(seconds=2)
    for when in (before, before, after):
        files.write(when, logger.format_row(when, 1, 0, 46.4))
    files.close()
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "2026-11-30.csv",
        "2026-12-01.csv",
    ]
    lines = (tmp_path / "2026-11-30.csv").read_text().splitlines()
    assert lines[0] == ",".join(logger.COLUMNS)
    assert len(lines) == 3


def test_logger_appends_to_an_existing_day_without_a_second_header(tmp_path):
    when = datetime(2026, 11, 30, 9, 0, tzinfo=EST)
    for _ in range(2):  # two container starts on the same day
        files = logger.DayFiles(tmp_path)
        files.write(when, logger.format_row(when, 1, 0, 46.4))
        files.close()
    lines = (tmp_path / "2026-11-30.csv").read_text().splitlines()
    assert [ln for ln in lines if ln.startswith("time_local")] == [lines[0]]
    assert len(lines) == 3


def test_logger_row_is_what_the_report_reads(tmp_path):
    when = datetime(2026, 11, 30, 9, 0, 0, 250000, tzinfo=EST)
    files = logger.DayFiles(tmp_path)
    files.write(when, logger.format_row(when, 1764511200, 500_000_000, 46.444))
    files.close()
    row = next(csv.DictReader(open(tmp_path / "2026-11-30.csv")))
    assert row["voltage_v"] == "46.44"
    assert row["mib_stamp_s"] == "1764511200.500"
    sample = report.parse_row(row)
    assert sample.t == pytest.approx(when.timestamp())
    assert sample.local == when


def control_msg(estopped=False, sec=1764511200, nanosec=250_000_000):
    """A stand-in for rammp_common_interfaces/msg/ControlStatus, as the MIB fills it."""
    return SimpleNamespace(
        header=SimpleNamespace(stamp=SimpleNamespace(sec=sec, nanosec=nanosec)),
        arbitration_enabled=True,
        estopped=estopped,
        owned=True,
        owner_id="joystick",
        generation=7,
        rejected_count=3,
    )


def test_control_record_has_the_message_and_its_receive_time():
    when = datetime(2026, 12, 3, 12, 0, 0, 500000, tzinfo=EST)
    record = logger.control_record(when, control_msg(estopped=True))
    assert record == {
        "time_local": "2026-12-03T12:00:00.500-05:00",
        "unix_s": round(when.timestamp(), 3),
        "mib_stamp_s": 1764511200.25,
        "arbitration_enabled": True,
        "estopped": True,
        "owned": True,
        "owner_id": "joystick",
        "generation": 7,
        "rejected_count": 3,
    }
    assert json.loads(json.dumps(record)) == record


def test_control_file_is_written_whole_and_at_most_once_a_second(tmp_path):
    path = tmp_path / logger.CONTROL_FILE
    latest = logger.LatestFile(path)
    assert latest.offer({"estopped": False, "n": 1}, 100.0)
    assert not latest.offer({"estopped": True, "n": 2}, 100.4)  # held
    assert json.loads(path.read_text())["n"] == 1
    assert not latest.flush(100.9)
    assert latest.flush(101.0)  # the timer tick writes the held one
    assert json.loads(path.read_text()) == {"estopped": True, "n": 2}
    assert not latest.flush(105.0)  # nothing new
    assert not latest.tmp.exists()
    assert [p.name for p in tmp_path.iterdir()] == [logger.CONTROL_FILE]


def test_control_file_replaces_the_last_one_in_one_rename(tmp_path, monkeypatch):
    path = tmp_path / logger.CONTROL_FILE
    path.write_text('{"n": 0}\n')
    renames = []
    real = logger.os.replace

    def spy(src, dst):
        # The new file is complete before it takes the name; the old one is whole until then.
        assert json.loads(Path(src).read_text()) == {"n": 1}
        assert json.loads(Path(dst).read_text()) == {"n": 0}
        renames.append((Path(src).name, Path(dst).name))
        real(src, dst)

    monkeypatch.setattr(logger.os, "replace", spy)
    logger.LatestFile(path).offer({"n": 1}, 0.0)
    assert renames == [(logger.CONTROL_FILE + ".tmp", logger.CONTROL_FILE)]


class FakeNode:
    def __init__(self):
        self.subscriptions = []
        self.timers = []
        self.warnings = []
        self.errors = []

    def create_subscription(self, msg_type, topic, callback, qos):
        self.subscriptions.append((msg_type, topic, callback, qos))

    def create_timer(self, period, callback):
        self.timers.append((period, callback))

    def get_logger(self):
        return SimpleNamespace(
            info=lambda *_: None, error=self.errors.append, warning=self.warnings.append
        )

    def destroy_node(self):
        pass


@pytest.fixture
def fake_ros(monkeypatch):
    """Just enough rclpy for main() to subscribe and return: spin() raises KeyboardInterrupt."""
    node = FakeNode()
    rclpy = types.ModuleType("rclpy")
    rclpy.init = lambda: None
    rclpy.ok = lambda: False
    rclpy.create_node = lambda name: node

    def spin(_):
        raise KeyboardInterrupt

    rclpy.spin = spin
    executors = types.ModuleType("rclpy.executors")
    executors.ExternalShutdownException = RuntimeError
    qos = types.ModuleType("rclpy.qos")
    qos.QoSProfile = lambda **kw: kw
    qos.ReliabilityPolicy = SimpleNamespace(
        RELIABLE="reliable", BEST_EFFORT="best_effort"
    )
    qos.DurabilityPolicy = SimpleNamespace(VOLATILE="volatile")
    sensor = types.ModuleType("sensor_msgs.msg")
    sensor.BatteryState = "BatteryState"
    for name, module in {
        "rclpy": rclpy,
        "rclpy.executors": executors,
        "rclpy.qos": qos,
        "sensor_msgs": types.ModuleType("sensor_msgs"),
        "sensor_msgs.msg": sensor,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(logger.signal, "signal", lambda *_: None)
    return node


def fake_interfaces(monkeypatch):
    msgs = types.ModuleType("rammp_common_interfaces.msg")
    msgs.ControlStatus = "ControlStatus"
    package = types.ModuleType("rammp_common_interfaces")
    monkeypatch.setitem(sys.modules, "rammp_common_interfaces", package)
    monkeypatch.setitem(sys.modules, "rammp_common_interfaces.msg", msgs)


def run_main(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["battery_logger.py", "--dir", str(tmp_path)])
    assert logger.main() == 0


def test_logger_logs_the_battery_alone_without_the_interfaces(
    fake_ros, monkeypatch, tmp_path
):
    # None in sys.modules makes the import raise ImportError, as with no interfaces sourced.
    monkeypatch.setitem(sys.modules, "rammp_common_interfaces", None)
    monkeypatch.setitem(sys.modules, "rammp_common_interfaces.msg", None)
    run_main(monkeypatch, tmp_path)
    (battery,) = fake_ros.subscriptions
    assert battery[:2] == ("BatteryState", "/base/battery_state")
    assert battery[3]["reliability"] == "reliable"
    assert "/base/control_status" in fake_ros.warnings[0]
    assert fake_ros.timers == []


def test_logger_keeps_the_latest_control_status_with_the_interfaces(
    fake_ros, monkeypatch, tmp_path
):
    fake_interfaces(monkeypatch)
    run_main(monkeypatch, tmp_path)
    battery, control = fake_ros.subscriptions
    assert battery[:2] == ("BatteryState", "/base/battery_state")
    assert control[:2] == ("ControlStatus", "/base/control_status")
    assert control[3] == {
        "depth": 1,
        "reliability": "best_effort",
        "durability": "volatile",
    }
    assert fake_ros.warnings == []
    control[2](control_msg(estopped=True))
    written = json.loads((tmp_path / logger.CONTROL_FILE).read_text())
    assert written["estopped"] is True and written["owner_id"] == "joystick"
    ((period, tick),) = fake_ros.timers
    assert period == logger.CONTROL_WRITE_EVERY_S
    tick()


def test_logger_survives_a_failed_control_write(fake_ros, monkeypatch, tmp_path):
    fake_interfaces(monkeypatch)
    run_main(monkeypatch, tmp_path)
    (tmp_path / logger.CONTROL_FILE).mkdir()  # os.replace onto a directory fails
    _, control = fake_ros.subscriptions
    control[2](control_msg())  # must not raise into the executor
    assert "control status not written" in fake_ros.errors[0]


# ------------------------------------------------------------------ report


def write_log(
    path: Path, start: datetime, seconds: float, v0: float, volts_per_hour: float
) -> None:
    """A logger-format file: 2 Hz from `start`, a linear discharge."""
    new = not path.exists()
    with open(path, "a") as f:
        if new:
            f.write(",".join(logger.COLUMNS) + "\n")
        for i in range(int(seconds * 2)):
            t = start + timedelta(seconds=i / 2)
            v = v0 - volts_per_hour * (i / 2) / 3600
            f.write(logger.format_row(t, int(t.timestamp()), 0, v))


@pytest.fixture
def logs(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    day1 = d / "2026-11-28.csv"
    write_log(day1, datetime(2026, 11, 28, 9, 0, tzinfo=EST), 3600, 50.0, 1.0)
    write_log(day1, datetime(2026, 11, 28, 14, 0, tzinfo=EST), 30, 49.0, 0.0)  # a blip
    # One run across midnight, split over two files the way the logger splits it.
    start = datetime(2026, 11, 28, 23, 30, tzinfo=EST)
    write_log(day1, start, 1800, 49.0, 2.0)
    write_log(d / "2026-11-29.csv", start + timedelta(minutes=30), 1800, 48.0, 2.0)
    return d


def test_report_splits_runs_on_gaps_and_joins_across_midnight(logs):
    loaded = report.load([logs])
    runs = report.split_runs(loaded.samples)
    assert [round(r.duration_s / 60) for r in runs] == [60, 0, 60]
    assert runs[2].start.date() != runs[2].end.date()


def test_report_statistics(logs):
    loaded = report.load([logs])
    runs = [
        r for r in report.split_runs(loaded.samples) if r.duration_s >= report.MIN_RUN_S
    ]
    first, night = runs
    assert first.drop_per_hour == pytest.approx(1.0, abs=0.05)
    assert night.drop_per_hour == pytest.approx(2.0, abs=0.05)
    assert first.v_start == pytest.approx(50.0, abs=0.02)
    days = report.on_time_per_day(loaded.samples)
    assert days["2026-11-28"] == pytest.approx(3600 + 30 + 1800, abs=5)
    assert days["2026-11-29"] == pytest.approx(1800, abs=5)


def test_report_sag_does_not_set_low_or_ends(tmp_path):
    path = tmp_path / "2026-11-30.csv"
    write_log(path, datetime(2026, 11, 30, 9, 0, tzinfo=EST), 1200, 48.0, 0.0)
    rows = path.read_text().splitlines()
    # A 1 s sag of 3 V under a move, mid-run.
    for i in range(1000, 1002):
        parts = rows[i].split(",")
        parts[3] = "45.00"
        rows[i] = ",".join(parts)
    path.write_text("\n".join(rows) + "\n")
    (run,) = report.split_runs(report.load([path]).samples)
    assert run.v_low == pytest.approx(48.0)


def test_report_flags_a_rising_run_and_leaves_it_out_of_the_mean_rate(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    write_log(d / "a.csv", datetime(2026, 11, 30, 9, 0, tzinfo=EST), 1800, 46.0, -3.0)
    write_log(d / "a.csv", datetime(2026, 11, 30, 12, 0, tzinfo=EST), 1800, 48.0, 1.0)
    loaded = report.load([d])
    runs = report.split_runs(loaded.samples)
    assert runs[0].note and not runs[1].note
    s = report.summary(runs, [], report.on_time_per_day(loaded.samples), loaded)
    assert s["mean_drop_v_per_h"] == pytest.approx(1.0, abs=0.05)
    assert s["rate_runs"] == 1


def test_report_drops_duplicates_bad_rows_and_other_csvs(logs, tmp_path):
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "2026-11-28.csv").write_text(
        (logs / "2026-11-28.csv").read_text() + "junk,row,,\n"
    )
    (copy / "runs.csv").write_text("run,start\n1,2026-11-28 09:00\n")
    once = report.load([logs])
    twice = report.load([logs, copy])
    assert len(twice.samples) == len(once.samples)
    assert twice.bad_rows == 1
    assert twice.other_files == 1


def test_report_html_is_one_working_page(logs, tmp_path):
    out = tmp_path / "report.html"
    assert (
        report.main(
            [str(logs), "-o", str(out), "--runs-csv", str(tmp_path / "runs.csv")]
        )
        == 0
    )
    page = out.read_text()
    # ax-charts.js has "</script>" in a comment; inlined unescaped it ends the tag early.
    assert page.count("</script>") == 2
    assert "Run 2" in page and "Run 3" not in page  # the blip is left out
    assert len(list(csv.DictReader(open(tmp_path / "runs.csv")))) == 2


def test_report_with_no_logs(tmp_path):
    out = tmp_path / "report.html"
    assert report.main([str(tmp_path), "-o", str(out)]) == 0
    assert "No runs in these logs." in out.read_text()


def test_nice_ticks_cover_the_range():
    ticks = report.nice_ticks(45.6, 50.8)
    assert ticks[0] <= 45.6 and ticks[-1] >= 50.8
    assert 3 <= len(ticks) <= 7


# ------------------------------------------------------------------ host scripts


def test_battery_log_is_a_host_service_on_the_fleets_dds():
    script = (HOSTS / "battery_log.sh").read_text()
    assert "docker" not in script
    assert "Environment=RMW_IMPLEMENTATION=rmw_cyclonedds_cpp" in script
    assert "Environment=CYCLONEDDS_URI=file://$HOST_DDS,file://$ROBOT_DDS" in script
    assert "HOST_DDS=$ROOT/december_2026/config/dds/cyclonedds-host.xml" in script
    assert (
        "ROBOT_DDS=$ROOT/december_2026/config/robots/current/cyclonedds.xml" in script
    )
    assert "Restart=always" in script and "KillSignal=SIGINT" in script
    # Any sudoer installs it; it runs as the checkout's owner.
    assert 'RUN_USER=$(stat -c %U "$ROOT")' in script and "User=$RUN_USER" in script


def test_host_dds_config_is_the_images_and_names_no_interface():
    xml = (
        REPO / "december_2026" / "config" / "dds" / "cyclonedds-host.xml"
    ).read_text()
    body = re.sub(r"<!--.*?-->", "", xml, flags=re.S)
    assert "<AllowMulticast>spdp</AllowMulticast>" in body
    assert "<ParticipantIndex>none</ParticipantIndex>" in body
    assert "NetworkInterface" not in body  # the robot's file names it


def test_battery_log_sources_the_interfaces_only_when_they_are_there():
    script = (HOSTS / "battery_log.sh").read_text()
    assert (
        "INTERFACES_SETUP=${INTERFACES_SETUP:-/home/snorlax/rammp-interfaces-ros2/install/setup.bash}"
        in script
    )
    # A missing or broken workspace must not stop the battery log.
    assert (
        "source /opt/ros/$ROS_DISTRO/setup.bash && "
        "{ [ ! -f $INTERFACES_SETUP ] || source $INTERFACES_SETUP || true; } && exec python3"
        in script
    )


def test_battery_log_runs_the_logger_with_the_report():
    script = (HOSTS / "battery_log.sh").read_text()
    assert (
        "exec python3 $ROOT/scripts/battery_logger.py --dir $LOG_DIR --report $LOG_DIR/report.html"
        in script
    )
    assert (REPO / "scripts" / "battery_logger.py").exists()
    # The logger finds the report script next to itself.
    assert logger.REPORT_SCRIPT == REPO / "scripts" / "battery_report.py"


def test_logger_rebuilds_the_report_into_place(logs, tmp_path):
    page = tmp_path / "report.html"
    runner = logger.ReportRunner(logs, page)
    assert runner.start()
    assert not runner.start()  # one at a time
    runner.proc.wait(timeout=60)
    assert runner.poll() == 0
    assert page.exists() and not runner.tmp.exists()
    assert "Chair battery" in page.read_text()


def test_logger_keeps_the_last_report_when_a_rebuild_fails(tmp_path):
    page = tmp_path / "report.html"
    page.write_text("last good")
    runner = logger.ReportRunner(tmp_path / "missing", page)
    runner.start()
    runner.proc.wait(timeout=60)
    assert runner.poll() not in (0, None)
    assert page.read_text() == "last good"
    assert runner.last_error
