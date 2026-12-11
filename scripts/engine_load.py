#!/usr/bin/env python3
"""Each capability engine's compute: the CPU and memory of every container serving an engine,
and whether that engine was idle or running a task at the time.

    python3 scripts/engine_load.py summary /home/snorlax/daily/data/monitor/2026-12-09/dry_run_2

The engine_load part of scripts/monitor.py (the manifest's monitor node), which feeds
EngineLoad each engine's /<engine>/status, the container list from the Docker API and each
container's cgroup usage. It reads, and nothing else.

A container serves an engine when its name, after the first "-", is the engine's name
(sheppy-fridge, claude-button_press, fridge_peering_mode), or else when its image is named
after it (.../microwave_grab:<tag> -> microwave_grab, .../rammp-feeding:<tag> -> feeding).
Every container serving an engine counts, so a test copy someone started beside
sheppy's is watched too. Two containers serving one engine publish the same status topic,
so neither's state can be told apart: now.txt marks them "shared".

Every INTERVAL_S, for each such container: its CPU over the interval (percent of one core,
as `docker stats` gives it: 100 is a whole core), its memory (as `docker stats`: without the
inactive page cache), and its engine's state over the interval: "idle" when every status
in it said idle, the busier state ("executing", "paused", ...) when any said otherwise, and
"unknown" when no status came for LOST_AFTER_S.

An idle engine is too busy when its mean CPU over its last ALERT_WINDOW_S, all of them
idle, is above the limit (percent of one core). That gives an alert line once as it goes over
and once as it comes back under.

In the monitor's session folder, <out>/<YYYY-MM-DD>/<label>/:
    engine_load.csv    a row per container per interval (time, container, engine, state,
                       cpu_pct, mem_mb)
    idle_alerts.txt    the over / back-under lines

`summary` needs no ROS: plain Python on the CSVs in the folder it is given and under it.
"""

from __future__ import annotations

import argparse
import csv
import http.client
import json
import socket
import statistics
import sys
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

FIELDS = ("time", "container", "engine", "state", "cpu_pct", "mem_mb")
CSV_NAME = "engine_load.csv"
ALERTS_NAME = "idle_alerts.txt"

INTERVAL_S = 5.0
# An engine publishes its status every second: this long without one and its state is unknown.
LOST_AFTER_S = 5.0
# An idle engine's CPU is judged over this long, all of it idle.
ALERT_WINDOW_S = 60.0
# Percent of one core an idle engine may use, on average over ALERT_WINDOW_S.
IDLE_CPU_LIMIT = 10.0

DOCKER_SOCKET = "/var/run/docker.sock"
# Where the host's cgroup tree is, as this node's container mounts it.
CGROUP_ROOT = Path("/host_cgroup")


# --- the engines' states ---------------------------------------------------------------------


class EngineStates:
    """Statuses in, each engine's state over an interval out. No ROS, no clock of its own."""

    def __init__(self):
        self._last: dict[str, tuple[str, float]] = {}  # engine -> (state, when)
        self._busy: dict[str, str] = {}  # engine -> a non-idle state seen this interval

    def on_status(self, engine: str, state: str, now: float) -> None:
        self._last[engine] = (state, now)
        if state != "idle" and self._busy.get(engine) != "executing":
            self._busy[engine] = state

    def interval(self, engine: str, now: float) -> str:
        """The engine's state over the interval ending now. Call once per engine per interval,
        then end_interval()."""
        last = self._last.get(engine)
        if last is None or now - last[1] > LOST_AFTER_S:
            return "unknown"
        return self._busy.get(engine) or last[0]

    def end_interval(self) -> None:
        self._busy.clear()


def parse_state(data: str) -> str | None:
    """The state in an engine's status JSON; None for any other /<x>/status String."""
    try:
        return str(json.loads(data)["state"])
    except (ValueError, KeyError, TypeError):
        return None


# --- the containers ---------------------------------------------------------------------------


@dataclass
class Container:
    id: str
    name: str
    image: str
    status: str = ""  # Docker's, as `docker ps` shows it: "Up 17 minutes"
    image_id: str = ""  # sha256:..., the exact build whatever its tag


