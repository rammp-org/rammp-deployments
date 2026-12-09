#!/usr/bin/env python3
"""Time every capability engine's runs: how long each task took, and each phase inside it.

    python3 task_timer.py --out /task_times      # the manifest's task_timer node runs this
    python3 scripts/task_timer.py summary /home/snorlax/daily/data/task_times/2026-12-08
    python3 scripts/task_timer.py bag /home/snorlax/rammp_bags/force/<start> [--out <dir>]
    python3 scripts/task_timer.py next-label /home/snorlax/daily/data/task_times [--prefix dry_run_]

It moves nothing and commands nothing: it only listens, to small messages (no camera topic).
Every engine built on rammp-kitchen-capability-engines' CapabilityEngine publishes
/<engine>/status (JSON: its state and the action it is running) at each change and once a
second, and serves /<engine>/execute_action, whose action status topic says how each goal
ended and whose feedback carries the engine's progress (a phase name and a message). An
engine is found by the first two topics, so a new engine needs no change here.

A run is timed from the first "executing" status to the "idle" after it, on this host's
monotonic clock. That is the whole task as the user waits for it: time paused, and time
an engine spends waiting on a UI panel, count (paused_s says how much was paused). A run
already under way when this starts is skipped, its start unknown.

A phase lasts from the progress message that first names it to the next one naming another
(or the run's end): the phases are the engine's own, under its names, and a phase it never
reports is not there. Time before the first one is "(start)".

A folder per session, <out>/<YYYY-MM-DD>/<label>/: the label and the day are the two lines
of <out>/label when the run ends, the day being the one the session began on, so a session
that goes past midnight stays in one folder. Every start of the node is a new session,
labelled --label or else session_<n>, one past the day's highest (session_1, session_2, ...);
an official dry run is labelled dry_run_<n> (--dry-run, which the manifest's dry-run alternative
passes, or scripts/task_timer.sh dry-run). With no day in
the file a run goes in the day it started, and an emptied label file puts runs in the day's
folder. Nothing is written while <out>/recording says "off"; every start of the node sets
it "on". The node makes both files, writable by anyone: scripts/task_timer.sh sets them
(start, dry-run, stop, label), and renames a recorded session.
Three files there, a run appended to each as it ends:
    task_times.txt     for reading: a line per task, its phases under it
    task_times.csv     a row per task  (start, engine, action, duration_s, paused_s, outcome)
    task_phases.csv    a row per phase (task_start, engine, action, phase, start_s, duration_s, message)
A run timed while two copies of its engine were up (two publishers of its status) may be
wrong: task_times.txt flags it, and its rows go to task_times_flagged.csv (with a copies
column) and task_phases_flagged.csv instead of the two above, so `summary` leaves it out.

`bag` times the runs in a rosbag the same way, on the bag's own timestamps: any bag with
those topics of each engine, which both of the manifest's recorder alternatives keep. It
needs a sourced ROS 2 (rosbag2_py), and rammp_orchestrator_interfaces for the phases: the
manifest's task_timer image has both; without the interfaces it times the tasks only. A
run cut off by either end of the bag is skipped. Without --out it prints the readable text.
It warns of an engine whose status had more than one publisher: two copies up, or a restart.

`summary` needs no ROS: plain Python on the CSVs in the folder it is given and under it (a
label's folder, a day's, or the folder of days).
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

FIELDS = ("start", "engine", "action", "duration_s", "paused_s", "outcome")
PHASE_FIELDS = (
    "task_start",
    "engine",
    "action",
    "phase",
    "start_s",
    "duration_s",
    "message",
)
CSV_NAME = "task_times.csv"
PHASES_NAME = "task_phases.csv"
TEXT_NAME = "task_times.txt"
# A run timed while two copies of its engine were up: kept out of the two CSVs above.
FLAGGED_NAME = "task_times_flagged.csv"
FLAGGED_PHASES_NAME = "task_phases_flagged.csv"
FLAGGED_FIELDS = (*FIELDS, "copies")
LABEL_NAME = "label"
RECORDING_NAME = "recording"
DEFAULT_LABEL = "session_"
DRY_RUN_LABEL = "dry_run_"
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

STATUS_TOPIC = re.compile(r"^/([A-Za-z0-9_]+)/status$")
GOAL_STATUS_SUFFIX = "/execute_action/_action/status"
FEEDBACK_SUFFIX = "/execute_action/_action/feedback"
FEEDBACK_TYPE = "rammp_orchestrator_interfaces/action/ExecuteAction_FeedbackMessage"

# action_msgs/msg/GoalStatus
ACCEPTED, EXECUTING, CANCELING = 1, 2, 3
OUTCOMES = {4: "succeeded", 5: "canceled", 6: "aborted"}

# An engine publishes its status every second: this long without one mid-run and it is gone.
LOST_AFTER_S = 5.0
# How long a finished run waits for its goal's outcome, which comes on another topic.
OUTCOME_WAIT_S = 2.0
# An "idle" ends a run only once no "executing" has contradicted it for this long (an engine
# says its state every second), or once the run's goal has its outcome. Two copies of one
# engine up at once share its status topic: one's "idle" between the other's "executing"
# must not end, and restart, a run every second.
IDLE_CONFIRM_S = 2.5
# A run's first progress can come this long before the status that starts the run.
EARLY_PROGRESS_S = 1.0
# Time before a run's first phase is a "(start)" row only when it is at least this long.
START_GAP_S = 0.5
# A phase's message in task_times.txt is cut to this many characters.
TEXT_MESSAGE_CHARS = 70


def fmt(seconds: float) -> str:
    """41.4 -> "41.4 s", 82.1 -> "1 min 22 s"."""
    if seconds < 59.95:
        return f"{seconds:.1f} s"
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes} min {rest:02d} s"


@dataclass
class Phase:
    name: str
    message: str
    start: float  # monotonic
    end: float | None = None


@dataclass
class Run:
    engine: str
    action: str
    start_wall: datetime
    start: float  # monotonic
    last_seen: float
    paused_since: float | None = None
    paused_s: float = 0.0
    goal_id: bytes | None = None
    outcome: str | None = None
    end: float | None = None  # monotonic; set once the engine is idle again
    phases: list[Phase] = field(default_factory=list)
    idle_since: float | None = None  # an "idle" not yet confirmed (IDLE_CONFIRM_S)
    ended_seen: float = (
        0.0  # when the end was known: the outcome is waited for from here
    )
    copies: int = (
        1  # the most copies of the engine up (status publishers) during the run
    )
    # progress that came during an unconfirmed idle: the run's if it goes on, else the next's
    held: list[tuple[str, str, float]] = field(default_factory=list)

    def row(self) -> dict:
        return {
            "start": self.start_wall.isoformat(timespec="seconds"),
            "engine": self.engine,
            "action": self.action,
            "duration_s": f"{self.end - self.start:.1f}",
            "paused_s": f"{self.paused_s:.1f}",
            "outcome": self.outcome or "unknown",
        }

    def phase_rows(self) -> list[dict]:
        phases = self.phases
        if phases and phases[0].start - self.start >= START_GAP_S:
            phases = [Phase("(start)", "", self.start, phases[0].start), *phases]
        return [
            {
                "task_start": self.start_wall.isoformat(timespec="seconds"),
                "engine": self.engine,
                "action": self.action,
                "phase": phase.name,
                "start_s": f"{phase.start - self.start:.1f}",
                "duration_s": f"{phase.end - phase.start:.1f}",
                "message": phase.message,
            }
            for phase in phases
        ]

    def text(self) -> str:
        """The run for reading: a line for the task, a line per phase under it."""
        duration = self.end - self.start
        paused = f", paused {fmt(self.paused_s)}" if self.paused_s >= 0.05 else ""
        lines = [
            f"{self.start_wall:%Y-%m-%d %H:%M:%S}  {self.engine} / {self.action}:"
            f" {fmt(duration)}, {self.outcome or 'unknown'}{paused}"
            + (
                f"  [{self.copies} copies of {self.engine} were running: may be wrong]"
                if self.copies > 1
                else ""
            )
        ]
        for row in self.phase_rows():
            took = fmt(float(row["duration_s"]))
            message = row["message"]
            if len(message) > TEXT_MESSAGE_CHARS:  # the CSV keeps all of it
                message = message[: TEXT_MESSAGE_CHARS - 1] + "…"
            lines.append(f"    {row['phase']:<18} {took:>12}   {message}".rstrip())
        return "\n".join(lines) + "\n"


class TaskTimes:
    """Engine statuses, goal statuses and progress in, finished runs out. No ROS, no clock of its own."""

    def __init__(self):
        # engine -> its run, under way or awaiting its outcome
        self._runs: dict[str, Run] = {}
        self._seen_idle: set[str] = set()
        # engine -> its goal in progress: its status can come before the engine says "executing"
        self._active_goal: dict[str, bytes] = {}
        # engine -> (phase, message, when): progress that came with no run under way
        self._early: dict[str, tuple[str, str, float]] = {}
        # engine -> how many copies of it are up (its status topic's publishers), when known
        self._copies: dict[str, int] = {}

    def set_copies(self, engine: str, copies: int) -> None:
        """How many copies of the engine are up now: a run that saw more than one is flagged."""
        self._copies[engine] = copies
        run = self._runs.get(engine)
        if run is not None and run.end is None:
            run.copies = max(run.copies, copies)

    def on_status(
        self, engine: str, state: str, action: str, now: float, wall: datetime
    ) -> list[Run]:
        """An engine's status message. Returns the runs it finished (ready to write)."""
        done = []
        run = self._runs.get(engine)
        if run is not None and run.end is not None:
            if state == "idle":
                return done  # already ended, waiting for its outcome
            done.append(
                self._runs.pop(engine)
            )  # the next run began before the outcome came
            run = None
        if state == "idle":
            self._seen_idle.add(engine)
            if run is not None:
                if run.idle_since is None:
                    run.idle_since = now
                if run.outcome is not None:  # its goal is over: the idle is the end
                    self._end(run, run.idle_since, now)
                    done.append(self._runs.pop(engine))
            return done
        if state not in ("executing", "paused") or engine not in self._seen_idle:
            return done
        if run is not None and run.action != action and self._copies.get(engine, 1) > 1:
            # Two copies up: the other's action, not the next run. Taken as the next run, a
            # stuck copy's every status would end one run and begin another.
            return done
        if run is not None and run.action != action:
            # the next run, back to back: no idle long enough between
            self._end(run, run.idle_since if run.idle_since is not None else now, now)
            done.append(self._runs.pop(engine))
            run = None
        if run is None:
            run = self._runs[engine] = Run(engine, action, wall, now, now)
            run.goal_id = self._active_goal.get(engine)
            run.copies = self._copies.get(engine, 1)
            phase, message, when = self._early.pop(engine, ("", "", now))
            if phase and now - when <= EARLY_PROGRESS_S:
                run.phases.append(Phase(phase, message, now))
        run.idle_since = (
            None  # still running: an idle since was another copy's, or a blip
        )
        for held in run.held:
            self._add_phase(run, *held)
        run.held.clear()
        run.last_seen = now
        if state == "paused" and run.paused_since is None:
            run.paused_since = now
        elif state == "executing" and run.paused_since is not None:
            run.paused_s += now - run.paused_since
            run.paused_since = None
        return done

    def on_progress(self, engine: str, phase: str, message: str, now: float) -> None:
        """An engine's progress (its action feedback): the phase it is in now."""
        run = self._runs.get(engine)
        if run is None or run.end is not None:
            self._early[engine] = (phase, message, now)
        elif run.idle_since is not None:
            run.held.append((phase, message, now))
        else:
            self._add_phase(run, phase, message, now)

    @staticmethod
    def _add_phase(run: Run, phase: str, message: str, now: float) -> None:
        if run.phases and run.phases[-1].name == phase:
            return
        if run.phases:
            run.phases[-1].end = now
        run.phases.append(Phase(phase, message, now))

    def on_goal_status(self, engine: str, goals: list[tuple[bytes, int]]) -> list[Run]:
        """An engine's action status: (goal id, status) of every goal it knows."""
        run = self._runs.get(engine)
        for goal_id, status in goals:
            if status in (ACCEPTED, EXECUTING, CANCELING):
                self._active_goal[engine] = goal_id
                if run is not None and run.end is None:
                    run.goal_id = goal_id
            elif status in OUTCOMES:
                if self._active_goal.get(engine) == goal_id:
                    del self._active_goal[engine]
                if run is not None and goal_id == run.goal_id:
                    run.outcome = OUTCOMES[status]
        if run is None or run.outcome is None:
            return []
        if run.end is None and run.idle_since is not None:
            self._end(run, run.idle_since, run.idle_since)
        if run.end is not None:
            return [self._runs.pop(engine)]
        return []

    def tick(self, now: float) -> list[Run]:
        """Call regularly: confirms idles, gives up waiting on outcomes, and ends the runs of
        engines that went away."""
        done = []
        for engine, run in list(self._runs.items()):
            if run.end is None and run.idle_since is not None:
                if now - run.idle_since >= IDLE_CONFIRM_S:
                    self._end(run, run.idle_since, run.idle_since + IDLE_CONFIRM_S)
            elif run.end is None and now - run.last_seen > LOST_AFTER_S:
                self._end(run, run.last_seen, now)
                run.outcome = run.outcome or "engine_lost"
                self._seen_idle.discard(engine)
                done.append(self._runs.pop(engine))
                continue
            if run.end is not None and now - run.ended_seen > OUTCOME_WAIT_S:
                done.append(self._runs.pop(engine))
        return done

    def unfinished(self) -> list[Run]:
        """The runs still under way: what a bag that ends mid-run leaves behind."""
        return [
            r for r in self._runs.values() if r.end is None and r.idle_since is None
        ]

    def finish(self) -> list[Run]:
        """At the end of a bag: every run that ended, or had gone idle, with what it has."""
        done = []
        for engine, run in list(self._runs.items()):
            if run.end is None and run.idle_since is not None:
                self._end(run, run.idle_since, run.idle_since)
            if run.end is not None:
                done.append(self._runs.pop(engine))
        return done

    def _end(self, run: Run, at: float, now: float) -> None:
        if run.held:  # progress after the end: the next run's, if it comes soon
            self._early[run.engine] = run.held[-1]
            run.held.clear()
        if run.paused_since is not None:
            run.paused_s += max(0.0, at - run.paused_since)
            run.paused_since = None
        run.end = at
        run.ended_seen = now
        if run.phases:
            run.phases[-1].end = at


