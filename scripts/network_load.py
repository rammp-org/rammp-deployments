#!/usr/bin/env python3
"""The host's network as DDS loads it: datagrams in and out, the ones the kernel dropped and
whose socket dropped them, fragments, each interface's traffic, and the settings in force.

    python3 scripts/network_load.py summary /home/snorlax/daily/data/monitor/2026-12-10/session_5
    python3 scripts/network_load.py now          # one interval of this host, printed

The network part of scripts/monitor.py (the manifest's monitor node). It reads the kernel's
counters and asks the kernel for its UDP sockets; it sends nothing on any network and
subscribes to nothing, so it costs the DDS graph nothing. The node's container shares the
host's network (network_mode: host), so the counters are the host's.

What each number says about Cyclone DDS's settings:

    receive-buffer drops   datagrams that reached a socket whose buffer was full (Udp
                           RcvbufErrors): the reader was slower than the writer for longer
                           than the buffer holds. Cyclone's SocketReceiveBufferSize, capped
                           by the host's net.core.rmem_max (config/hosts/jetson-agx-orin).
                           network_drops.csv names the container whose socket dropped, and
                           the buffer that socket really has.
    fragments              Cyclone sends a sample larger than its MaxMessageSize as several
                           datagrams, and the kernel splits a datagram larger than the
                           interface's MTU into IP fragments (ReasmReqds in, FragCreates
                           out). One fragment lost and the whole datagram is (ReasmFails):
                           that is what MaxMessageSize and FragmentSize trade against.
                           Loopback's MTU is 65536, so local traffic is not fragmented.
    send-buffer errors     a writer faster than its socket drains (Udp SndbufErrors):
                           SocketSendBufferSize, net.core.wmem_max.
    softnet drops          packets dropped before any socket, the per-CPU backlog full
                           (net.core.netdev_max_backlog); squeezed: receive processing ran
                           out of its budget (net.core.netdev_budget).
    interfaces             where DDS traffic goes (the interface the robot's cyclonedds.xml
                           names, loopback for nodes on this host), and how much of it is
                           multicast (AllowMulticast).

Every INTERVAL_S, in the monitor's session folder, <out>/<YYYY-MM-DD>/<label>/:
    network.csv             a row per interval: datagrams and fragments per second, the
                            drops and errors in it, UDP sockets open, the graph's nodes and
                            topics
    network_interfaces.csv  a row per interface with traffic in the interval: Mbit/s and
                            packets/s each way, multicast in, drops and errors
    network_drops.csv       a row per socket that dropped in the interval: its container
                            ("host" when none), port, receive buffer and what was queued
    network.json            once a session: the sysctls, each interface's MTU and speed, and
                            the Cyclone DDS configuration (CYCLONEDDS_URI and its files)

A socket's container is the cgroup the socket was made in (the kernel says which), matched to
the containers' cgroups under CGROUP_ROOT. A kernel built without UDP sock_diag (the Jetson's:
CONFIG_INET_UDP_DIAG is off) says neither that nor the buffer's size: the sockets then come
from /proc/net/udp, and a socket that drops is matched to the container whose process holds
it open, which needs the host's processes in view (pid: host, and SYS_PTRACE to read their
open files); without them its container is "unknown". Containers with a network of their own (not
network_mode: host) keep their own counters and sockets: they are not seen here.

`summary` needs no ROS: plain Python on the files in the folder it is given and under it.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import socket
import statistics
import struct
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_load

FIELDS = (
    "time",
    "udp_in_s",
    "udp_out_s",
    "rcvbuf_drops",
    "sndbuf_errors",
    "udp_in_errors",
    "no_port",
    "frags_in_s",
    "frags_out_s",
    "reasm_fails",
    "softnet_drops",
    "softnet_squeezed",
    "udp_sockets",
    "nodes",
    "topics",
)
INTERFACE_FIELDS = (
    "time",
    "interface",
    "rx_mbit",
    "tx_mbit",
    "rx_pkt_s",
    "tx_pkt_s",
    "rx_multicast_s",
    "rx_drops",
    "tx_drops",
    "rx_errors",
    "tx_errors",
)
DROP_FIELDS = ("time", "container", "port", "rcvbuf_kb", "queued_kb", "drops")
CSV_NAME = "network.csv"
INTERFACES_NAME = "network_interfaces.csv"
DROPS_NAME = "network_drops.csv"
SETTINGS_NAME = "network.json"

INTERVAL_S = 5.0
PROC = Path("/proc")
SYS_NET = Path("/sys/class/net")

# The sysctls that bound what Cyclone can ask of a socket, and the kernel's own queues.
SYSCTLS = (
    "net/core/rmem_max",
    "net/core/rmem_default",
    "net/core/wmem_max",
    "net/core/wmem_default",
    "net/core/netdev_max_backlog",
    "net/core/netdev_budget",
    "net/ipv4/udp_mem",
    "net/ipv4/udp_rmem_min",
    "net/ipv4/ipfrag_high_thresh",
    "net/ipv4/ipfrag_time",
)
ENVIRONMENT = ("RMW_IMPLEMENTATION", "ROS_DOMAIN_ID", "CYCLONEDDS_URI")


# --- the kernel's counters -------------------------------------------------------------------


def read_snmp(proc: Path = PROC) -> dict[str, int]:
    """/proc/net/snmp's Ip and Udp counters, as "Udp.RcvbufErrors" -> its value."""
    found: dict[str, int] = {}
    lines = (proc / "net" / "snmp").read_text().splitlines()
    for names, values in zip(lines[::2], lines[1::2]):
        group = names.split(":", 1)[0]
        if group not in ("Ip", "Udp"):
            continue
        for name, value in zip(names.split()[1:], values.split()[1:]):
            found[f"{group}.{name}"] = int(value)
    return found