def engine_of(container: Container, engines: set[str]) -> str | None:
    """The engine this container serves, or None (see the module's docstring)."""
    by_name = container.name.lstrip("/").split("-", 1)[-1]
    if by_name in engines:
        return by_name
    repo = container.image.rsplit("/", 1)[-1].split("@", 1)[0].split(":", 1)[0]
    for candidate in (repo, repo.removeprefix("rammp-")):
        if candidate in engines:
            return candidate
    return None


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("localhost", timeout=5)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def docker_containers(sock: str = DOCKER_SOCKET) -> list[Container]:
    """The running containers, from the Docker API: one read-only GET."""
    conn = _UnixHTTPConnection(sock)
    try:
        conn.request("GET", "/containers/json")
        listed = json.loads(conn.getresponse().read())
    finally:
        conn.close()
    return [
        Container(
            c["Id"],
            c["Names"][0].lstrip("/"),
            c.get("Image", ""),
            c.get("Status", ""),
            c.get("ImageID", ""),
        )
        for c in listed
    ]


@dataclass
class Image:
    """What an image says of its own build (its OCI labels), "" where it does not."""

    revision: str = (
        ""  # org.opencontainers.image.revision: the commit it was built from
    )
    source: str = ""  # org.opencontainers.image.source: the repository
    created: str = ""  # when it was built, ISO 8601


def docker_image(image_id: str, sock: str = DOCKER_SOCKET) -> Image:
    """An image's build labels and time, from the Docker API: one read-only GET. An image
    never changes under its id, so ask once per id."""
    conn = _UnixHTTPConnection(sock)
    try:
        conn.request("GET", f"/images/{image_id}/json")
        found = json.loads(conn.getresponse().read())
    finally:
        conn.close()
    labels = (found.get("Config") or {}).get("Labels") or {}
    return Image(
        labels.get("org.opencontainers.image.revision", ""),
        labels.get("org.opencontainers.image.source", ""),
        found.get("Created", ""),
    )


def cgroup_dir(root: Path, container_id: str) -> Path | None:
    """The container's cgroup (v2): the systemd driver's scope, or the cgroupfs driver's folder."""
    for path in (
        root / "system.slice" / f"docker-{container_id}.scope",
        root / "docker" / container_id,
    ):
        if path.is_dir():
            return path
    return None


def read_usage(path: Path) -> tuple[int, int] | None:
    """(CPU time in microseconds, memory in bytes) of a cgroup; None when it has gone.

    Memory as `docker stats` gives it on cgroup v2: memory.current less inactive_file.
    """
    try:
        cpu = memory = inactive = None
        for line in (path / "cpu.stat").read_text().splitlines():
            if line.startswith("usage_usec "):
                cpu = int(line.split()[1])
                break
        memory = int((path / "memory.current").read_text())
        for line in (path / "memory.stat").read_text().splitlines():
            if line.startswith("inactive_file "):
                inactive = int(line.split()[1])
                break
    except (OSError, ValueError):
        return None
    if cpu is None:
        return None
    return cpu, memory - (inactive or 0)


# --- the load ---------------------------------------------------------------------------------


@dataclass
class Watched:
    container: Container
    engine: str
    cpu_usec: int | None = None  # at the last sample
    at: float | None = None  # monotonic, at the last sample
    recent: deque = field(
        default_factory=deque
    )  # (state, cpu_pct) of the last ALERT_WINDOW_S
    over: bool = False
    last_row: dict | None = None