def parse_status(data: str) -> tuple[str, str] | None:
    """(state, action) from an engine's status JSON; None for any other /<x>/status String."""
    try:
        status = json.loads(data)
        return str(status["state"]), str(status["action"])
    except (ValueError, KeyError, TypeError):
        return None


def append_row(path: Path, row: dict, fields: tuple[str, ...] = FIELDS) -> None:
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if new:
            writer.writeheader()
        writer.writerow(row)


def read_session(out_dir: Path) -> tuple[str, str | None]:
    """The session in <out>/label: its label, as a folder name ("" when there is none), and
    the day it began (its second line; None when there is none).

    Spaces become "_" and anything but letters, digits, "_", "-" and "." is dropped, so
    whatever is written there is a safe single folder.
    """
    try:
        lines = (out_dir / LABEL_NAME).read_text(errors="replace").splitlines()
    except OSError:
        return "", None
    label = read_label_text(lines[0]) if lines else ""
    day = lines[1].strip() if len(lines) > 1 else ""
    return label, day if DAY.match(day) else None


def read_label(out_dir: Path) -> str:
    """The session label in <out>/label, as a folder name: "" when there is none."""
    return read_session(out_dir)[0]


def write_session(out_dir: Path, label: str, day: str) -> None:
    (out_dir / LABEL_NAME).write_text(f"{label}\n{day}\n")


