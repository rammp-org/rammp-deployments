#!/usr/bin/env python3
"""Append the chair battery's voltage to one CSV per calendar day.

    python3 battery_logger.py --dir /logs [--report /logs/report.html]

Subscribes to the MIB's /base/battery_state (sensor_msgs/BatteryState, RAMMP-mib-fw#91) and appends
every sample to <dir>/<YYYY-MM-DD>.csv, the day in this host's local time. Runs on the Jetson's own
ROS 2 as a systemd service, which december_2026/config/hosts/jetson-agx-orin/battery_log.sh installs;
scripts/battery_report.py reads the files.

Columns:
  time_local    when this host received the sample, ISO 8601 with the UTC offset
  unix_s        the same instant, seconds since 1970 (what the report sorts and splits on)
  mib_stamp_s   the message's header stamp: the MIB's clock, synced to this host over SNTP
  voltage_v     the battery voltage the MIB read from its MCP266 controllers

A file gets the header when it is created. Every line is flushed, and the file is fsynced every
FSYNC_INTERVAL_S: turning the chair off can take this host's power with it.

It also keeps the MIB's latest /base/control_status (rammp_common_interfaces/msg/ControlStatus) in
<dir>/control_status.json, so a reader on this host (the demo dashboard, over ssh) gets the base's
control state without starting a ROS 2 node of its own: every short-lived participant makes each node
on the chair's network discover it and swap endpoint lists. The file holds one JSON object, the
latest message's fields plus when this host received it (time_local, unix_s, as in the CSV) and its
header stamp (mib_stamp_s). It is written at most every CONTROL_WRITE_EVERY_S, beside its final name
and renamed into place. The MIB publishes the topic on change and every second, so a file whose
unix_s is more than a few seconds old means no control status is arriving. Without the interfaces
package (rammp-interfaces-ros2 not sourced), the logger logs a warning and logs the battery alone.

With --report, it also rebuilds battery_report.py's page from every log in --dir at start and every
--report-every seconds, in a child process so a slow report never holds up a sample. The page is
written next to its final name and renamed into place, so a reader never sees half of one.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

COLUMNS = ("time_local", "unix_s", "mib_stamp_s", "voltage_v")
FSYNC_INTERVAL_S = 5.0
REPORT_EVERY_S = 3600.0
TOPIC = "/base/battery_state"
REPORT_SCRIPT = Path(__file__).resolve().with_name("battery_report.py")
CONTROL_TOPIC = "/base/control_status"
CONTROL_FILE = "control_status.json"
CONTROL_WRITE_EVERY_S = 1.0


def day_path(log_dir: Path, when: datetime) -> Path:
    """The file a sample received at `when` (local time) belongs in."""
    return log_dir / f"{when:%Y-%m-%d}.csv"


def format_row(
    when: datetime, stamp_sec: int, stamp_nanosec: int, voltage: float
) -> str:
    """One CSV line, newline included. `when` must be timezone-aware."""
    return (
        f"{when.isoformat(timespec='milliseconds')},{when.timestamp():.3f},"
        f"{stamp_sec + stamp_nanosec * 1e-9:.3f},{voltage:.2f}\n"
    )


class DayFiles:
    """Appends lines to the day's file, opening the next one at local midnight."""

    def __init__(self, log_dir: Path):
        self.log_dir = log_dir
        self.path: Path | None = None
        self.file = None
        self.last_fsync = 0.0

    def write(self, when: datetime, line: str) -> None:
        path = day_path(self.log_dir, when)
        if path != self.path:
            self.close()
            new = not path.exists() or path.stat().st_size == 0
            self.file = open(path, "a", encoding="ascii")  # noqa: SIM115 -- held open across samples
            self.path = path
            if new:
                self.file.write(",".join(COLUMNS) + "\n")
        self.file.write(line)
        self.file.flush()
        if when.timestamp() - self.last_fsync >= FSYNC_INTERVAL_S:
            os.fsync(self.file.fileno())
            self.last_fsync = when.timestamp()

    def close(self) -> None:
        if self.file is not None:
            self.file.flush()
            os.fsync(self.file.fileno())
            self.file.close()
            self.file = None
            self.path = None


def control_record(when: datetime, msg) -> dict:
    """The JSON object for one ControlStatus received at `when` (timezone-aware)."""
    stamp = msg.header.stamp
    return {
        "time_local": when.isoformat(timespec="milliseconds"),
        "unix_s": round(when.timestamp(), 3),
        "mib_stamp_s": round(stamp.sec + stamp.nanosec * 1e-9, 3),
        "arbitration_enabled": bool(msg.arbitration_enabled),
        "estopped": bool(msg.estopped),
        "owned": bool(msg.owned),
        "owner_id": str(msg.owner_id),
        "generation": int(msg.generation),
        "rejected_count": int(msg.rejected_count),
    }


