#!/usr/bin/env python3
"""Append the chair battery's voltage to one CSV per calendar day.

    python3 battery_logger.py --dir /logs

Subscribes to the MIB's /base/battery_state (sensor_msgs/BatteryState, RAMMP-mib-fw#91) and appends
every sample to <dir>/<YYYY-MM-DD>.csv, the day in this host's local time. Runs on the Jetson inside
the rammp-tools image, started and kept running by
december_2026/config/hosts/jetson-agx-orin/battery_log.sh; scripts/battery_report.py reads the files.

Columns:
  time_local    when this host received the sample, ISO 8601 with the UTC offset
  unix_s        the same instant, seconds since 1970 (what the report sorts and splits on)
  mib_stamp_s   the message's header stamp: the MIB's clock, synced to this host over SNTP
  voltage_v     the battery voltage the MIB read from its MCP266 controllers

A file gets the header when it is created. Every line is flushed, and the file is fsynced every
FSYNC_INTERVAL_S: turning the chair off can take this host's power with it.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from datetime import datetime
from pathlib import Path

COLUMNS = ("time_local", "unix_s", "mib_stamp_s", "voltage_v")
FSYNC_INTERVAL_S = 5.0
TOPIC = "/base/battery_state"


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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dir", type=Path, required=True, help="where the daily CSVs go"
    )
    parser.add_argument("--topic", default=TOPIC)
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

    # docker stop sends SIGINT (battery_log.sh sets --stop-signal); SIGTERM too, to be safe.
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