def read_label_text(text: str) -> str:
    label = re.sub(r"[^A-Za-z0-9_.-]", "", re.sub(r"\s+", "_", text.strip()))
    return label.strip("._")[:60]


def next_label(out_dir: Path, day: str, prefix: str = DEFAULT_LABEL) -> str:
    """The label of a new session: <prefix><n>, one past the day's highest recorded
    (session_<n> by default, dry_run_<n> for an official dry run).

    Only a session with a task in it has a folder, so a session that recorded nothing does
    not use up its number.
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
    """False only while <out>/recording says "off" (scripts/task_timer.sh stop)."""
    try:
        return (out_dir / RECORDING_NAME).read_text(errors="replace").strip() != "off"
    except OSError:
        return True


def write_run(out_dir: Path, run: Run, label: str = "", day: str | None = None) -> None:
    """Append a finished run to the three files of its day, in the label's folder under it
    when there is a label. Its day is the session's, `day`, when given (a session past
    midnight stays in one folder), else the day the run started (its local date).

    A run timed while more than one copy of its engine was up may be wrong (another copy's
    status can start or end it): its rows go to task_times_flagged.csv and
    task_phases_flagged.csv instead, out of the summary, and task_times.txt says so.
    """
    out_dir = out_dir / (day or f"{run.start_wall:%Y-%m-%d}") / label
    out_dir.mkdir(parents=True, exist_ok=True)
    if run.copies > 1:
        append_row(
            out_dir / FLAGGED_NAME, {**run.row(), "copies": run.copies}, FLAGGED_FIELDS
        )
        for row in run.phase_rows():
            append_row(out_dir / FLAGGED_PHASES_NAME, row, PHASE_FIELDS)
    else:
        append_row(out_dir / CSV_NAME, run.row())
        for row in run.phase_rows():
            append_row(out_dir / PHASES_NAME, row, PHASE_FIELDS)
    with (out_dir / TEXT_NAME).open("a") as f:
        f.write(run.text())


def _stats(times: list[float]) -> str:
    if not times:
        return f"{'-':>12} {'-':>12} {'-':>12}"
    return (
        f"{fmt(statistics.mean(times)):>12} {fmt(min(times)):>12} {fmt(max(times)):>12}"
    )


def summary(path: Path) -> str:
    """Per task: its runs, how many succeeded and those runs' times; under it, each phase's times.

    `path` is a folder: every task_times.csv in it and under it counts, so a label's folder is
    that session, a day's folder is the day, and the folder of days is everything. A phase's
    times are over every run it appears in, whatever the run's outcome: the last phase of a
    run that failed is cut short.
    """
    top = path if path.is_dir() else path.parent
    days = sorted(found.parent for found in top.rglob(CSV_NAME))
    if not days:
        raise SystemExit(f"{top}: no {CSV_NAME} in it or in a folder under it")
    tasks: dict[tuple[str, str], list[dict]] = {}
    phases: dict[tuple[str, str], dict[str, list[float]]] = {}
    for day in days:
        with (day / CSV_NAME).open(newline="") as f:
            for row in csv.DictReader(f):
                tasks.setdefault((row["engine"], row["action"]), []).append(row)
        if (day / PHASES_NAME).exists():
            with (day / PHASES_NAME).open(newline="") as f:
                for row in csv.DictReader(f):
                    task = phases.setdefault((row["engine"], row["action"]), {})
                    task.setdefault(row["phase"], []).append(float(row["duration_s"]))
    lines = [
        f"{'task / phase':<36} {'runs':>4} {'ok':>4} {'mean':>12} {'shortest':>12} {'longest':>12}"
    ]
    for (engine, action), rows in sorted(tasks.items()):
        ok = [float(r["duration_s"]) for r in rows if r["outcome"] == "succeeded"]
        name = f"{engine} / {action}"
        lines.append(f"{name:<36} {len(rows):>4} {len(ok):>4} {_stats(ok)}")
        for phase, times in phases.get((engine, action), {}).items():
            lines.append(f"    {phase:<32} {len(times):>4} {'':>4} {_stats(times)}")
    return "\n".join(lines)


def engines_in(topics: dict[str, str]) -> dict[str, str]:
    """topic -> engine, for every engine's topics among a bag's {topic: type}."""
    found = {}
    for topic, msg_type in topics.items():
        match = STATUS_TOPIC.match(topic)
        if not match or msg_type != "std_msgs/msg/String":
            continue
        engine = match.group(1)
        goal_topic, feedback_topic = (
            f"/{engine}{GOAL_STATUS_SUFFIX}",
            f"/{engine}{FEEDBACK_SUFFIX}",
        )
        if goal_topic not in topics:
            continue
        found[topic] = found[goal_topic] = engine
        if topics.get(feedback_topic) == FEEDBACK_TYPE:
            found[feedback_topic] = engine
    return found


def publishers_offered(offered_qos_profiles) -> int:
    """How many publishers a bag's metadata saw on a topic: one QoS profile each. Humble
    keeps them as one YAML list in a string, later releases as a list."""
    if isinstance(offered_qos_profiles, str):
        return sum(
            1 for line in offered_qos_profiles.splitlines() if line.startswith("- ")
        )
    return len(offered_qos_profiles or [])


def feedback_message():
    """The engines' action feedback type, or None where rammp_orchestrator_interfaces is not installed."""
    try:
        from rammp_orchestrator_interfaces.action import ExecuteAction
    except ImportError:
        return None
    return ExecuteAction.Impl.FeedbackMessage