class EngineLoad:
    """Container usage and engine states in; rows, alert lines and now.txt out. No ROS, no clock."""

    def __init__(
        self, idle_cpu_limit: float = IDLE_CPU_LIMIT, interval_s: float = INTERVAL_S
    ):
        self.states = EngineStates()
        self.limit = idle_cpu_limit
        self.interval_s = interval_s
        self.window = max(1, round(ALERT_WINDOW_S / interval_s))
        self._watched: dict[str, Watched] = {}  # container id -> its record

    def sample(
        self,
        engines: set[str],
        containers: list[Container],
        usage: dict[str, tuple[int, int] | None],
        now: float,
        wall: datetime,
    ) -> tuple[list[dict], list[str]]:
        """One interval: every engine container's row, and the alert lines it gave rise to.

        `usage` is each container id's read_usage(); a container's first sample gives no row
        (no CPU yet to compare with).
        """
        seen = set()
        rows, alerts = [], []
        for container in containers:
            engine = engine_of(container, engines)
            if engine is None:
                continue
            seen.add(container.id)
            watched = self._watched.get(container.id)
            if watched is None or watched.engine != engine:
                watched = self._watched[container.id] = Watched(container, engine)
            watched.container = container
            used = usage.get(container.id)
            if used is None:
                continue
            cpu_usec, memory = used
            state = self.states.interval(engine, now)
            if watched.cpu_usec is not None and now > watched.at:
                cpu_pct = max(
                    0.0, (cpu_usec - watched.cpu_usec) / ((now - watched.at) * 1e4)
                )
                row = {
                    "time": wall.isoformat(timespec="seconds"),
                    "container": container.name,
                    "engine": engine,
                    "state": state,
                    "cpu_pct": f"{cpu_pct:.1f}",
                    "mem_mb": f"{memory / 2**20:.0f}",
                }
                rows.append(row)
                watched.last_row = row
                alert = self._judge(watched, state, cpu_pct, wall)
                if alert:
                    alerts.append(alert)
            watched.cpu_usec, watched.at = cpu_usec, now
        for gone in set(self._watched) - seen:
            del self._watched[gone]
        self.states.end_interval()
        return rows, alerts

    def idle_mean(self, watched: Watched) -> float | None:
        """Mean CPU over the alert window, when the window is full and idle throughout."""
        if len(watched.recent) < self.window or any(
            s != "idle" for s, _ in watched.recent
        ):
            return None
        return statistics.mean(cpu for _, cpu in watched.recent)

    def _judge(
        self, watched: Watched, state: str, cpu_pct: float, wall: datetime
    ) -> str | None:
        watched.recent.append((state, cpu_pct))
        while len(watched.recent) > self.window:
            watched.recent.popleft()
        mean = self.idle_mean(watched)
        name = f"{watched.engine} ({watched.container.name})"
        when = f"{wall:%Y-%m-%d %H:%M:%S}"
        seconds = round(self.window * self.interval_s)
        if mean is not None and mean > self.limit and not watched.over:
            watched.over = True
            return (
                f"{when}  {name}: idle at {mean:.0f}% of a core over the last {seconds} s"
                f" (limit {self.limit:g}%), {watched.last_row['mem_mb']} MB"
            )
        if watched.over and (
            state != "idle" or (mean is not None and mean <= self.limit)
        ):
            watched.over = False
            why = f"now {state}" if state != "idle" else f"idle at {mean:.0f}%"
            return f"{when}  {name}: back under ({why})"
        return None

    def now_text(self, tasks: dict[str, str] | None = None) -> str:
        """The latest of every engine container, for reading. `tasks`: engine -> what it is
        running, for a column of its own."""
        tasks = tasks or {}
        shared = {}
        for w in self._watched.values():
            shared[w.engine] = shared.get(w.engine, 0) + 1
        lines = [
            f"CPU: % of one core. idle: the mean over the last {self.window * self.interval_s:.0f} s,"
            f" when idle throughout; ! above {self.limit:g}%.",
            "",
            f"{'engine':<20} {'container':<28} {'state':<10} {'task':<26} {'cpu':>6} {'idle':>7}"
            f" {'mem MB':>7}  up for",
        ]
        for w in sorted(
            self._watched.values(), key=lambda w: (w.engine, w.container.name)
        ):
            row = w.last_row
            if row is None:
                continue
            mean = self.idle_mean(w)
            idle = (
                "-"
                if mean is None
                else f"{mean:.1f}" + ("!" if mean > self.limit else " ")
            )
            up = w.container.status.removeprefix("Up ")
            note = "  shared" if shared[w.engine] > 1 else ""
            lines.append(
                f"{w.engine:<20} {w.container.name:<28} {row['state']:<10}"
                f" {tasks.get(w.engine, ''):<26} {row['cpu_pct']:>6}"
                f" {idle:>7} {row['mem_mb']:>7}  {up}{note}"
            )
        return "\n".join(lines) + "\n"


# --- files ------------------------------------------------------------------------------------


def append_rows(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            writer.writeheader()
        writer.writerows(rows)


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]


def read_samples(
    files: list[Path],
) -> dict[tuple[str, str], dict[str, list[tuple[float, float]]]]:
    """(engine, container) -> "idle" | "busy" | "unknown" -> its (cpu %, memory MB) samples."""
    by: dict[tuple[str, str], dict[str, list[tuple[float, float]]]] = {}
    for found in files:
        with found.open(newline="") as f:
            for row in csv.DictReader(f):
                kind = row["state"] if row["state"] in ("idle", "unknown") else "busy"
                samples = by.setdefault((row["engine"], row["container"]), {})
                samples.setdefault(kind, []).append(
                    (float(row["cpu_pct"]), float(row["mem_mb"]))
                )
    return by