def read_softnet(proc: Path = PROC) -> dict[str, int]:
    """/proc/net/softnet_stat over every CPU: packets dropped and times squeezed."""
    dropped = squeezed = 0
    for line in (proc / "net" / "softnet_stat").read_text().splitlines():
        columns = line.split()
        if len(columns) >= 3:
            dropped += int(columns[1], 16)
            squeezed += int(columns[2], 16)
    return {"softnet.dropped": dropped, "softnet.squeezed": squeezed}


def read_interfaces(proc: Path = PROC) -> dict[str, dict[str, int]]:
    """/proc/net/dev: interface -> its counters (rx_bytes, rx_packets, ..., tx_drop)."""
    names = [
        "rx_" + n
        for n in [
            "bytes",
            "packets",
            "errs",
            "drop",
            "fifo",
            "frame",
            "compressed",
            "multicast",
        ]
    ] + [
        "tx_" + n
        for n in [
            "bytes",
            "packets",
            "errs",
            "drop",
            "fifo",
            "colls",
            "carrier",
            "compressed",
        ]
    ]
    found = {}
    for line in (proc / "net" / "dev").read_text().splitlines()[2:]:
        name, _, numbers = line.partition(":")
        values = numbers.split()
        if len(values) >= len(names):
            found[name.strip()] = dict(zip(names, map(int, values)))
    return found


# --- the kernel's UDP sockets ------------------------------------------------------------------


@dataclass(frozen=True)
class Socket:
    """One UDP socket as the kernel reports it (sock_diag)."""

    inode: int
    port: int
    cgroup: int = (
        0  # the id of the cgroup it was made in; 0 when the kernel does not say
    )
    rcvbuf: int = 0  # its receive buffer, bytes: what it got, whatever it asked for
    queued: int = 0  # bytes waiting in that buffer now
    drops: int = 0  # datagrams it has dropped since it was opened


