#!/usr/bin/env python3
"""Watch a test session from one node: how long every engine's tasks took, every engine's
CPU and memory idle and busy, which software ran, the chair's boards' firmware, and what
DDS asks of the host's network.

    python3 /scripts/monitor.py --out /monitor     # the manifest's monitor node runs this
    watch -n 5 cat /home/snorlax/daily/data/monitor/now.txt
    python3 scripts/monitor.py summary /home/snorlax/daily/data/monitor/<YYYY-MM-DD>/session_2
    python3 scripts/monitor.py next-label /home/snorlax/daily/data/monitor [--prefix dry_run_]

It moves nothing and commands nothing: it listens, reads, and asks the boards what they run.
Six parts, each a ROS parameter of the node, all on by default (a profile's overrides turn one
off):

    timing       each engine's runs and their phases (scripts/task_timer.py says how)
    reasons      why a run did not succeed: the engine's own answer (error code, suggestions),
                 asked for once the run is over, and the errors its node logged meanwhile
                 (scripts/task_reasons.py says how); needs timing
    engine_load  each engine container's CPU and memory, and its engine's state at the time,
                 flagging an engine that is idle yet busy (scripts/engine_load.py says how),
                 and this node's own container as "monitor", state "watching";
                 idle_cpu_limit (% of one core) and load_interval_s tune it
    versions     every container's image (tag, exact build, when it was built, and the commit
                 and repository it was built from where the image says), and any /diagnostics value
                 named like a version (firmware_version, fw_version, git_sha, ...): written
                 at each session's start and whenever one changes
    firmware     what the chair's boards (MIB, HMI, PACE) run: asked over UDP on the board
                 network (board_net, a broadcast address) when the node starts and at each new
                 session (scripts/firmware.py says how); with versions on, the boards are
                 versions too, so a reflash between sessions is a "changed" row
    network      the host's UDP traffic as DDS loads it: datagrams and fragments a second, the
                 datagrams dropped at a full socket buffer and the container whose socket
                 dropped them, each interface's traffic, and once a session the settings that
                 bound it, Cyclone DDS's configuration among them (scripts/network_load.py
                 says how, and which setting each number speaks to)

Engines are found in the graph (a /<engine>/status String next to a /<engine>/execute_action),
so a new engine needs no change here; timing and engine_load share one subscription to its
status. Two copies of one engine up at once (a sheppy node and a hand-started one) share that
topic too: its publishers are counted, a task timed meanwhile is flagged (scripts/task_timer.py
says how), and now.txt marks the copies "shared".

Sessions: every start of the node is a new one, labelled --label or else session_<n>, one past
the day's highest; with the dry_run parameter (the profile brought up for official dry runs
sets it) dry_run_<n>, numbered apart. <out>/label holds the label and, on its second line, the
day the session began; <out>/recording holds "on" or "off". The node makes both, writable by
anyone, and scripts/monitor.sh sets them (start, dry-run, stop, label) and renames sessions.
Everything a session records goes in <out>/<YYYY-MM-DD>/<label>/, the day it began, so a
session that goes past midnight stays in one folder (with no day in the label file, today's;
an emptied label file puts it in the day's folder itself). Nothing is written while recording
is off. Files there, by part:
    timing       task_times.txt, task_times.csv, task_phases.csv (and task_times_flagged.csv,
                 task_phases_flagged.csv: the runs timed while two copies were up)
    reasons      task_reasons.csv
    engine_load  engine_load.csv, idle_alerts.txt
    versions     versions.txt (what is running now), versions.csv (each change, as it came)
    firmware     firmware.json (each board's version, build time and more, as it answered)
    network      network.csv, network_interfaces.csv, network_drops.csv, network.json
<out>/now.txt is rewritten every load interval, recording or not: the boards' firmware, and
the network's last interval, and each engine's state, the task it is running and for how long,
its CPU and memory.

`summary` and `next-label` need no ROS.
"""

from __future__ import annotations

import argparse
import csv
import http.client
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_load
import firmware
import network_load
import task_reasons
import task_timer

