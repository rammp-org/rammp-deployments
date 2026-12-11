#!/usr/bin/env python3
"""Cap the log file Docker keeps for every container, and report what the stack's logs take on disk.

    sudo python3 scripts/docker_logs.py install   set the limit in /etc/docker/daemon.json
         python3 scripts/docker_logs.py check     report each piece; exit 1 if the limit is not set
    sudo python3 scripts/docker_logs.py undo      take the limit out again

Every line a node prints is written to disk twice: by Docker (its json-file log driver, one file a
container under /var/lib/docker/containers, no size limit by default) and by sheppy, which follows
`docker logs` into <sheppy home>/logs/<node>/<start time>.log (the newest 5 runs a node are kept:
`keep_runs` in sheppyd.json). sheppy reads a container's output through `docker logs`, so Docker's
copy cannot be turned off (the `none` driver has no `docker logs`); it can be capped.

install adds `log-opts` (LIMITS) for the json-file driver to daemon.json and keeps every other key
(the NVIDIA runtime's are there). The file as it was is kept beside it (daemon.json.before-log-limits).
Where `dockerd` is on the PATH the new file is checked with `dockerd --validate` before it replaces
the old one. Nothing is restarted: the limit holds for containers created after Docker next restarts
(`sudo systemctl restart docker`, with the stack down: it stops every container).

Standard library only, so it runs under sudo without uv.

Exit status: 0 ok, 1 the limit is not in effect (check), 2 daemon.json is not usable and nothing changed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DAEMON_JSON = Path("/etc/docker/daemon.json")
DRIVER = "json-file"
# 2 files of 10 MB a container: its newest ~10-20 MB of output, where sheppy's own copy has the whole run
LIMITS = {"max-size": "10m", "max-file": "2"}
BACKUP_SUFFIX = ".before-log-limits"


class ConfigError(Exception):
    """daemon.json is not usable as it is. Nothing changed."""


def read(path: Path) -> dict:
    """daemon.json as a dict; {} where there is none."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    try:
        config = json.loads(text) if text.strip() else {}
    except ValueError as e:
        raise ConfigError(f"{path} is not JSON ({e})") from e
    if not isinstance(config, dict):
        raise ConfigError(f"{path} is not a JSON object")
    return config


def limited(config: dict) -> bool:
    """Whether `config` caps the json-file log as LIMITS does."""
    opts = config.get("log-opts")
    return (
        config.get("log-driver", DRIVER) == DRIVER
        and isinstance(opts, dict)
        and all(opts.get(k) == v for k, v in LIMITS.items())
    )


def with_limits(config: dict) -> dict:
    """`config` with LIMITS set and every other key as it was. Refuses a host that logs some other way."""
    driver = config.get("log-driver", DRIVER)
    if driver != DRIVER:
        raise ConfigError(
            f"log-driver is {driver!r}, not {DRIVER!r}: this host's logging was set up on purpose; "
            "its limits are its own to set"
        )
    opts = config.get("log-opts", {})
    if not isinstance(opts, dict):
        raise ConfigError("log-opts is not an object")
    return {**config, "log-driver": DRIVER, "log-opts": {**opts, **LIMITS}}


def without_limits(config: dict) -> dict:
    """`config` with what with_limits set taken out; a log-opts key that is not LIMITS' stays."""
    out = dict(config)
    opts = out.get("log-opts")
    if isinstance(opts, dict):
        rest = {k: v for k, v in opts.items() if not (k in LIMITS and v == LIMITS[k])}
        if rest:
            out["log-opts"] = rest
        else:
            out.pop("log-opts")
            if out.get("log-driver") == DRIVER:
                out.pop("log-driver")  # (the default: written by install)
    return out


def validate(path: Path) -> None:
    """Have dockerd check the file, where there is a dockerd to ask."""
    dockerd = shutil.which("dockerd")
    if dockerd is None:
        return
    done = subprocess.run(
        [dockerd, "--validate", "--config-file", str(path)],
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise ConfigError(
            f"dockerd refuses the new file: {(done.stderr or done.stdout).strip()}"
        )


def write(path: Path, config: dict) -> None:
    """Replace `path` with `config`, checked first; the file as it was is kept beside it, once."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(config, indent=4) + "\n")
        os.chmod(tmp, 0o644)
        validate(Path(tmp))
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        if path.exists() and not backup.exists():
            shutil.copy2(path, backup)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def size(path: Path) -> int | None:
    """Bytes under `path` (a file or a folder); None where it cannot be read."""
    try:
        if path.is_file():
            return path.stat().st_size
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
    except OSError:
        return None


def mb(n: int | None) -> str:
    return "unreadable (try sudo)" if n is None else f"{n / 1e6:.1f} MB"


def containers() -> list[tuple[str, str, str, int | None]]:
    """(name, log driver, its options, the log file's size) of every container; [] without docker."""
    if shutil.which("docker") is None:
        return []
    ids = subprocess.run(
        ["docker", "ps", "-aq"], capture_output=True, text=True
    ).stdout.split()
    if not ids:
        return []
    fmt = "{{.Name}}\t{{.HostConfig.LogConfig.Type}}\t{{json .HostConfig.LogConfig.Config}}\t{{.LogPath}}"
    out = subprocess.run(
        ["docker", "inspect", "-f", fmt, *ids], capture_output=True, text=True
    ).stdout
    rows = []
    for line in out.splitlines():
        name, driver, opts, log = (line.split("\t") + ["", "", ""])[:4]
        rows.append((name.lstrip("/"), driver, opts, size(Path(log)) if log else None))
    return rows


def sheppy_logs() -> Path:
    home = os.environ.get("SHEPPY_HOME") or os.path.expanduser("~/.sheppy")
    try:
        configured = json.loads((Path(home) / "sheppyd.json").read_text()).get(
            "log_dir"
        )
    except (OSError, ValueError, AttributeError):
        configured = None
    return Path(os.path.expanduser(configured)) if configured else Path(home) / "logs"


def check(path: Path) -> int:
    config = read(path)
    ok = limited(config)
    said = ", ".join(f"{k}={v}" for k, v in LIMITS.items())
    if ok:
        print(f"ok    {path} caps each container's log ({said})")
    else:
        print(
            f"FAIL  {path} sets no limit on a container's log -- fix: sudo python3 {sys.argv[0]} install"
        )
    for name, driver, opts, n in containers():
        capped = driver != DRIVER or '"max-size"' in opts
        note = (
            ""
            if capped
            else "  (no limit: created before the limit; recreated on its next start)"
        )
        print(f"      {name}: {driver} {opts} {mb(n)}{note}")
    logs = sheppy_logs()
    if logs.exists():
        print(
            f"      sheppy's copies in {logs}: {mb(size(logs))} (the newest keep_runs runs a node)"
        )
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("verb", choices=("install", "check", "undo"))
    parser.add_argument(
        "--file", type=Path, default=DAEMON_JSON, help="daemon.json (for a test)"
    )
    args = parser.parse_args(argv)
    try:
        if args.verb == "check":
            return check(args.file)
        config = read(args.file)
        new = with_limits(config) if args.verb == "install" else without_limits(config)
        if new == config:
            print(f"{args.file}: nothing to change")
            return 0
        write(args.file, new)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except PermissionError as e:
        print(f"error: {e} (run with sudo)", file=sys.stderr)
        return 2
    print(
        f"{args.file}: written. It holds for containers created after Docker restarts:"
    )
    print(
        "  sheppy down && sudo systemctl restart docker   # stops every container: with the stack down"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