_NETLINK_SOCK_DIAG = 4
_SOCK_DIAG_BY_FAMILY = 20
_NLMSG_ERROR, _NLMSG_DONE = 2, 3
_NLM_F_REQUEST, _NLM_F_DUMP = 0x1, 0x300
_INET_DIAG_SKMEMINFO, _INET_DIAG_CGROUP_ID = 7, 21
_HEADER = struct.Struct("=IHHII")  # nlmsghdr: length, type, flags, sequence, port id
_MESSAGE = struct.Struct("=4x2s2s32s4x8s5I")  # inet_diag_msg, the fields used
_ATTRIBUTE = struct.Struct("=HH")


def sock_diag_request(family: int, sequence: int = 1) -> bytes:
    """Ask for every UDP socket of an address family, with its memory (inet_diag_req_v2)."""
    body = struct.pack(
        "=BBBxI",
        family,
        socket.IPPROTO_UDP,
        1 << (_INET_DIAG_SKMEMINFO - 1),
        0xFFFFFFFF,
    ) + bytes(48)
    return (
        _HEADER.pack(
            _HEADER.size + len(body),
            _SOCK_DIAG_BY_FAMILY,
            _NLM_F_REQUEST | _NLM_F_DUMP,
            sequence,
            0,
        )
        + body
    )


def parse_sock_diag(data: bytes) -> tuple[list[Socket], bool]:
    """The sockets in one netlink datagram, and whether it ends the dump."""
    found = []
    at = 0
    while at + _HEADER.size <= len(data):
        length, kind, _, _, _ = _HEADER.unpack_from(data, at)
        if length < _HEADER.size:
            break
        if kind == _NLMSG_DONE:
            return found, True
        if kind == _NLMSG_ERROR:
            (code,) = struct.unpack_from("=i", data, at + _HEADER.size)
            raise OSError(-code, f"sock_diag: {os.strerror(-code)}")
        body = at + _HEADER.size
        if kind == _SOCK_DIAG_BY_FAMILY and length >= _HEADER.size + _MESSAGE.size:
            sport, _, _, _, _, _, _, _, inode = _MESSAGE.unpack_from(data, body)
            fields = {"inode": inode, "port": int.from_bytes(sport, "big")}
            attribute = body + _MESSAGE.size
            while attribute + _ATTRIBUTE.size <= at + length:
                size, name = _ATTRIBUTE.unpack_from(data, attribute)
                if size < _ATTRIBUTE.size:
                    break
                value = data[attribute + _ATTRIBUTE.size : attribute + size]
                if name == _INET_DIAG_SKMEMINFO and len(value) >= 8:
                    memory = struct.unpack_from(f"={len(value) // 4}I", value)
                    fields["queued"], fields["rcvbuf"] = memory[0], memory[1]
                    if len(memory) >= 9:
                        fields["drops"] = memory[8]
                elif name == _INET_DIAG_CGROUP_ID and len(value) >= 8:
                    (fields["cgroup"],) = struct.unpack_from("=Q", value)
                attribute += (size + 3) & ~3
            found.append(Socket(**fields))
        at += (length + 3) & ~3
    return found, False


def read_udp_table(proc: Path = PROC) -> list[Socket]:
    """Every UDP socket, from /proc/net/udp and udp6: what a kernel built without UDP sock_diag
    (the Jetson's) still says. Its port, what is queued and its drops; not its buffer's size,
    nor its cgroup."""
    found = []
    for name in ("udp", "udp6"):
        try:
            lines = (proc / "net" / name).read_text().splitlines()
        except OSError:
            continue
        for line in lines[1:]:
            columns = line.split()
            # sl, local address:port, remote, st, tx_queue:rx_queue, tr:when, retrnsmt, uid,
            # timeout, inode, ref, pointer, drops
            if len(columns) < 13:
                continue
            try:
                found.append(
                    Socket(
                        inode=int(columns[9]),
                        port=int(columns[1].rsplit(":", 1)[1], 16),
                        queued=int(columns[4].split(":")[1], 16),
                        drops=int(columns[-1]),
                    )
                )
            except (ValueError, IndexError):
                continue
    return found