def load_stats(files: list[Path]) -> list[dict]:
    """Per engine container, the numbers `summary` prints: idle and busy, None when never so."""
    stats = []
    for (engine, container), kinds in sorted(read_samples(files).items()):
        idle, busy = kinds.get("idle", []), kinds.get("busy", [])
        entry = {"engine": engine, "container": container, "idle": None, "busy": None}
        if idle:
            cpu, mems = [c for c, _ in idle], [m for _, m in idle]
            entry["idle"] = {
                "min": len(idle) * INTERVAL_S / 60,
                "cpu": statistics.mean(cpu),
                "p95": _p95(cpu),
                "max": max(cpu),
                "mem_low": min(mems),
                "mem_high": max(mems),
            }
        if busy:
            cpu = [c for c, _ in busy]
            entry["busy"] = {
                "min": len(busy) * INTERVAL_S / 60,
                "cpu": statistics.mean(cpu),
                "max": max(cpu),
                "mem": max(m for _, m in busy),
            }
        stats.append(entry)
    return stats


def summary(path: Path, limit: float = IDLE_CPU_LIMIT) -> str:
    """Per engine container: its CPU and memory while idle, and while busy.

    `path` is a folder: every engine_load.csv in it and under it counts (a session's folder,
    a day's, or the folder of days).
    """
    if not path.exists():
        raise SystemExit(f"{path}: no such folder")
    top = path if path.is_dir() else path.parent
    files = sorted(top.rglob(CSV_NAME))
    if not files:
        raise SystemExit(f"{top}: no {CSV_NAME} in it or in a folder under it")
    by = read_samples(files)
    if not by:
        raise SystemExit(f"{top}: no rows in its {CSV_NAME}")
    head = (
        f"{'':<50} {'---------- idle ----------':^35}   {'-------- busy --------':^26}\n"
        f"{'engine / container':<50} {'min':>5} {'cpu':>6} {'p95':>6} {'max':>6} {'mem MB':>8}"
        f"   {'min':>5} {'cpu':>6} {'max':>6} {'mem MB':>8}"
    )
    lines = [head]
    flagged = []
    for (engine, container), kinds in sorted(by.items()):
        name = f"{engine} / {container}"
        idle, busy = kinds.get("idle", []), kinds.get("busy", [])
        if idle:
            cpu = [c for c, _ in idle]
            mean = statistics.mean(cpu)
            mark = "!" if mean > limit else " "
            if mean > limit:
                flagged.append(f"{name}: idle at {mean:.1f}% of a core on average")
            mems = [m for _, m in idle]
            idle_text = (
                f"{len(idle) * INTERVAL_S / 60:>5.0f} {mean:>5.1f}{mark} {_p95(cpu):>6.1f} {max(cpu):>6.1f}"
                f" {f'{min(mems):.0f}-{max(mems):.0f}':>8}"
            )
        else:
            idle_text = f"{'-':>5} {'-':>6} {'-':>6} {'-':>6} {'-':>8}"
        if busy:
            cpu = [c for c, _ in busy]
            busy_text = (
                f"{len(busy) * INTERVAL_S / 60:>5.0f} {statistics.mean(cpu):>6.1f} {max(cpu):>6.1f}"
                f" {max(m for _, m in busy):>8.0f}"
            )
        else:
            busy_text = f"{'-':>5} {'-':>6} {'-':>6} {'-':>8}"
        lines.append(f"{name:<50} {idle_text}   {busy_text}")
    lines.append("")
    lines.append(
        "min: minutes sampled. cpu: mean % of one core (p95, max over 5 s intervals)."
        " mem MB: idle, its lowest-highest (growth while idle is a leak); busy, its highest."
    )
    if flagged:
        lines.append(f"Above the {limit:g}% idle limit:")
        lines += [f"  {line}" for line in flagged]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="engine_load.py")
    sub = parser.add_subparsers(dest="command", required=True)
    summarise = sub.add_parser(
        "summary", help="idle and busy CPU and memory per engine"
    )
    summarise.add_argument(
        "path", type=Path, help="a session's folder, a day's, or the folder of days"
    )
    summarise.add_argument("--idle-cpu-limit", type=float, default=IDLE_CPU_LIMIT)
    args = parser.parse_args(argv)
    print(summary(args.path, args.idle_cpu_limit))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
