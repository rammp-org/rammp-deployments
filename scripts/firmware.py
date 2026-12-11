#!/usr/bin/env python3
"""What the chair's boards (MIB, HMI, PACE) run: version, build time and more, per board.

    python3 scripts/firmware.py                  # ask now and print, from the host

The firmware part of scripts/monitor.py (the manifest's monitor node), which asks when it starts
and at each new session, and writes the answers to the session's firmware.json. The MIB answers
"MIB?" on UDP 5556 with its service link's info JSON; the PACE boards (pace-racer-fw) and the HMI
(pace-hmi-fw) answer "PACE?" on the same port. One datagram back each, so asking never takes the
boards' single TCP service client's place. It needs a host on the board network (the monitor's
host networking reaches it).
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

NAME = "firmware.json"

BOARD_NET = "192.168.4.255"  # the robot's board network (network.yaml: eno1), broadcast
BOARD_PORT = 5556
BOARD_QUERIES = (b"MIB?", b"PACE?")
BOARD_WAIT_S = 1.0  # how long one ask waits for replies
# Until a board answers, ask this often; then ask again until this long after the first answer,
# so boards that boot slower than the first one (the chair just switched on) are in.
BOARD_RETRY_S = 10.0
BOARD_SETTLE_S = 30.0
# What a board's entry keeps of its reply. The rest (the MIB's health, the PACE boards' network
# counters) is live state, not what is flashed.
BOARD_KEYS = (
    "product",
    "project",
    "version",
    "built",
    "idf",
    "partition",
    "pending_verify",
    "reset_reason",
    "uptime_s",
    "mac",
    "axis",
    "axis_name",
    "api",
    "motor",
)


def query_boards(
    address: str = BOARD_NET,
    port: int = BOARD_PORT,
    queries: tuple[bytes, ...] = BOARD_QUERIES,
    wait_s: float = BOARD_WAIT_S,
) -> dict[str, dict]:
    """Every reply to `queries` within `wait_s`, by the sender's IP, cut to BOARD_KEYS.

    A reply that is not a JSON object is kept as {"raw": <text>}, so a board on firmware that
    answers differently still shows up.
    """
    replies: dict[str, dict] = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for query in queries:
            sock.sendto(query, (address, port))
        deadline = time.monotonic() + wait_s
        while (left := deadline - time.monotonic()) > 0:
            sock.settimeout(left)
            try:
                data, (ip, _) = sock.recvfrom(65536)
            except socket.timeout:
                break
            text = data.decode("utf-8", errors="replace").strip()
            try:
                reply = json.loads(text)
            except ValueError:
                reply = None
            if isinstance(reply, dict):
                replies[ip] = {k: reply[k] for k in BOARD_KEYS if k in reply}
            else:
                replies[ip] = {"raw": text[:500]}
    return replies


def by_address(boards: dict[str, dict]) -> list[tuple[str, dict]]:
    return sorted(boards.items(), key=lambda kv: socket.inet_aton(kv[0]))


def board_name(ip: str, board: dict) -> str:
    """ "RAMMP MIB", "PACE RACER drive_left", or the IP when the board said neither."""
    return " ".join(str(board[k]) for k in ("product", "axis_name") if k in board) or ip


def board_version(board: dict) -> str:
    """ "bd7af08 (built Dec  7 2026 17:45:21)"."""
    built = f" (built {board['built']})" if "built" in board else ""
    return f"{board.get('version', board.get('raw', '?'))}{built}"


def boards_line(boards: dict[str, dict]) -> str:
    """For reading: "RAMMP MIB bd7af08 (built Dec  7 2026 17:45:21), PACE RACER drive_left ..."."""
    parts = [f"{board_name(ip, b)} {board_version(b)}" for ip, b in by_address(boards)]
    return ", ".join(parts) or "no board answered"


def board_versions(boards: dict[str, dict]) -> dict[tuple[str, str], str]:
    """(kind, name) -> version, for the monitor's versions part: "RAMMP MIB (192.168.4.1)"."""
    return {
        ("firmware", f"{board_name(ip, b)} ({ip})"): board_version(b)
        for ip, b in by_address(boards)
    }


def _flashed(boards: list[dict]) -> list[dict]:
    """Boards less what changes by itself (uptime_s): a new answer that only differs in it is
    not a change."""
    return [{k: v for k, v in b.items() if k != "uptime_s"} for b in boards]


class Firmware:
    """What the chair's boards run, asked on a thread of its own.

    start() asks every BOARD_RETRY_S until a board answers, then on until BOARD_SETTLE_S after
    that first answer, the replies merged by IP. Not again after, until ask_again() (the monitor
    calls it at each new session): a board reflashed mid-session shows in the next one.
    boards() is what has answered so far in the current round.
    """

    def __init__(
        self,
        query=query_boards,
        retry_s=BOARD_RETRY_S,
        settle_s=BOARD_SETTLE_S,
        log=print,
    ):
        self.query = query
        self.retry_s = retry_s
        self.settle_s = settle_s
        self.log = log
        self.asked: datetime | None = None
        self._boards: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def ask_again(self) -> None:
        """A new round, forgetting the last: a board gone since is not carried over. None while
        a round is still under way (it is asking already)."""
        if self.thread is not None and self.thread.is_alive():
            return
        with self._lock:
            self._boards, self.asked = {}, None
        self.start()

    def run(self) -> None:
        first = None
        while True:
            try:
                got = self.query()
            except OSError as e:  # no route yet (eno1 down): try again
                self.log(f"asking the boards their firmware failed: {e}")
                got = {}
            now = time.monotonic()
            with self._lock:
                self._boards.update(got)
                if got:
                    self.asked = datetime.now().astimezone()
            if got and first is None:
                first = now
            if first is not None and now - first >= self.settle_s:
                break
            time.sleep(self.retry_s)
        self.log(f"firmware: {boards_line(self.boards())}")

    def boards(self) -> dict[str, dict]:
        with self._lock:
            return dict(self._boards)

    def record(self) -> dict | None:
        """firmware.json's content: None until a board has answered."""
        boards = self.boards()
        if not boards:
            return None
        return {
            "asked": self.asked.isoformat(timespec="seconds"),
            "boards": [{"ip": ip, **board} for ip, board in by_address(boards)],
        }

    def write(self, folder: Path) -> bool:
        """Write firmware.json into a session folder when it has none, or when what is flashed
        has changed since (a slower board answered; uptime_s alone is not a change). Nothing
        until a board has answered."""
        record = self.record()
        if record is None:
            return False
        path = folder / NAME
        try:
            if _flashed(json.loads(path.read_text())["boards"]) == _flashed(
                record["boards"]
            ):
                return False
        except (OSError, ValueError, KeyError, TypeError):
            pass
        folder.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=1) + "\n")
        return True


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--board-net", default=BOARD_NET, help="a broadcast address")
    parser.add_argument("--wait", type=float, default=BOARD_WAIT_S, help="seconds")
    parser.add_argument("--json", action="store_true", help="print the replies as JSON")
    args = parser.parse_args(argv)
    boards = query_boards(args.board_net, wait_s=args.wait)
    if args.json:
        print(json.dumps(dict(by_address(boards)), indent=1))
    else:
        for ip, board in by_address(boards):
            print(f"{ip:<15} {board_name(ip, board):<24} {board_version(board)}")
        if not boards:
            print("no board answered", file=sys.stderr)
    return 0 if boards else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