def udp_sockets(proc: Path = PROC) -> list[Socket]:
    """Every UDP socket in this network namespace: two read-only netlink dumps, or where the
    kernel answers them with nothing, /proc/net/udp."""
    try:
        return _sock_diag_sockets() or read_udp_table(proc)
    except OSError:
        return read_udp_table(proc)


_CONTAINER_ID = re.compile(r"docker[-/]([0-9a-f]{64})")


def socket_container(inode: int, proc: Path = PROC) -> str | None:
    """The id of the container whose process holds the socket with this inode, found by its
    open files; None when no process seen here holds it (this needs the host's processes:
    pid: host, and leave to read their files), "" when one outside any container does."""
    target = f"socket:[{inode}]"
    for fds in proc.glob("[0-9]*/fd"):
        try:
            if not any(os.readlink(fd) == target for fd in fds.iterdir()):
                continue
            match = _CONTAINER_ID.search((fds.parent / "cgroup").read_text())
        except OSError:
            continue
        return match.group(1) if match else ""
    return None


def _sock_diag_sockets() -> list[Socket]:
    found = []
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, _NETLINK_SOCK_DIAG) as s:
        s.settimeout(2.0)
        for sequence, family in enumerate((socket.AF_INET, socket.AF_INET6), 1):
            s.send(sock_diag_request(family, sequence))
            done = False
            while not done:
                sockets, done = parse_sock_diag(s.recv(1 << 18))
                found += sockets
    return found


def cgroup_names(root: Path, containers: dict[str, str]) -> dict[int, str]:
    """cgroup id -> container name, for `containers` (id -> name). A cgroup's id is its
    folder's inode number."""
    found = {}
    for container_id, name in containers.items():
        path = engine_load.cgroup_dir(root, container_id)
        if path is not None:
            try:
                found[path.stat().st_ino] = name
            except OSError:
                pass
    return found


# --- the load ---------------------------------------------------------------------------------


def _delta(now: dict[str, int], before: dict[str, int], name: str) -> int:
    """A counter's rise; 0 when it is new or went back (a counter reset)."""
    return max(0, now.get(name, 0) - before.get(name, now.get(name, 0)))