LABEL_NAME = "label"
RECORDING_NAME = "recording"
NOW_NAME = "now.txt"
DEFAULT_LABEL = "session_"
DRY_RUN_LABEL = "dry_run_"
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# The monitor's own container in engine_load.csv: found as an engine's is, by its name
# (sheppy-monitor, or whatever-monitor when started by hand), and never idle, so it is
# summarised as busy and no idle alert is raised for it.
SELF = "monitor"
SELF_STATE = "watching"

PARTS = ("timing", "reasons", "engine_load", "versions", "firmware", "network")
RESULT_SUFFIX = "/execute_action/_action/get_result"
NOT_SUCCEEDED = ("aborted", "canceled")  # the outcomes an engine has an answer for

STATUS_TOPIC = re.compile(r"^/([A-Za-z0-9_]+)/status$")

# The container list is read at most this often for versions alone (engine_load reads it
# every load interval, and versions uses that).
VERSIONS_EVERY_S = 30.0
# A /diagnostics value whose key matches this is a version.
VERSION_KEY = re.compile(
    r"version|firmware|(^|_)fw(_|$)|git_?(sha|hash|commit)|build_id", re.IGNORECASE
)
# The repository of the base image the fleet's images are built on (its OCI source label's
# last part): an image with no labels of its own shows this one's.
BASE_IMAGE_REPO = "RAMMP-docker"
VERSION_FIELDS = ("time", "change", "kind", "name", "version")
VERSIONS_CSV = "versions.csv"
VERSIONS_TEXT = "versions.txt"


# --- the session ------------------------------------------------------------------------------


read_label_text = task_timer.read_label_text


def read_session(out_dir: Path) -> tuple[str, str | None]:
    """The session in <out>/label: its label, as one safe folder name ("" when there is none),
    and the day it began (its second line; None when there is none)."""
    try:
        lines = (out_dir / LABEL_NAME).read_text(errors="replace").splitlines()
    except OSError:
        return "", None
    label = read_label_text(lines[0]) if lines else ""
    day = lines[1].strip() if len(lines) > 1 else ""
    return label, day if DAY.match(day) else None


def read_label(out_dir: Path) -> str:
    """The session label in <out>/label, as one safe folder name: "" when there is none."""
    return read_session(out_dir)[0]


def write_session(out_dir: Path, label: str, day: str) -> None:
    (out_dir / LABEL_NAME).write_text(f"{label}\n{day}\n")


def session_folder(out_dir: Path) -> Path:
    """Where the session records: <out>/<the day it began, else today>/<label>/."""
    label, day = read_session(out_dir)
    return out_dir / (day or today()) / label


def next_label(out_dir: Path, day: str, prefix: str = DEFAULT_LABEL) -> str:
    """The label of a new session: <prefix><n>, one past the day's highest recorded
    (session_<n> by default, dry_run_<n> for an official dry run).

    Only a session that recorded something has a folder, so one that recorded nothing does
    not use up its number. With engine_load, versions or firmware on, that is any session that
    ran for a few seconds.
    """
    taken = [
        int(match.group(1))
        for folder in (out_dir / day).glob(f"{prefix}*")
        if folder.is_dir()
        and (match := re.fullmatch(rf"{re.escape(prefix)}(\d+)", folder.name))
    ]
    return f"{prefix}{max(taken, default=0) + 1}"


def today() -> str:
    return f"{datetime.now().astimezone():%Y-%m-%d}"


def recording(out_dir: Path) -> bool:
    """False only while <out>/recording says "off" (scripts/monitor.sh stop)."""
    try:
        return (out_dir / RECORDING_NAME).read_text(errors="replace").strip() != "off"
    except OSError:
        return True


