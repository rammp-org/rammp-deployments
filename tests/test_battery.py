"""The battery log: the logger's files, the report's statistics, and the host scripts' wiring.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_battery.py -q

No ROS: battery_logger.py imports rclpy only in main(), and the host script is checked as text.
"""

from __future__ import annotations

import csv
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