class NetworkLoad:
    """Counters and sockets in; rows and now.txt's line out. No ROS, no clock of its own."""

    def __init__(self):
        self._counters: dict[str, int] | None = None
        self._interfaces: dict[str, dict[str, int]] = {}
        self._drops: dict[
            tuple[int, int], int
        ] = {}  # (inode, port) -> its drops so far
        self._at: float | None = None
        self.last: dict | None = None  # the last interval's network.csv row
        self.last_interfaces: list[dict] = []
        self.dropped = 0  # receive-buffer drops since this object was made
        self.datagrams = 0  # datagrams in since then

    def sample(
        self,
        counters: dict[str, int],
        interfaces: dict[str, dict[str, int]],
        sockets: list[Socket] | None,
        names: dict[int, str],
        now: float,
        wall: datetime,
        graph: tuple[int, int] | None = None,
        holder=None,
    ) -> tuple[dict | None, list[dict], list[dict]]:
        """One interval: its network.csv row (None the first time: nothing yet to compare
        with), its interface rows and its drop rows.

        `counters`: read_snmp() and read_softnet() together. `sockets`: udp_sockets(), None
        when the kernel would not say. `names`: cgroup_names(). `graph`: (nodes, topics).
        `holder`: a socket's inode -> its container's name ("host" for none, None when it
        cannot be told), asked only of a socket that dropped and whose cgroup is not known.
        """
        stamp = wall.isoformat(timespec="seconds")
        drops = []
        seen = {}
        for s in sockets or []:
            key = (s.inode, s.port)
            seen[key] = s.drops
            before = self._drops.get(key)
            # A socket first seen with drops already: they are from before this watch began.
            if before is not None and s.drops > before:
                drops.append(
                    {
                        "time": stamp,
                        "container": names.get(s.cgroup, "host")
                        if s.cgroup
                        else (holder and holder(s.inode)) or "unknown",
                        "port": s.port,
                        "rcvbuf_kb": f"{s.rcvbuf / 1024:.0f}" if s.rcvbuf else "",
                        "queued_kb": f"{s.queued / 1024:.0f}",
                        "drops": s.drops - before,
                    }
                )
        if sockets is not None:
            self._drops = seen
        row = None
        rows = []
        if self._counters is not None and now > self._at:
            seconds = now - self._at
            before = self._counters

            def rise(name: str) -> int:
                return _delta(counters, before, name)

            row = {
                "time": stamp,
                "udp_in_s": f"{rise('Udp.InDatagrams') / seconds:.0f}",
                "udp_out_s": f"{rise('Udp.OutDatagrams') / seconds:.0f}",
                "rcvbuf_drops": rise("Udp.RcvbufErrors"),
                "sndbuf_errors": rise("Udp.SndbufErrors"),
                "udp_in_errors": rise("Udp.InErrors"),
                "no_port": rise("Udp.NoPorts"),
                "frags_in_s": f"{rise('Ip.ReasmReqds') / seconds:.0f}",
                "frags_out_s": f"{rise('Ip.FragCreates') / seconds:.0f}",
                "reasm_fails": rise("Ip.ReasmFails"),
                "softnet_drops": rise("softnet.dropped"),
                "softnet_squeezed": rise("softnet.squeezed"),
                "udp_sockets": "" if sockets is None else len(sockets),
                "nodes": "" if graph is None else graph[0],
                "topics": "" if graph is None else graph[1],
            }
            self.dropped += row["rcvbuf_drops"]
            self.datagrams += rise("Udp.InDatagrams")
            for name, values in sorted(interfaces.items()):
                was = self._interfaces.get(name)
                if was is None:
                    continue
                d = {k: max(0, v - was.get(k, v)) for k, v in values.items()}
                if not d["rx_packets"] and not d["tx_packets"]:
                    continue
                rows.append(
                    {
                        "time": stamp,
                        "interface": name,
                        "rx_mbit": f"{d['rx_bytes'] * 8 / seconds / 1e6:.2f}",
                        "tx_mbit": f"{d['tx_bytes'] * 8 / seconds / 1e6:.2f}",
                        "rx_pkt_s": f"{d['rx_packets'] / seconds:.0f}",
                        "tx_pkt_s": f"{d['tx_packets'] / seconds:.0f}",
                        "rx_multicast_s": f"{d['rx_multicast'] / seconds:.0f}",
                        "rx_drops": d["rx_drop"],
                        "tx_drops": d["tx_drop"],
                        "rx_errors": d["rx_errs"],
                        "tx_errors": d["tx_errs"],
                    }
                )
            self.last, self.last_interfaces = row, rows
        self._counters, self._interfaces, self._at = counters, interfaces, now
        return row, rows, drops

    def now_line(self) -> str:
        """The last interval, for now.txt."""
        row = self.last
        if row is None:
            return "network: (first interval)"
        busiest = sorted(
            self.last_interfaces,
            key=lambda r: -(float(r["rx_mbit"]) + float(r["tx_mbit"])),
        )[:3]
        traffic = ", ".join(
            f"{r['interface']} {float(r['rx_mbit']) + float(r['tx_mbit']):.1f} Mbit/s"
            for r in busiest
        )
        share = f" ({100 * self.dropped / self.datagrams:.2f}%)" if self.dropped else ""
        return (
            f"network: {row['udp_in_s']} datagrams/s in, {row['udp_out_s']} out;"
            f" {self.dropped} dropped at a full receive buffer since the node started{share}"
            + (f"; {traffic}" if traffic else "")
        )


# --- the settings in force ---------------------------------------------------------------------