def start_session(out_dir: Path, label: str = "", dry_run: bool = False) -> str:
    """A new session, recording, begun today: the label given, or the day's next session_<n>
    (dry_run_<n> for an official dry run)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = DRY_RUN_LABEL if dry_run else DEFAULT_LABEL
    label = read_label_text(label) or next_label(out_dir, today(), prefix)
    write_session(out_dir, label, today())
    (out_dir / RECORDING_NAME).write_text("on\n")
    for control in (LABEL_NAME, RECORDING_NAME):
        (out_dir / control).chmod(
            0o666
        )  # scripts/monitor.sh sets them, whoever runs this
    return label


# --- versions ---------------------------------------------------------------------------------


def local_minute(stamp: str) -> str:
    """Docker's "2026-12-05T18:07:08.309707708Z" in this host's time, to the minute: "" when it
    is not a time. Images built by CI say UTC and those built here local time."""
    match = re.match(
        r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)$", stamp
    )
    if not match:
        return ""
    zone = "+00:00" if match.group(2) == "Z" else match.group(2)
    return (
        f"{datetime.fromisoformat(match.group(1) + zone).astimezone():%Y-%m-%d %H:%M}"
    )


def container_versions(
    containers: list[engine_load.Container],
    images: dict[str, engine_load.Image] | None = None,
) -> dict[tuple[str, str], str]:
    """(kind, name) -> version, for every container: its image and the exact build, and from
    `images` (image id -> what the image says of its build) when it was built and the commit
    and repository it was built from.

    The commit and the repository are the image's OCI labels, which a build sets only when its
    CI does. An image built on RAMMP-docker's base without labels of its own carries the
    base's: its repository is then the base's, not the image's, and is left out.
    """
    found = {}
    for c in containers:
        build = c.image_id.removeprefix("sha256:")[:12]
        version = f"{c.image} ({build})" if build else c.image
        image = (images or {}).get(c.image_id)
        if image is not None:
            if built := local_minute(image.created):
                version += f", built {built}"
            if image.revision:
                version += f", commit {image.revision[:12]}"
                repo = image.source.rstrip("/").rsplit("/", 1)[-1]
                if repo and repo != BASE_IMAGE_REPO:
                    version += f" of {repo}"
        found[("container", c.name)] = version
    return found


def diagnostic_versions(statuses) -> dict[tuple[str, str], str]:
    """(kind, name) -> version, for every /diagnostics value named like a version.

    `statuses` are diagnostic_msgs/DiagnosticStatus, or anything with .name and .values
    (each with .key and .value)."""
    found = {}
    for status in statuses:
        for value in status.values:
            if VERSION_KEY.search(value.key):
                found[("diagnostics", f"{status.name} / {value.key}")] = value.value
    return found


class Versions:
    """What is running, in; the changes to write, out. No ROS, no clock of its own."""

    def __init__(self):
        self.current: dict[tuple[str, str], str] = {}
        self._written: dict[tuple[str, str], str] | None = None  # as of the last write
        self._written_for: str | None = None  # the session it was written in

    def update(self, kind: str, found: dict[tuple[str, str], str]) -> None:
        """Every version of one kind ("container", "firmware", "diagnostics"), replacing that
        kind's.

        A diagnostics source that stops publishing keeps its last version: /diagnostics
        repeats, and a gap between messages is not a change.
        """
        if kind in ("container", "firmware"):
            self.current = {k: v for k, v in self.current.items() if k[0] != kind}
        self.current.update(found)

    def changes(self, session: str, wall: datetime) -> list[dict]:
        """The rows to append since the last call: all of them ("start") in a new session."""
        when = wall.isoformat(timespec="seconds")
        if self._written is None or self._written_for != session:
            rows = [
                {"time": when, "change": "start", "kind": k, "name": n, "version": v}
                for (k, n), v in sorted(self.current.items())
            ]
        else:
            rows = []
            for key in sorted(set(self._written) | set(self.current)):
                old, new = self._written.get(key), self.current.get(key)
                if old == new:
                    continue
                change = "up" if old is None else "gone" if new is None else "changed"
                rows.append(
                    {
                        "time": when,
                        "change": change,
                        "kind": key[0],
                        "name": key[1],
                        "version": new if new is not None else old,
                    }
                )
        self._written, self._written_for = dict(self.current), session
        return rows

    def text(self, wall: datetime) -> str:
        lines = [f"{wall:%Y-%m-%d %H:%M:%S}  what was running"]
        for kind in ("firmware", "container", "diagnostics"):
            items = sorted((n, v) for (k, n), v in self.current.items() if k == kind)
            if items:
                lines.append("")
                lines += [f"{n:<44} {v}" for n, v in items]
        return "\n".join(lines) + "\n"


def write_rows(path: Path, rows: list[dict], fields: tuple[str, ...]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if new:
            writer.writeheader()
        writer.writerows(rows)


def write_replacing(path: Path, text: str) -> None:
    """Written next to its name and renamed into place: a reader never sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}")
    tmp.write_text(text)
    tmp.chmod(0o644)
    tmp.replace(path)