class LatestFile:
    """Keeps the newest record in one JSON file, rewritten at most every `every_s`.

    A record offered sooner is held, and the next offer or flush() after the interval writes it, so
    the file never lags the newest record by much more than `every_s` while flush() is called that
    often. Each write goes beside the file and is renamed over it, so a reader sees a whole file.
    """

    def __init__(self, path: Path, every_s: float = CONTROL_WRITE_EVERY_S):
        self.path = path
        self.tmp = path.with_name(path.name + ".tmp")
        self.every_s = every_s
        self.held: dict | None = None
        self.last_write = float("-inf")

    def offer(self, record: dict, now_s: float) -> bool:
        """Hold `record` as the newest, and write it if the interval is up. True if written.
        `now_s` is a monotonic clock, so a wall-clock step (SNTP at boot) cannot stall writes."""
        self.held = record
        return self.flush(now_s)

    def flush(self, now_s: float) -> bool:
        """Write the held record if there is one and the interval is up. True if written."""
        if self.held is None or now_s - self.last_write < self.every_s:
            return False
        self.tmp.write_text(
            json.dumps(self.held, sort_keys=True) + "\n", encoding="ascii"
        )
        os.replace(self.tmp, self.path)
        self.held = None
        self.last_write = now_s
        return True


class ReportRunner:
    """Rebuilds the report in a child process, one at a time."""

    def __init__(self, log_dir: Path, report: Path):
        self.log_dir = log_dir
        self.report = report
        self.tmp = report.with_name(report.name + ".tmp")
        self.proc: subprocess.Popen | None = None
        self.last_error = ""

    def start(self) -> bool:
        """Start a rebuild unless one is running. False if one was."""
        if self.proc is not None and self.poll() is None:
            return False
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(REPORT_SCRIPT),
                str(self.log_dir),
                "-o",
                str(self.tmp),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        return True

    def poll(self) -> int | None:
        """The finished rebuild's exit code (its page moved into place on 0), or None while it runs
        or when none has been started."""
        if self.proc is None or self.proc.poll() is None:
            return None
        code = self.proc.returncode
        if code == 0:
            os.replace(self.tmp, self.report)
        self.last_error = "" if code == 0 else (self.proc.stderr.read() or "").strip()
        self.proc.stderr.close()
        self.proc = None
        return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dir", type=Path, required=True, help="where the daily CSVs go"
    )
    parser.add_argument("--topic", default=TOPIC)
    parser.add_argument(
        "--report", type=Path, help="rebuild battery_report.py's page here"
    )
    parser.add_argument(
        "--report-every", type=float, default=REPORT_EVERY_S, help="seconds"
    )
    parser.add_argument("--control-topic", default=CONTROL_TOPIC)
    parser.add_argument(
        "--control-file",
        type=Path,
        help=f"the latest control status (default: <dir>/{CONTROL_FILE})",
    )
    args = parser.parse_args()
    args.dir.mkdir(parents=True, exist_ok=True)

    # Imported here so the tests can load this file without ROS.
    import rclpy
    from rclpy.executors import ExternalShutdownException
    from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
    from sensor_msgs.msg import BatteryState

    files = DayFiles(args.dir)

    def on_sample(msg: BatteryState) -> None:
        now = datetime.now().astimezone()
        line = format_row(
            now, msg.header.stamp.sec, msg.header.stamp.nanosec, msg.voltage
        )
        files.write(now, line)

    def stop(*_: object) -> None:
        raise KeyboardInterrupt

    # systemd stops it with SIGINT (battery_log.sh sets KillSignal); SIGTERM too, to be safe.
    signal.signal(signal.SIGTERM, stop)
    rclpy.init()
    node = rclpy.create_node("battery_logger")
    # Reliable, volatile: the MIB's writer is reliable, and a late start should not replay history.
    qos = QoSProfile(
        depth=10,
        reliability=ReliabilityPolicy.RELIABLE,
        durability=DurabilityPolicy.VOLATILE,
    )
    node.create_subscription(BatteryState, args.topic, on_sample, qos)
    node.get_logger().info(f"logging {args.topic} to {args.dir}/<date>.csv")
    try:
        from rammp_common_interfaces.msg import ControlStatus
    except ImportError as exc:
        # The battery log does not need it: battery_log.sh sources rammp-interfaces-ros2 when present.
        node.get_logger().warning(
            f"not keeping {args.control_topic}: {exc} (source rammp-interfaces-ros2)"
        )
    else:
        latest = LatestFile(args.control_file or args.dir / CONTROL_FILE)
        log = node.get_logger()

        def keep(write) -> None:
            # A failed write (disk full) costs the control file, never the battery log.
            try:
                write()
            except OSError as exc:
                log.error(f"control status not written: {exc}")

        def on_control(msg: ControlStatus) -> None:
            record = control_record(datetime.now().astimezone(), msg)
            keep(lambda: latest.offer(record, time.monotonic()))

        # Best effort, depth 1: only the newest matters, and it is published again every second.
        control_qos = QoSProfile(
            depth=1,
            reliability=ReliabilityPolicy.BEST_EFFORT,
            durability=DurabilityPolicy.VOLATILE,
        )
        node.create_subscription(
            ControlStatus, args.control_topic, on_control, control_qos
        )
        # A message held back by the interval is written by the next tick, not the next message.
        node.create_timer(
            CONTROL_WRITE_EVERY_S, lambda: keep(lambda: latest.flush(time.monotonic()))
        )
        log.info(f"keeping {args.control_topic} in {latest.path}")
    if args.report:
        runner = ReportRunner(args.dir, args.report)
        log = node.get_logger()

        def check_report() -> None:
            code = runner.poll()
            if code == 0:
                log.info(f"report rebuilt: {args.report}")
            elif code is not None:
                log.error(f"report failed ({code}): {runner.last_error[-500:]}")

        runner.start()
        node.create_timer(args.report_every, runner.start)
        node.create_timer(10.0, check_report)
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        files.close()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