def _text(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def settings(
    proc: Path = PROC, sys_net: Path = SYS_NET, environ: dict | None = None
) -> dict:
    """What bounds DDS here: the sysctls, the interfaces, and Cyclone's configuration as this
    process has it (the monitor node's container mounts the robot's, as every node does)."""
    environ = os.environ if environ is None else environ
    interfaces = {}
    if sys_net.is_dir():
        for path in sorted(sys_net.iterdir()):
            found = {
                name: _text(path / name)
                for name in ("mtu", "operstate", "speed", "tx_queue_len")
            }
            interfaces[path.name] = {k: v for k, v in found.items() if v is not None}
    files = {}
    for uri in (environ.get("CYCLONEDDS_URI") or "").split(","):
        if uri.startswith("file://"):
            files[uri] = _text(Path(uri.removeprefix("file://")))
    return {
        "sysctls": {
            name.replace("/", "."): _text(proc / "sys" / name) for name in SYSCTLS
        },
        "interfaces": interfaces,
        "environment": {name: environ.get(name) for name in ENVIRONMENT},
        "cyclonedds": files,
    }


# --- files ------------------------------------------------------------------------------------


def append_rows(path: Path, rows: list[dict], fields: tuple[str, ...]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if new:
            writer.writeheader()
        writer.writerows(rows)


def write_settings(folder: Path, found: dict) -> bool:
    """The session's network.json, once: True when this call wrote it."""
    path = folder / SETTINGS_NAME
    if path.exists():
        return False
    folder.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(found, indent=2) + "\n")
    return True


def _read(files: list[Path]) -> list[dict]:
    rows = []
    for found in files:
        with found.open(newline="") as f:
            rows += list(csv.DictReader(f))
    return rows


def _number(row: dict, name: str) -> float:
    try:
        return float(row.get(name) or 0)
    except ValueError:
        return 0.0


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]


def stats(top: Path) -> dict | None:
    """The numbers `summary` prints, of every network file in `top` and under it; None when
    there is no network.csv row."""
    rows = _read(sorted(top.rglob(CSV_NAME)))
    if not rows:
        return None
    seconds = len(rows) * INTERVAL_S
    udp_in = [_number(r, "udp_in_s") for r in rows]
    udp_out = [_number(r, "udp_out_s") for r in rows]
    datagrams = sum(udp_in) * INTERVAL_S

    def total(name: str) -> int:
        return round(sum(_number(r, name) for r in rows))

    dropped = total("rcvbuf_drops")
    frags_in = [_number(r, "frags_in_s") for r in rows]
    by_interface: dict[str, list[dict]] = {}
    for r in _read(sorted(top.rglob(INTERFACES_NAME))):
        by_interface.setdefault(r["interface"], []).append(r)
    interfaces = []
    for name, found in sorted(by_interface.items()):
        rx = [_number(r, "rx_mbit") for r in found]
        tx = [_number(r, "tx_mbit") for r in found]
        interfaces.append(
            {
                "interface": name,
                # Over the whole time, the intervals with no traffic (no row) counted as 0.
                "rx_mbit": sum(rx) / len(rows),
                "tx_mbit": sum(tx) / len(rows),
                "rx_peak": max(rx),
                "tx_peak": max(tx),
                "multicast_s": sum(_number(r, "rx_multicast_s") for r in found)
                / len(rows),
                "drops": round(
                    sum(_number(r, "rx_drops") + _number(r, "tx_drops") for r in found)
                ),
                "errors": round(
                    sum(
                        _number(r, "rx_errors") + _number(r, "tx_errors") for r in found
                    )
                ),
            }
        )
    by_container: dict[str, dict] = {}
    for r in _read(sorted(top.rglob(DROPS_NAME))):
        entry = by_container.setdefault(
            r["container"],
            {
                "container": r["container"],
                "drops": 0,
                "intervals": set(),
                "rcvbuf_kb": 0,
            },
        )
        entry["drops"] += round(_number(r, "drops"))
        entry["intervals"].add(r["time"])
        entry["rcvbuf_kb"] = max(entry["rcvbuf_kb"], round(_number(r, "rcvbuf_kb")))
    dropping = sorted(by_container.values(), key=lambda e: -e["drops"])
    for entry in dropping:
        entry["intervals"] = len(entry["intervals"])
    sockets = [_number(r, "udp_sockets") for r in rows if r.get("udp_sockets")]
    nodes = [_number(r, "nodes") for r in rows if r.get("nodes")]
    topics = [_number(r, "topics") for r in rows if r.get("topics")]
    return {
        "minutes": seconds / 60,
        "udp_in_s": statistics.mean(udp_in),
        "udp_in_p95": _p95(udp_in),
        "udp_in_peak": max(udp_in),
        "udp_out_s": statistics.mean(udp_out),
        "udp_out_peak": max(udp_out),
        "rcvbuf_drops": dropped,
        "rcvbuf_drop_pct": 100 * dropped / datagrams if datagrams else 0.0,
        "drop_intervals": sum(1 for r in rows if _number(r, "rcvbuf_drops")),
        "intervals": len(rows),
        "sndbuf_errors": total("sndbuf_errors"),
        "udp_in_errors": total("udp_in_errors"),
        "no_port": total("no_port"),
        "frags_in_s": statistics.mean(frags_in),
        "frags_in_peak": max(frags_in),
        "frags_out_s": statistics.mean(_number(r, "frags_out_s") for r in rows),
        "reasm_fails": total("reasm_fails"),
        "softnet_drops": total("softnet_drops"),
        "softnet_squeezed": total("softnet_squeezed"),
        "udp_sockets": max(sockets) if sockets else None,
        "nodes": max(nodes) if nodes else None,
        "topics": max(topics) if topics else None,
        "interfaces": interfaces,
        "dropping": dropping,
    }