# --- summary ----------------------------------------------------------------------------------


def summary(path: Path, idle_cpu_limit: float = engine_load.IDLE_CPU_LIMIT) -> str:
    """Every part's summary of the folder (a session's, a day's, or the folder of days)."""
    sections = []
    for title, make in (
        ("Tasks", lambda: task_timer.summary(path)),
        ("Why runs did not succeed", lambda: task_reasons.summary(path)),
        ("Engine load", lambda: engine_load.summary(path, idle_cpu_limit)),
        ("Network", lambda: network_load.summary(path)),
    ):
        try:
            sections.append(f"{title}\n\n{make()}")
        except SystemExit as nothing:
            sections.append(f"{title}: {nothing}")
    records = sorted(path.rglob(firmware.NAME)) if path.is_dir() else []
    if records:
        try:
            boards = {b["ip"]: b for b in json.loads(records[-1].read_text())["boards"]}
            sections.append(
                f"Firmware ({records[-1].parent}, the latest)\n\n"
                + "\n".join(
                    f"{n:<44} {v}"
                    for (_, n), v in firmware.board_versions(boards).items()
                )
            )
        except (OSError, ValueError, KeyError, TypeError) as e:
            sections.append(f"Firmware: {records[-1]} unreadable ({e})")
    texts = sorted(path.rglob(VERSIONS_TEXT)) if path.is_dir() else []
    if texts:
        sections.append(
            f"Versions ({texts[-1].parent}, the latest)\n\n{texts[-1].read_text()}"
        )
    return "\n\n".join(sections).rstrip() + "\n"


# --- the node ---------------------------------------------------------------------------------


