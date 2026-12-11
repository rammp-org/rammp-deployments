#!/usr/bin/env python3
"""Why a task did not succeed (the monitor's reasons part): what its engine answered, and the
errors it logged meanwhile.

Four sources, each a row of a session's task_reasons.csv, under the run they belong to (its
start, engine and action, as in task_times.csv):

    result  the engine's answer to the goal: its error code, whether it calls the failure
            recoverable, and what it suggests. The monitor asks for it once the run is over
            (scripts/monitor.py), so it costs the task nothing; an engine that died has none.
    log     each error the engine's node logged while the run was under way (/rosout, level
            ERROR and up), with how far into the run it came. These are there for an engine
            that died, too.
    warning the engine's last warnings of the run (level WARN), kept only when it logged no
            error: a run the operator stopped says so in a warning ("UI: Stop pressed;
            cancelling the action") and nowhere else.
    none    one row saying so, when the engine gave no error code and logged nothing at
            warning or above (an engine that went away mid-run): the run was looked at, and
            there was nothing to find.

No ROS here: scripts/monitor.py feeds it. `python3 scripts/task_reasons.py <folder>` prints a
session's, a day's, or every day's.
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

NAME = "task_reasons.csv"
FIELDS = ("task_start", "engine", "action", "source", "at_s", "text")
ERROR_LEVEL = 40  # rcl_interfaces/msg/Log: ERROR; FATAL is 50
WARN_LEVEL = 30
# How many of a run's last warnings stand in for errors it did not log.
WARN_LINES = 3
SILENT = "the engine gave no error code and logged no warning or error"
# An engine in a loop can log the same error many times a second: what one run keeps.
MAX_LINES = 20
MAX_TEXT = 500


def node_engine(name: str, engines: set[str]) -> str | None:
    """The engine a logger belongs to: its node is named for it ("fridge", or a logger under
    it, "fridge.planner")."""
    head = name.split(".", 1)[0]
    return head if head in engines else None


class EngineErrors:
    """The errors each engine logged lately, in; a finished run's, out."""

    def __init__(self):
        self._lines: dict[str, list[tuple[float, str]]] = {}
        self._warnings: dict[str, list[tuple[float, str]]] = {}

    def on_log(self, engine: str, level: int, text: str, now: float) -> None:
        if level < WARN_LEVEL:
            return
        errors = level >= ERROR_LEVEL
        lines = (self._lines if errors else self._warnings).setdefault(engine, [])
        text = " ".join(text.split())[:MAX_TEXT]
        if lines and lines[-1][1] == text:
            return  # said again: once is the reason
        lines.append((now, text))
        del lines[: -(MAX_LINES if errors else WARN_LINES)]

    def take(self, engine: str, since: float) -> list[tuple[float, str]]:
        """The engine's errors from `since` (a run's start) on; the engine's are forgotten."""
        return [line for line in self._lines.pop(engine, []) if line[0] >= since]

    def take_warnings(self, engine: str, since: float) -> list[tuple[float, str]]:
        """The engine's last warnings from `since` on; forgotten as its errors are."""
        return [line for line in self._warnings.pop(engine, []) if line[0] >= since]


def _row(run_row: dict, source: str, at_s: str, text: str) -> dict:
    return {
        "task_start": run_row["start"],
        "engine": run_row["engine"],
        "action": run_row["action"],
        "source": source,
        "at_s": at_s,
        "text": text,
    }


def log_rows(
    run_row: dict, start: float, lines: list[tuple[float, str]], source: str = "log"
) -> list[dict]:
    """Rows for a run's logged errors (or, with source "warning", its warnings). `run_row` is
    task_timer.Run.row(); `start` the run's start on the clock the lines were stamped with."""
    return [_row(run_row, source, f"{at - start:.1f}", text) for at, text in lines]


def silent_row(run_row: dict) -> list[dict]:
    """The row of a run that did not succeed and gave no reason anywhere."""
    return [_row(run_row, "none", "", SILENT)]


def result_rows(
    run_row: dict,
    error_code: str,
    recoverable: bool,
    suggestions: list[str],
) -> list[dict]:
    """Rows for the engine's answer to a goal that did not succeed: none when it says nothing."""
    rows = []
    if error_code:
        tail = "recoverable" if recoverable else "not recoverable"
        rows.append(_row(run_row, "result", "", f"{error_code[:MAX_TEXT]} ({tail})"))
    rows += [
        _row(run_row, "suggestion", "", " ".join(text.split())[:MAX_TEXT])
        for text in suggestions
        if text.strip()
    ]
    return rows


def append_rows(folder: Path, rows: list[dict]) -> None:
    if not rows:
        return
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / NAME
    new = not path.exists()
    with path.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            writer.writeheader()
        writer.writerows(rows)


def read(folder: Path) -> dict[tuple[str, str, str], list[dict]]:
    """A session's reasons by run: (start, engine, action) -> its rows, as written."""
    path = folder / NAME
    by: dict[tuple[str, str, str], list[dict]] = {}
    if path.exists():
        with path.open(newline="") as f:
            for row in csv.DictReader(f):
                key = (row["task_start"], row["engine"], row["action"])
                by.setdefault(key, []).append(row)
    return by


def summary(path: Path) -> str:
    """Every run with a reason, oldest first, and its reasons under it."""
    if not path.exists():
        raise SystemExit(f"{path}: no such folder")
    top = path if path.is_dir() else path.parent
    files = sorted(top.rglob(NAME))
    if not files:
        raise SystemExit(f"{top}: no {NAME} in it or in a folder under it")
    lines = []
    for found in files:
        for (start, engine, action), rows in sorted(read(found.parent).items()):
            lines.append(f"{start[:19].replace('T', ' ')}  {engine} / {action}")
            for row in rows:
                at = f"{float(row['at_s']):>6.1f} s" if row["at_s"] else f"{'':>8}"
                lines.append(f"    {row['source']:<10} {at}  {row['text']}")
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        sys.exit(0 if len(sys.argv) == 2 else 2)
    print(summary(Path(sys.argv[1])))