def time_bag(bag: Path) -> tuple[list[Run], list[Run], bool]:
    """A rosbag's (directory's) finished runs, the runs it ends in the middle of, and whether it gave phases."""
    import rosbag2_py
    from action_msgs.msg import GoalStatusArray
    from rclpy.serialization import deserialize_message
    from std_msgs.msg import String

    reader = rosbag2_py.SequentialReader()
    reader.open(
        rosbag2_py.StorageOptions(
            uri=str(bag), storage_id=""
        ),  # "": as its metadata.yaml says
        rosbag2_py.ConverterOptions(
            input_serialization_format="cdr", output_serialization_format="cdr"
        ),
    )
    engines = engines_in({t.name: t.type for t in reader.get_all_topics_and_types()})
    if not engines:
        raise SystemExit(
            f"{bag}: no engine's status and execute_action status topics in it"
        )
    feedback = feedback_message()
    if feedback is None:
        engines = {t: e for t, e in engines.items() if not t.endswith(FEEDBACK_SUFFIX)}
    reader.set_filter(rosbag2_py.StorageFilter(topics=list(engines)))
    times = TaskTimes()
    # The metadata counts publishers over the whole bag, not at once: an engine restarted
    # mid-bag counts twice, as two copies up together would. So a warning, not a flag (a
    # flagged run is kept out of the CSVs).
    for info in reader.get_metadata().topics_with_message_count:
        topic = info.topic_metadata
        engine = engines.get(topic.name)
        if engine is not None and topic.name == f"/{engine}/status":
            copies = publishers_offered(topic.offered_qos_profiles)
            if copies > 1:
                print(
                    f"{bag}: {copies} publishers of {topic.name} over the bag (two copies"
                    f" up, or {engine} restarted): check {engine}'s runs",
                    file=sys.stderr,
                )
    runs: list[Run] = []
    now = 0.0
    while reader.has_next():
        topic, data, stamp_ns = reader.read_next()
        now = stamp_ns / 1e9
        engine = engines[topic]
        if topic.endswith(GOAL_STATUS_SUFFIX):
            msg = deserialize_message(data, GoalStatusArray)
            goals = [
                (bytes(s.goal_info.goal_id.uuid), s.status) for s in msg.status_list
            ]
            runs += times.on_goal_status(engine, goals)
        elif topic.endswith(FEEDBACK_SUFFIX):
            progress = deserialize_message(data, feedback).feedback.progress
            times.on_progress(engine, progress.phase, progress.message, now)
        else:
            parsed = parse_status(deserialize_message(data, String).data)
            if parsed is not None:
                wall = datetime.fromtimestamp(now).astimezone()
                runs += times.on_status(engine, *parsed, now, wall)
        runs += times.tick(now)
    unfinished = times.unfinished()
    runs += times.finish()  # ended, their outcome not in the bag
    runs = sorted(
        (run for run in runs if run.end is not None), key=lambda run: run.start
    )
    return runs, unfinished, feedback is not None