def watch(out_dir: Path, label: str, ros_args: list[str]) -> None:
    import rclpy
    from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
    from std_msgs.msg import String

    rclpy.init(args=ros_args)
    node = rclpy.create_node("monitor")
    log = node.get_logger()
    on = {part: node.declare_parameter(part, True).value for part in PARTS}
    limit = node.declare_parameter("idle_cpu_limit", engine_load.IDLE_CPU_LIMIT).value
    interval = node.declare_parameter("load_interval_s", engine_load.INTERVAL_S).value
    board_net = node.declare_parameter("board_net", firmware.BOARD_NET).value
    dry_run = node.declare_parameter("dry_run", False).value
    # Every start is a new session, recording: a stop and the last session's label do not
    # outlive it. monitor.sh waits for this line.
    print(f"monitor: session {start_session(out_dir, label, dry_run)}", flush=True)
    log.info(
        "parts on: "
        + (", ".join(p for p in PARTS if on[p]) or "none")
        + (
            f"; off: {', '.join(p for p in PARTS if not on[p])}"
            if not all(on.values())
            else ""
        )
    )

    engines: set[str] = set()
    timing = task_timer.TaskTimes()
    load = engine_load.EngineLoad(limit, interval)
    versions = Versions()
    network = network_load.NetworkLoad()
    boards = firmware.Firmware(
        query=lambda: firmware.query_boards(board_net), log=log.info
    )
    last_action: dict[str, str] = {}
    feedback = task_timer.feedback_message() if on["timing"] else None
    if on["timing"] and feedback is None:
        log.warning(
            "no rammp_orchestrator_interfaces here: timing tasks, not their phases"
        )

    # reasons: each engine's logged errors, and a client of its result service
    on["reasons"] = on["reasons"] and on["timing"]
    errors = task_reasons.EngineErrors()
    action = task_timer.execute_action() if on["reasons"] else None
    result_clients: dict = {}

    def on_log(msg) -> None:
        if msg.level < task_reasons.WARN_LEVEL:
            return
        engine = task_reasons.node_engine(msg.name, engines)
        if engine is not None:
            errors.on_log(engine, msg.level, msg.msg, time.monotonic())

    def ask_why(run: task_timer.Run, folder: Path, logged: bool) -> None:
        """Ask the engine for the goal's result; its answer is written when it comes. Its
        server holds a finished goal's result for whoever asks: nothing runs again.
        `logged`: the run has log rows already. With neither those nor an answer, the run
        gets the row that says there was nothing to find."""
        row = run.row()
        silent = [] if logged else task_reasons.silent_row(row)
        client = result_clients.get(run.engine)
        if client is None or run.goal_id is None or not client.service_is_ready():
            task_reasons.append_rows(folder, silent)
            return
        request = action.Impl.GetResultService.Request()
        request.goal_id.uuid = list(run.goal_id)

        def answered(future) -> None:
            try:
                result = future.result().result.result
                rows = task_reasons.result_rows(
                    row, result.error_code, result.recoverable, list(result.suggestions)
                )
                task_reasons.append_rows(folder, rows or silent)
            except Exception as e:  # noqa: BLE001 - a reason never stops the monitor
                log.warning(f"no result from {run.engine} for {run.action}: {e}")
                task_reasons.append_rows(folder, silent)

        client.call_async(request).add_done_callback(answered)

    def write_reasons(run: task_timer.Run, folder: Path) -> None:
        lines = errors.take(run.engine, run.start)
        warned = errors.take_warnings(run.engine, run.start)
        if run.outcome == "succeeded":
            return
        # Its errors, or with none its last warnings: a run the operator stopped says so there.
        rows = task_reasons.log_rows(
            run.row(), run.start, lines
        ) or task_reasons.log_rows(run.row(), run.start, warned, "warning")
        task_reasons.append_rows(folder, rows)
        if run.outcome in NOT_SUCCEEDED:
            ask_why(run, folder, bool(rows))
        elif not rows:
            task_reasons.append_rows(folder, task_reasons.silent_row(run.row()))

    def session() -> Path | None:
        """This session's folder, or None while recording is off."""
        if not recording(out_dir):
            return None
        return session_folder(out_dir)

    # timing

    def write_runs(runs: list[task_timer.Run]) -> None:
        for run in runs:
            if not recording(out_dir):
                log.info(f"not recorded (recording is off): {run.engine} {run.action}")
                continue
            label, day = read_session(out_dir)
            task_timer.write_run(out_dir, run, label, day)
            if on["reasons"]:
                write_reasons(run, session_folder(out_dir))
            log.info((f"[{label}] " if label else "") + run.text().rstrip())

    def on_goal_status(engine: str, msg) -> None:
        goals = [(bytes(s.goal_info.goal_id.uuid), s.status) for s in msg.status_list]
        write_runs(timing.on_goal_status(engine, goals))

    def on_feedback(engine: str, msg) -> None:
        progress = msg.feedback.progress
        timing.on_progress(engine, progress.phase, progress.message, time.monotonic())

    # the engines, shared by timing and engine_load

    def on_status(engine: str, msg) -> None:
        parsed = task_timer.parse_status(msg.data)
        if parsed is None:
            return
        state, action = parsed
        now = time.monotonic()
        last_action[engine] = action if state != "idle" else ""
        if on["engine_load"]:
            load.states.on_status(engine, state, now)
        if on["timing"]:
            write_runs(
                timing.on_status(
                    engine, state, action, now, datetime.now().astimezone()
                )
            )

    copies_seen: dict[str, int] = {}

    def discover() -> None:
        topics = dict(node.get_topic_names_and_types())
        for topic, types in topics.items():
            match = STATUS_TOPIC.match(topic)
            if not match or "std_msgs/msg/String" not in types:
                continue
            engine = match.group(1)
            goal_topic = f"/{engine}{task_timer.GOAL_STATUS_SUFFIX}"
            if engine in engines or goal_topic not in topics:
                continue
            engines.add(engine)
            node.create_subscription(
                String, topic, lambda m, e=engine: on_status(e, m), 10
            )
            if on["timing"]:
                from action_msgs.msg import GoalStatusArray

                node.create_subscription(
                    GoalStatusArray,
                    goal_topic,
                    lambda m, e=engine: on_goal_status(e, m),
                    QoSProfile(
                        depth=1,
                        reliability=ReliabilityPolicy.RELIABLE,
                        durability=DurabilityPolicy.TRANSIENT_LOCAL,
                    ),
                )
                if feedback is not None:
                    # Best effort: this reader never makes an engine resend or wait.
                    node.create_subscription(
                        feedback,
                        f"/{engine}{task_timer.FEEDBACK_SUFFIX}",
                        lambda m, e=engine: on_feedback(e, m),
                        QoSProfile(depth=50, reliability=ReliabilityPolicy.BEST_EFFORT),
                    )
            if action is not None:
                result_clients[engine] = node.create_client(
                    action.Impl.GetResultService, f"/{engine}{RESULT_SUFFIX}"
                )
            log.info(f"watching {engine}")
        for engine in engines:
            copies = node.count_publishers(f"/{engine}/status")
            if copies > 1 and copies != copies_seen.get(engine):
                log.warning(
                    f"{copies} copies of {engine} are up (its status has {copies}"
                    " publishers): its task times are flagged until one is stopped"
                )
            elif copies <= 1 < copies_seen.get(engine, 1):
                log.info(f"one copy of {engine} again")
            copies_seen[engine] = copies
            timing.set_copies(engine, max(copies, 1))

    # the containers, shared by engine_load and versions

    listed = {"at": -1e9, "containers": []}

    def containers(max_age_s: float) -> list[engine_load.Container] | None:
        if time.monotonic() - listed["at"] < max_age_s:
            return listed["containers"]
        try:
            listed["containers"] = engine_load.docker_containers()
        except (OSError, ValueError, http.client.HTTPException) as e:
            log.warning(
                f"no container list from {engine_load.DOCKER_SOCKET}: {e}",
                throttle_duration_sec=60,
            )
            return None
        listed["at"] = time.monotonic()
        return listed["containers"]

    def tasks_now() -> dict[str, str]:
        now, shown = time.monotonic(), {}
        for engine in engines:
            run = timing.under_way(engine) if on["timing"] else None
            if run is not None:
                shown[engine] = f"{run.action} {task_timer.fmt(now - run.start)}"[:26]
            elif last_action.get(engine):
                shown[engine] = last_action[engine][:26]
        return shown

    def sample_load() -> None:
        found = containers(0.0)
        if found is None:
            return
        usage = {}
        for c in found:
            path = engine_load.cgroup_dir(engine_load.CGROUP_ROOT, c.id)
            usage[c.id] = engine_load.read_usage(path) if path else None
        wall = datetime.now().astimezone()
        now = time.monotonic()
        # This node's own container, a row like any engine's: what watching costs.
        load.states.on_status(SELF, SELF_STATE, now)
        rows, alerts = load.sample(engines | {SELF}, found, usage, now, wall)
        for line in alerts:
            log.warning(line)
        folder = session()
        if folder is not None:
            engine_load.append_rows(folder / engine_load.CSV_NAME, rows)
            if alerts:
                with (folder / engine_load.ALERTS_NAME).open("a") as f:
                    f.writelines(line + "\n" for line in alerts)

    said = {"sockets": False, "dropping": False}

    def sample_network() -> None:
        try:
            counters = {**network_load.read_snmp(), **network_load.read_softnet()}
            interfaces = network_load.read_interfaces()
        except (OSError, ValueError) as e:
            log.warning(f"no network counters: {e}", throttle_duration_sec=60)
            return
        try:
            sockets = network_load.udp_sockets()
        except OSError as e:
            sockets = None
            if not said["sockets"]:
                log.warning(
                    f"no UDP socket list ({e}): drops are not told apart by socket"
                )
                said["sockets"] = True
        # A socket belongs to the container whose cgroup it was made in.
        found = containers(VERSIONS_EVERY_S) or []
        names = network_load.cgroup_names(
            engine_load.CGROUP_ROOT, {c.id: c.name for c in found}
        )
        graph = (len(node.get_node_names()), len(node.get_topic_names_and_types()))
        by_id = {c.id: c.name for c in found}

        def holder(inode: int) -> str | None:
            held = network_load.socket_container(inode)
            return None if held is None else by_id.get(held, "host")

        row, rows, drops = network.sample(
            counters,
            interfaces,
            sockets,
            names,
            time.monotonic(),
            datetime.now().astimezone(),
            graph,
            holder,
        )
        if row is None:
            return
        dropping = bool(row["rcvbuf_drops"])
        if dropping and not said["dropping"]:
            whose = ", ".join(sorted({d["container"] for d in drops})) or "unknown"
            log.warning(
                f"network: {row['rcvbuf_drops']} datagrams dropped at a full receive buffer"
                f" in the last {interval:g} s ({whose})"
            )
        said["dropping"] = dropping
        folder = session()
        if folder is None:
            return
        network_load.append_rows(
            folder / network_load.CSV_NAME, [row], network_load.FIELDS
        )
        network_load.append_rows(
            folder / network_load.INTERFACES_NAME, rows, network_load.INTERFACE_FIELDS
        )
        network_load.append_rows(
            folder / network_load.DROPS_NAME, drops, network_load.DROP_FIELDS
        )
        if not (folder / network_load.SETTINGS_NAME).exists():
            network_load.write_settings(folder, network_load.settings())

    def write_now() -> None:
        wall = datetime.now().astimezone()
        label = read_label(out_dir) or "(no label)"
        state = "recording" if recording(out_dir) else "recording off"
        head = f"{wall:%Y-%m-%d %H:%M:%S}  session {label}, {state}"
        if on["firmware"]:
            answered = boards.boards()
            asking = boards.thread is not None and boards.thread.is_alive()
            if answered:
                head += f"\nfirmware: {firmware.boards_line(answered)}"
            head += "\nfirmware: (asking the boards)" if asking and not answered else ""
            head += (
                "\nfirmware: no board answered" if not asking and not answered else ""
            )
        if on["network"]:
            head += "\n" + network.now_line()
        if on["engine_load"]:
            body = load.now_text(tasks_now())
        else:
            shown = tasks_now()
            body = f"{'engine':<20} task\n" + "".join(
                f"{e:<20} {shown.get(e, 'idle')}\n" for e in sorted(engines)
            )
        write_replacing(out_dir / NOW_NAME, f"{head}\n\n{body}")

    images: dict[
        str, engine_load.Image
    ] = {}  # by image id: an image never changes under it

    def check_versions() -> None:
        found = containers(VERSIONS_EVERY_S)
        if found is not None:
            for c in found:
                if c.image_id and c.image_id not in images:
                    try:
                        images[c.image_id] = engine_load.docker_image(c.image_id)
                    except (OSError, ValueError, http.client.HTTPException):
                        pass  # asked again at the next check
            versions.update("container", container_versions(found, images))
        # The boards once a round of asking is over: mid-round, the last round's stand.
        if on["firmware"] and not boards.thread.is_alive() and boards.boards():
            versions.update("firmware", firmware.board_versions(boards.boards()))
        folder = session()
        if folder is None:
            return
        wall = datetime.now().astimezone()
        rows = versions.changes(str(folder), wall)
        if rows:
            write_rows(folder / VERSIONS_CSV, rows, VERSION_FIELDS)
            write_replacing(folder / VERSIONS_TEXT, versions.text(wall))
            for row in rows:
                if row["change"] != "start":
                    log.info(f"{row['change']}: {row['name']} {row['version']}")

    asked_for = {"session": None}

    def check_firmware() -> None:
        folder = session()
        if folder is None:
            return
        if asked_for["session"] not in (None, folder):
            boards.ask_again()  # a new session: a board reflashed since shows in it
        asked_for["session"] = folder
        if boards.write(folder):
            log.info(f"firmware written to {folder / firmware.NAME}")

    def tick() -> None:
        if on["engine_load"]:
            sample_load()
        if on["network"]:
            sample_network()
        write_now()

    if on["engine_load"] and not engine_load.CGROUP_ROOT.is_dir():
        log.error(
            f"no host cgroups at {engine_load.CGROUP_ROOT}: mount /sys/fs/cgroup there"
        )
    node.create_timer(2.0, discover)
    node.create_timer(interval, tick)
    if on["timing"]:
        node.create_timer(0.5, lambda: write_runs(timing.tick(time.monotonic())))
    if on["reasons"]:
        from rcl_interfaces.msg import Log

        # Best effort: a log line lost is a reason lost, never a node made to wait.
        node.create_subscription(
            Log,
            "/rosout",
            on_log,
            QoSProfile(depth=100, reliability=ReliabilityPolicy.BEST_EFFORT),
        )
    if on["versions"]:
        from diagnostic_msgs.msg import DiagnosticArray

        node.create_subscription(
            DiagnosticArray,
            "/diagnostics",
            lambda m: versions.update("diagnostics", diagnostic_versions(m.status)),
            QoSProfile(depth=10, reliability=ReliabilityPolicy.BEST_EFFORT),
        )
        node.create_timer(5.0, check_versions)
    if on["firmware"]:
        boards.start()
        node.create_timer(5.0, check_firmware)
    log.info(
        f"session {read_label(out_dir)}: {out_dir}/<date>/<label>/; now: {out_dir}/{NOW_NAME}"
    )
    from rclpy.executors import ExternalShutdownException

    # A stop (docker stop, sheppy down: SIGTERM) ends the node as an interrupt does: every row
    # is on disk as it is written, so there is nothing to finish and no error to report.
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    except Exception:
        # The stop can land mid-wait instead, and then rclpy raises whatever the dead context
        # made of it (an RCLError): an error only while ROS is still up.
        if rclpy.ok():
            raise
    print("monitor: stopped", flush=True)  # the context is gone: no ROS log