def read_settings(top: Path) -> dict | None:
    """The latest network.json in `top` and under it."""
    found = sorted(top.rglob(SETTINGS_NAME))
    if not found:
        return None
    try:
        return json.loads(found[-1].read_text())
    except (OSError, ValueError):
        return None


def summary(path: Path) -> str:
    """The network over the folder: every network.csv in it and under it (a session's folder,
    a day's, or the folder of days)."""
    if not path.exists():
        raise SystemExit(f"{path}: no such folder")
    top = path if path.is_dir() else path.parent
    s = stats(top)
    if s is None:
        raise SystemExit(f"{top}: no {CSV_NAME} rows in it or in a folder under it")
    lines = [
        f"{s['minutes']:.0f} min sampled, every {INTERVAL_S:g} s.",
        "",
        (
            f"UDP datagrams in    {s['udp_in_s']:>9,.0f} /s mean  {s['udp_in_p95']:>9,.0f} p95"
            f"  {s['udp_in_peak']:>9,.0f} peak"
        ),
        (
            f"UDP datagrams out   {s['udp_out_s']:>9,.0f} /s mean  {'':>9}    "
            f"  {s['udp_out_peak']:>9,.0f} peak"
        ),
        (
            f"IP fragments in     {s['frags_in_s']:>9,.0f} /s mean  {'':>9}    "
            f"  {s['frags_in_peak']:>9,.0f} peak   out {s['frags_out_s']:,.0f} /s mean"
        ),
        "",
        (
            f"Dropped at a full receive buffer   {s['rcvbuf_drops']:>10,}"
            f"   {s['rcvbuf_drop_pct']:.3f}% of datagrams in,"
            f" in {s['drop_intervals']} of {s['intervals']} intervals"
        ),
        f"Datagrams lost to a lost fragment  {s['reasm_fails']:>10,}",
        f"Send-buffer errors                 {s['sndbuf_errors']:>10,}",
        (
            f"Other receive errors               "
            f"{max(0, s['udp_in_errors'] - s['rcvbuf_drops']):>10,}"
        ),
        f"To a port nobody listens on        {s['no_port']:>10,}",
        (
            f"Dropped before any socket          {s['softnet_drops']:>10,}"
            f"   (receive budget ran out {s['softnet_squeezed']:,} times)"
        ),
    ]
    graph = [
        f"{s[name]:.0f} {what}"
        for name, what in (
            ("nodes", "nodes"),
            ("topics", "topics"),
            ("udp_sockets", "UDP sockets"),
        )
        if s[name] is not None
    ]
    if graph:
        lines += ["", "At most: " + ", ".join(graph) + "."]
    if s["interfaces"]:
        lines += [
            "",
            (
                f"{'interface':<18} {'rx Mbit/s':>10} {'peak':>8} {'tx Mbit/s':>10} {'peak':>8}"
                f" {'multicast/s':>12} {'drops':>8} {'errors':>8}"
            ),
        ]
        lines += [
            f"{i['interface']:<18} {i['rx_mbit']:>10.2f} {i['rx_peak']:>8.1f}"
            f" {i['tx_mbit']:>10.2f} {i['tx_peak']:>8.1f} {i['multicast_s']:>12.0f}"
            f" {i['drops']:>8,} {i['errors']:>8,}"
            for i in s["interfaces"]
        ]
    if s["dropping"]:
        lines += [
            "",
            "Whose sockets dropped:",
            f"{'container':<34} {'drops':>10} {'intervals':>10} {'receive buffer':>15}",
        ]
        lines += [
            f"{d['container']:<34} {d['drops']:>10,} {d['intervals']:>10}"
            + (
                f" {d['rcvbuf_kb']:>12,} KB"
                if d["rcvbuf_kb"]
                else f" {'not known':>15}"
            )
            for d in s["dropping"]
        ]
    found = read_settings(top)
    if found:
        sysctls = found.get("sysctls") or {}
        lines += ["", "Settings (the latest network.json):"]
        lines += [f"  {k:<32} {v}" for k, v in sysctls.items() if v is not None]
        for name, i in (found.get("interfaces") or {}).items():
            if i.get("operstate") in ("up", "unknown"):
                speed = i.get("speed")
                lines.append(
                    f"  {name:<32} mtu {i.get('mtu', '?')}"
                    + (
                        f", {speed} Mbit/s"
                        if speed and not speed.startswith("-")
                        else ""
                    )
                )
        uri = (found.get("environment") or {}).get("CYCLONEDDS_URI")
        if uri:
            lines.append(f"  {'CYCLONEDDS_URI':<32} {uri}")
    return "\n".join(lines)