def bag_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="task_timer.py bag")
    parser.add_argument("bags", type=Path, nargs="+", help="rosbag directories")
    parser.add_argument(
        "--out",
        type=Path,
        help="append the runs to this directory's day folders (default: print)",
    )
    parser.add_argument(
        "--label", default="", help="with --out: the session folder under each day"
    )
    args = parser.parse_args(argv)
    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
    for bag in args.bags:
        runs, unfinished, with_phases = time_bag(bag)
        for run in runs:
            if args.out is None:
                print(run.text(), end="")
            else:
                write_run(args.out, run, read_label_text(args.label))
        for run in unfinished:
            print(
                f"{bag}: ends during {run.engine} {run.action}: skipped",
                file=sys.stderr,
            )
        note = (
            ""
            if with_phases
            else " (tasks only: no rammp_orchestrator_interfaces here)"
        )
        print(f"{bag}: {len(runs)} runs{note}", file=sys.stderr)
    return 0


def watch(out_dir: Path, ros_args: list[str]) -> None:
    import rclpy
    from action_msgs.msg import GoalStatusArray
    from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
    from std_msgs.msg import String

    rclpy.init(args=ros_args)
    node = rclpy.create_node("task_timer")
    log = node.get_logger()
    times = TaskTimes()
    watched: set[str] = set()
    feedback = feedback_message()
    if feedback is None:
        log.warning(
            "no rammp_orchestrator_interfaces here: timing tasks, not their phases"
        )

    def write(runs: list[Run]) -> None:
        for run in runs:
            if not recording(out_dir):
                log.info(f"not recorded (recording is off): {run.engine} {run.action}")
                continue
            label, day = read_session(out_dir)
            write_run(out_dir, run, label, day)
            log.info((f"[{label}] " if label else "") + run.text().rstrip())

    def on_status(engine: str, msg) -> None:
        parsed = parse_status(msg.data)
        if parsed is not None:
            write(
                times.on_status(
                    engine, *parsed, time.monotonic(), datetime.now().astimezone()
                )
            )

    def on_goal_status(engine: str, msg) -> None:
        goals = [(bytes(s.goal_info.goal_id.uuid), s.status) for s in msg.status_list]
        write(times.on_goal_status(engine, goals))

    def on_feedback(engine: str, msg) -> None:
        progress = msg.feedback.progress
        times.on_progress(engine, progress.phase, progress.message, time.monotonic())

    def discover() -> None:
        topics = dict(node.get_topic_names_and_types())
        for topic, types in topics.items():
            match = STATUS_TOPIC.match(topic)
            if not match or "std_msgs/msg/String" not in types:
                continue
            engine = match.group(1)
            goal_topic = f"/{engine}{GOAL_STATUS_SUFFIX}"
            if engine in watched or goal_topic not in topics:
                continue
            watched.add(engine)
            node.create_subscription(
                String, topic, lambda m, e=engine: on_status(e, m), 10
            )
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
                    f"/{engine}{FEEDBACK_SUFFIX}",
                    lambda m, e=engine: on_feedback(e, m),
                    QoSProfile(depth=50, reliability=ReliabilityPolicy.BEST_EFFORT),
                )
            log.info(f"timing {engine}")
        for engine in watched:
            copies = node.count_publishers(f"/{engine}/status")
            if copies > 1 and copies != copies_seen.get(engine):
                log.warning(
                    f"{copies} copies of {engine} are up (its status has {copies} publishers):"
                    " its times are flagged until one is stopped"
                )
            elif copies <= 1 < copies_seen.get(engine, 1):
                log.info(f"one copy of {engine} again")
            copies_seen[engine] = copies
            times.set_copies(engine, max(copies, 1))

    copies_seen: dict[str, int] = {}
    node.create_timer(2.0, discover)
    node.create_timer(0.5, lambda: write(times.tick(time.monotonic())))
    log.info(
        f"task times go to {out_dir}/<date>/{TEXT_NAME} (and {CSV_NAME}, {PHASES_NAME})"
    )
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass


def main(argv: list[str]) -> int:
    if argv[:1] == ["summary"]:
        parser = argparse.ArgumentParser(prog="task_timer.py summary")
        parser.add_argument(
            "path", type=Path, help="a label's folder, a day's, or the folder of days"
        )
        print(summary(parser.parse_args(argv[1:]).path))
        return 0
    if argv[:1] == ["bag"]:
        return bag_command(argv[1:])
    if argv[:1] == ["next-label"]:
        parser = argparse.ArgumentParser(prog="task_timer.py next-label")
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
        "--label",
        default="",
        help=f"this session's label (default: the next {DEFAULT_LABEL}<n>)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=f"an official dry run: without --label, the next {DRY_RUN_LABEL}<n>",
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="directory for the day folders"
    )
    args, ros_args = parser.parse_known_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    # Anyone on the host can set the label and stop the recording, whoever this runs as
    # (scripts/task_timer.sh does both). Every start is a new session, recording: a stop and
    # the last session's label do not outlive it.
    prefix = DRY_RUN_LABEL if args.dry_run else DEFAULT_LABEL
    label = read_label_text(args.label) or next_label(args.out, today(), prefix)
    write_session(args.out, label, today())
    (args.out / RECORDING_NAME).write_text("on\n")
    for control in (LABEL_NAME, RECORDING_NAME):
        (args.out / control).chmod(0o666)
    watch(args.out, ros_args)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