def main(argv: list[str]) -> int:
    if argv[:1] == ["summary"]:
        parser = argparse.ArgumentParser(prog="monitor.py summary")
        parser.add_argument(
            "path", type=Path, help="a session's folder, a day's, or the folder of days"
        )
        parser.add_argument(
            "--idle-cpu-limit", type=float, default=engine_load.IDLE_CPU_LIMIT
        )
        args = parser.parse_args(argv[1:])
        print(summary(args.path, args.idle_cpu_limit), end="")
        return 0
    if argv[:1] == ["next-label"]:
        parser = argparse.ArgumentParser(prog="monitor.py next-label")
        parser.add_argument("out", type=Path, help="the folder of days")
        parser.add_argument(
            "--prefix",
            default=DEFAULT_LABEL,
            help=f"the label before the number (default {DEFAULT_LABEL})",
        )
        args = parser.parse_args(argv[1:])
        print(next_label(args.out, today(), args.prefix))
        return 0
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out", type=Path, required=True, help="directory for the day folders"
    )
    parser.add_argument(
        "--label",
        default="",
        help=f"this session's label (default: the next {DEFAULT_LABEL}<n>, or"
        f" {DRY_RUN_LABEL}<n> with the dry_run parameter)",
    )
    args, ros_args = parser.parse_known_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    watch(args.out, args.label, ros_args)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
