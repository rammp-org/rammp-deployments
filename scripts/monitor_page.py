#!/usr/bin/env python3
"""Build the monitor's web page from what the monitor recorded (scripts/monitor.py).

    python3 scripts/monitor_page.py build --from <folder of days> [--from ...] --to <site folder>
                                          [--key <key file>]

A folder of days is the monitor's output, <YYYY-MM-DD>/<label>/ (on the robot,
/home/snorlax/daily/data/monitor), or a copy of it. More than one may be given: the task
timer's older folder has the same layout with task times only. The site folder gets
index.html (scripts/monitor_page.html, as it is) and data.json, which that page reads: per day,
per session, the task runs and their phases, each engine container's load idle and busy, the
idle alerts, and what was running (images, firmware) with what differs from the session before.

With --key the data is written as data.enc in place of data.json: the same JSON, gzipped and
encrypted with the key in that file, so that a site anyone can fetch shows its records only to
someone holding the key. The page takes the key from the link (…/monitor/#<key>) and decrypts
in the browser; `encrypt` says how the file is laid out.

Neither file holds anything of when it was built, so building twice from the same records
gives the same file: scripts/monitor_publish.sh pushes it only when it changed.

Standard library only, and the openssl command for --key: it runs wherever the records were
copied to, not in the robot's stack.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import hmac
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import engine_load
import firmware
import network_load
import task_reasons
import task_timer

PAGE = Path(__file__).with_name("monitor_page.html")
DATA_NAME = "data.json"
ENCRYPTED_NAME = "data.enc"
# The page (monitor_page.html: decrypt) derives the same keys the same way.
KEY_ROUNDS = 100000
MAC_LABEL = b"rammp-monitor-mac:"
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


def network(folder: Path) -> dict | None:
    """network_load.stats of the session, rounded for the page, with the settings it ran
    under; None when the session recorded no network."""
    if not (folder / network_load.CSV_NAME).exists():
        return None
    stats = network_load.stats(folder)
    if stats is None:
        return None

    def rounded(value):
        return round(value, 3) if isinstance(value, float) else value

    found = {k: rounded(v) for k, v in stats.items() if not isinstance(v, list)}
    found["interfaces"] = [
        {k: rounded(v) for k, v in i.items()} for i in stats["interfaces"]
    ]
    found["dropping"] = stats["dropping"]
    settings = network_load.read_settings(folder) or {}
    found["sysctls"] = {
        k: v for k, v in (settings.get("sysctls") or {}).items() if v is not None
    }
    found["mtu"] = {
        name: i.get("mtu")
        for name, i in (settings.get("interfaces") or {}).items()
        if i.get("mtu")
    }
    found["cyclonedds"] = settings.get("cyclonedds") or {}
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
        "network": network(folder),
        "versions": ran,
        "changes": changed,
    }
    times = [run["start"] for run in found["runs"]]
    for name, column in (
        (engine_load.CSV_NAME, "time"),
        (VERSIONS_CSV, "time"),
        (network_load.CSV_NAME, "time"),
    ):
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


def read_key(key_file: Path) -> str:
    """The key: the key file's first line (what the link carries after its #)."""
    lines = key_file.read_text().splitlines()
    if not lines or not lines[0].strip():
        raise SystemExit(f"{key_file}: no key in it")
    return lines[0].strip()


def encrypt(plain: bytes, key_file: Path) -> bytes:
    """`plain`, gzipped and encrypted with the key in `key_file`, for the page to decrypt.

    The layout is what `openssl enc -aes-256-cbc -pbkdf2` writes, then a check on it:
        "Salted__", 8 bytes of salt, the AES-256-CBC ciphertext (PKCS#7 padded), and
        32 bytes of HMAC-SHA256 over all of that.
    The AES key and IV are PBKDF2-HMAC-SHA256 of the key text with that salt (KEY_ROUNDS
    rounds, 48 bytes: key then IV); the HMAC's key is SHA-256 of MAC_LABEL and the key text.
    The salt is taken from the data (an HMAC of it), not drawn at random: the same records
    encrypt to the same bytes, and different records never share a salt's key and IV.
    """
    key = read_key(key_file).encode()
    mac_key = hashlib.sha256(MAC_LABEL + key).digest()
    packed = gzip.compress(plain, mtime=0)
    salt = hmac.new(mac_key, b"salt:" + packed, hashlib.sha256).digest()[:8]
    try:
        sealed = subprocess.run(
            ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-md", "sha256"]
            + ["-iter", str(KEY_ROUNDS), "-S", salt.hex(), "-pass", f"file:{key_file}"],
            input=packed,
            capture_output=True,
            check=True,
        ).stdout
    except FileNotFoundError:
        raise SystemExit("--key needs the openssl command, which is not here") from None
    except subprocess.CalledProcessError as e:
        raise SystemExit(
            f"openssl could not encrypt: {e.stderr.decode().strip()}"
        ) from e
    if not sealed.startswith(
        b"Salted__"
    ):  # an openssl given -S may leave the header out
        sealed = b"Salted__" + salt + sealed
    return sealed + hmac.new(mac_key, sealed, hashlib.sha256).digest()


def build(roots: list[Path], site: Path, key_file: Path | None = None) -> dict:
    """Write the site: the page, and its data, encrypted when a key file is given. The other
    form of the data, left by an earlier build, is removed: a site never has both."""
    data = site_data(roots)
    site.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(PAGE, site / "index.html")
    plain = (json.dumps(data, separators=(",", ":"), sort_keys=True) + "\n").encode()
    if key_file is None:
        (site / DATA_NAME).write_bytes(plain)
        (site / ENCRYPTED_NAME).unlink(missing_ok=True)
    else:
        (site / ENCRYPTED_NAME).write_bytes(encrypt(plain, key_file))
        (site / DATA_NAME).unlink(missing_ok=True)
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
    make.add_argument(
        "--key",
        type=Path,
        help="a file whose first line is the key: write data.enc, encrypted with it",
    )
    args = parser.parse_args(argv)
    data = build(args.roots, args.site, args.key)
    sessions = sum(len(day["sessions"]) for day in data["days"])
    print(f"{args.site}: {len(data['days'])} days, {sessions} sessions")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