def now(seconds: float = INTERVAL_S) -> str:
    """One interval of this host, read here and now."""
    load = NetworkLoad()
    for _ in range(2):
        try:
            sockets = udp_sockets()
        except OSError:
            sockets = None
        load.sample(
            {**read_snmp(), **read_softnet()},
            read_interfaces(),
            sockets,
            {},
            time.monotonic(),
            datetime.now().astimezone(),
        )
        if load.last is None:
            time.sleep(seconds)
    lines = [f"{k:<18} {v}" for k, v in load.last.items()]
    lines += [
        f"{r['interface']:<18} rx {r['rx_mbit']} tx {r['tx_mbit']} Mbit/s,"
        f" multicast in {r['rx_multicast_s']}/s"
        for r in load.last_interfaces
    ]
    dropped = sorted((s for s in sockets or [] if s.drops), key=lambda s: -s.drops)
    lines += [
        f"port {s.port:<13} {s.drops:,} dropped since it opened,"
        f" receive buffer {s.rcvbuf / 1024:.0f} KB"
        for s in dropped[:10]
    ]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="network_load.py")
    sub = parser.add_subparsers(dest="command", required=True)
    summarise = sub.add_parser(
        "summary", help="the network over a session, a day or all"
    )
    summarise.add_argument(
        "path", type=Path, help="a session's folder, a day's, or the folder of days"
    )
    one = sub.add_parser("now", help="one interval of this host, printed")
    one.add_argument("--seconds", type=float, default=INTERVAL_S)
    args = parser.parse_args(argv)
    print(summary(args.path) if args.command == "summary" else now(args.seconds))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
