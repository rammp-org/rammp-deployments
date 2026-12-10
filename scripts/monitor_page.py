#!/usr/bin/env python3
"""Build the monitor's web page from what the monitor recorded (scripts/monitor.py).

    python3 scripts/monitor_page.py build --from <folder of days> [--from ...] --to <site folder>

A folder of days is the monitor's output, <YYYY-MM-DD>/<label>/ (on the robot,
/home/snorlax/daily/data/monitor), or a copy of it. More than one may be given: the task
timer's older folder has the same layout with task times only. The site folder gets
index.html (scripts/monitor_page.html, as it is) and data.json, which that page reads: per day,
per session, the task runs and their phases, each engine container's load idle and busy, the
idle alerts, and what was running (images, firmware) with what differs from the session before.

data.json holds nothing of when it was built, so building twice from the same records gives the
same file: scripts/monitor_publish.sh pushes it only when it changed.

Standard library only: it runs wherever the records were copied to, not in the robot's stack.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
from pathlib import Path

import engine_load
import firmware
import task_reasons
import task_timer

PAGE = Path(__file__).with_name("monitor_page.html")
DATA_NAME = "data.json"
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
VERSIONS_CSV = (
    "versions.csv"  # monitor.py's, which this cannot import: that one needs ROS
)
# What identifies a build in a version, for telling a rebuilt image from the same one: the
# short image id in brackets, else the whole text (firmware, diagnostics).
IMAGE_ID = re.compile(r"\(([0-9a-f]{12})\)")


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def runs(folder: Path) -> list[dict]:
    """Every task run of a session, oldest first, each with its phases.

    A run timed while two copies of its engine were up (task_times_flagged.csv) has `copies`;
    one that did not succeed has `reasons` where the monitor recorded any (task_reasons.csv):
    [source, text] each, the engine's answer and then the errors it logged.
    """
    reasons = task_reasons.read(folder)
    phases: dict[tuple[str, str, str], list[list]] = {}
    for name in (task_timer.PHASES_NAME, task_timer.FLAGGED_PHASES_NAME):
        for row in _rows(folder / name):
            key = (row["task_start"], row["engine"], row["action"])
            phases.setdefault(key, []).append(
                [row["phase"], round(float(row["duration_s"]), 1)]
            )
    found = []
    for name in (task_timer.CSV_NAME, task_timer.FLAGGED_NAME):
        for row in _rows(folder / name):
            run = {
                "start": row["start"],
                "engine": row["engine"],
                "action": row["action"],
                "duration_s": round(float(row["duration_s"]), 1),
                "paused_s": round(float(row["paused_s"] or 0), 1),
                "outcome": row["outcome"],
                "phases": phases.get((row["start"], row["engine"], row["action"]), []),
            }
            if row.get("copies"):
                run["copies"] = int(row["copies"])
            why = reasons.get((row["start"], row["engine"], row["action"]))
            if why:
                why = sorted(why, key=lambda r: r["source"] == "log")
                run["reasons"] = [[r["source"], r["text"]] for r in why]
            found.append(run)
    return sorted(found, key=lambda run: run["start"])


def load(folder: Path) -> list[dict]:
    """engine_load.load_stats of the session, rounded for the page."""
    path = folder / engine_load.CSV_NAME
    if not path.exists():
        return []
    stats = engine_load.load_stats([path])
    for entry in stats:
        for kind in ("idle", "busy"):
            if entry[kind]:
                entry[kind] = {k: round(v, 1) for k, v in entry[kind].items()}
    return stats


def versions(folder: Path) -> tuple[list[dict], list[dict]]:
    """What ran in a session: (everything that was up at any time in it, the changes in it).

    The first is one entry per name and kind with its last version, `gone` when it had stopped
    by the end. The second is versions.csv after its opening rows: what came up, went, or
    changed version while the session ran.
    """
    current: dict[tuple[str, str], dict] = {}
    changes = []
    for row in _rows(folder / VERSIONS_CSV):
        key = (row["kind"], row["name"])
        entry = {"kind": row["kind"], "name": row["name"], "version": row["version"]}
        if row["change"] == "gone":
            entry["gone"] = True
        current[key] = entry
        if row["change"] != "start":
            changes.append({**entry, "time": row["time"], "change": row["change"]})
            changes[-1].pop("gone", None)
    if not any(kind == "firmware" for kind, _ in current):
        try:
            record = json.loads((folder / firmware.NAME).read_text())
            boards = {b["ip"]: b for b in record["boards"]}
            for (kind, name), version in firmware.board_versions(boards).items():
                current[(kind, name)] = {"kind": kind, "name": name, "version": version}
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return [current[key] for key in sorted(current)], changes


def build_of(version: str) -> str:
    found = IMAGE_ID.search(version)
    return found.group(1) if found else version


def differences(before: list[dict], after: list[dict]) -> list[dict]:
    """What differs in `after` from `before` (two sessions' `versions`): a name that is new,
    one that is no longer there, and one whose build is another. Stopped ones count as not
    there."""
    old = {(v["kind"], v["name"]): v["version"] for v in before if not v.get("gone")}
    new = {(v["kind"], v["name"]): v["version"] for v in after if not v.get("gone")}
    found = []
    for key in sorted(set(old) | set(new)):
        was, now = old.get(key), new.get(key)
        if was is not None and now is not None and build_of(was) == build_of(now):
            continue
        entry = {"kind": key[0], "name": key[1]}
        if was is not None:
            entry["was"] = was
        if now is not None:
            entry["now"] = now
        found.append(entry)
    return found


def _alerts(folder: Path) -> list[str]:
    path = folder / engine_load.ALERTS_NAME
    return path.read_text().splitlines() if path.exists() else []


def session(folder: Path, source: str) -> dict | None:
    """One session's page data, or None when the folder recorded nothing the page shows."""
    ran, changed = versions(folder)
    found = {
        "label": folder.name,
        "source": source,
        "runs": runs(folder),
        "load": load(folder),
        "alerts": _alerts(folder),
        "versions": ran,
        "changes": changed,
    }
    times = [run["start"] for run in found["runs"]]
    for name, column in ((engine_load.CSV_NAME, "time"), (VERSIONS_CSV, "time")):
        rows = _rows(folder / name)
        if rows:
            times += [rows[0][column], rows[-1][column]]
    if not times:
        return None
    found["first"], found["last"] = min(times), max(times)
    return found


def site_data(roots: list[Path]) -> dict:
    """Every day and session under the roots, oldest first, and when the newest record is from.

    Each session with versions also gets `differs`: `differences` from the session with
    versions before it, whatever the day. A session two roots both have (the day the task
    timer and the monitor both ran) is the first root's.
    """
    days: dict[str, list[dict]] = {}
    seen: set[tuple[str, str]] = set()
    for root in roots:
        for day in sorted(root.iterdir()) if root.is_dir() else []:
            if not (day.is_dir() and DAY.match(day.name)):
                continue
            for folder in sorted(day.iterdir()):
                if not folder.is_dir() or (day.name, folder.name) in seen:
                    continue
                found = session(folder, root.name)
                if found:
                    seen.add((day.name, folder.name))
                    days.setdefault(day.name, []).append(found)
    before = None
    for day in sorted(days):
        days[day].sort(key=lambda s: (s["first"], s["label"]))
        for found in days[day]:
            if not found["versions"]:
                continue
            if before is not None:
                found["differs"] = {
                    "from": before[0],
                    "what": differences(before[1], found["versions"]),
                }
            before = (f"{day} {found['label']}", found["versions"])
    lasts = [s["last"] for sessions in days.values() for s in sessions]
    return {
        "updated": max(lasts) if lasts else None,
        "idle_cpu_limit": engine_load.IDLE_CPU_LIMIT,
        "days": [{"day": day, "sessions": days[day]} for day in sorted(days)],
    }


def build(roots: list[Path], site: Path) -> dict:
    data = site_data(roots)
    site.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(PAGE, site / "index.html")
    (site / DATA_NAME).write_text(
        json.dumps(data, separators=(",", ":"), sort_keys=True) + "\n"
    )
    return data


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="monitor_page.py")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("build", help="write index.html and data.json")
    make.add_argument(
        "--from",
        dest="roots",
        type=Path,
        action="append",
        required=True,
        help="a folder of days (the monitor's output); repeat for more",
    )
    make.add_argument("--to", dest="site", type=Path, required=True)
    args = parser.parse_args(argv)
    data = build(args.roots, args.site)
    sessions = sum(len(day["sessions"]) for day in data["days"])
    print(f"{args.site}: {len(data['days'])} days, {sessions} sessions")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
