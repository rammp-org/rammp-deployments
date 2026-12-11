"""The network load (the monitor's network part): reading the kernel's counters, the UDP
socket dump, an interval's rows, the settings and the summary.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_network_load.py -q

No ROS in network_load.py. The node's wiring: tests/test_monitor.py.
"""

from __future__ import annotations

import csv
import json
import socket
import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import load_script

WALL = datetime(2026, 12, 10, 14, 0, 0, tzinfo=timezone(timedelta(hours=-5)))

net = load_script("network_load")

SNMP = """\
Ip: Forwarding DefaultTTL InReceives ReasmReqds ReasmOKs ReasmFails FragOKs FragFails FragCreates
Ip: 1 64 9000 {reqds} 10 {fails} 5 0 {creates}
Icmp: InMsgs InErrors
Icmp: 3 0
Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors InCsumErrors
Udp: {udp_in} {no_port} {in_errors} {udp_out} {rcvbuf} {sndbuf} 0
UdpLite: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors InCsumErrors
UdpLite: 0 0 0 0 0 0 0
"""
DEV = """\
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: {lo} 100 0 0 0 0 0 0 {lo} 100 0 0 0 0 0 0
  eno1: {rx} {rx_packets} 0 {rx_drop} 0 0 0 {multicast} {tx} 50 0 0 0 0 0 0
enp3s0: 700 7 0 0 0 0 0 0 700 7 0 0 0 0 0 0
"""


def proc(
    tmp_path: Path, softnet: str = "00000064 00000000 00000000\n", **values
) -> Path:
    counters = {
        "reqds": 0, "fails": 0, "creates": 0, "udp_in": 0, "no_port": 0, "in_errors": 0, "udp_out": 0,
        "rcvbuf": 0, "sndbuf": 0, "lo": 0, "rx": 0, "rx_packets": 0, "rx_drop": 0, "multicast": 0, "tx": 0,
    }  # fmt: skip
    counters.update(values)
    (tmp_path / "net").mkdir(parents=True, exist_ok=True)
    (tmp_path / "net" / "snmp").write_text(SNMP.format(**counters))
    (tmp_path / "net" / "dev").write_text(DEV.format(**counters))
    (tmp_path / "net" / "softnet_stat").write_text(softnet)
    return tmp_path


def counters(path: Path) -> dict:
    return {**net.read_snmp(path), **net.read_softnet(path)}


def test_the_counters_are_read_by_name_and_only_ip_and_udp(tmp_path):
    found = net.read_snmp(proc(tmp_path, udp_in=1200, rcvbuf=7, reqds=40, fails=2))
    assert found["Udp.InDatagrams"] == 1200 and found["Udp.RcvbufErrors"] == 7
    assert found["Ip.ReasmReqds"] == 40 and found["Ip.ReasmFails"] == 2
    assert not any(name.startswith(("Icmp", "UdpLite")) for name in found)


def test_softnet_adds_every_cpu_in_hex(tmp_path):
    path = proc(
        tmp_path, softnet="000000ff 0000000a 00000001\n00000010 00000001 00000002\n"
    )
    assert net.read_softnet(path) == {"softnet.dropped": 11, "softnet.squeezed": 3}


def test_interfaces_are_read_with_each_direction(tmp_path):
    found = net.read_interfaces(proc(tmp_path, rx=5000, tx=900, multicast=12))
    assert set(found) == {"lo", "eno1", "enp3s0"}
    assert found["eno1"]["rx_bytes"] == 5000 and found["eno1"]["tx_bytes"] == 900
    assert found["eno1"]["rx_multicast"] == 12 and found["eno1"]["tx_packets"] == 50


def diag_message(
    port: int, inode: int, memory: tuple | None, cgroup: int | None
) -> bytes:
    body = struct.pack("=BBBB", socket.AF_INET, 7, 0, 0)
    body += struct.pack(">HH", port, 0) + bytes(32) + bytes(4) + bytes(8)
    body += struct.pack("=5I", 0, 0, 0, 0, inode)
    if memory is not None:
        value = struct.pack(f"={len(memory)}I", *memory)
        body += struct.pack("=HH", 4 + len(value), 7) + value
    # An attribute this reader does not know, of a length that needs padding.
    body += struct.pack("=HH", 5, 8) + b"\x00" + bytes(3)
    if cgroup is not None:
        body += struct.pack("=HH", 12, 21) + struct.pack("=Q", cgroup)
    return struct.pack("=IHHII", 16 + len(body), 20, 2, 1, 0) + body


DONE = struct.pack("=IHHIIi", 20, 3, 2, 1, 0, 0)


def test_a_socket_dump_gives_each_sockets_port_buffer_drops_and_cgroup():
    data = diag_message(
        7412, 501, (4096, 33554432, 0, 212992, 0, 0, 0, 0, 9), 8842
    ) + diag_message(40001, 502, (0, 425984, 0, 212992, 0, 0, 0, 0), None)
    found, done = net.parse_sock_diag(data)
    assert not done
    assert found == [
        net.Socket(
            inode=501, port=7412, cgroup=8842, rcvbuf=33554432, queued=4096, drops=9
        ),
        # An older kernel's eight memory values: no drop count, and no cgroup said.
        net.Socket(inode=502, port=40001, rcvbuf=425984),
    ]
    assert net.parse_sock_diag(data + DONE) == (found, True)


def test_a_refused_socket_dump_raises():
    refused = struct.pack("=IHHIIi", 20, 2, 0, 1, 0, -13) + bytes(16)
    with pytest.raises(OSError) as e:
        net.parse_sock_diag(refused)
    assert e.value.errno == 13


def test_the_request_asks_for_udp_sockets_with_their_memory():
    request = net.sock_diag_request(socket.AF_INET, 3)
    length, kind, flags, sequence, _ = struct.unpack_from("=IHHII", request)
    assert length == len(request) == 16 + 56 and kind == 20 and sequence == 3
    assert flags == 0x301
    family, protocol, extensions, states = struct.unpack_from("=BBBxI", request, 16)
    assert (family, protocol) == (socket.AF_INET, socket.IPPROTO_UDP)
    assert extensions == 1 << 6 and states == 0xFFFFFFFF


def test_this_hosts_sockets_can_be_listed():
    try:
        found = net.udp_sockets()
    except OSError:
        pytest.skip("no sock_diag here")
    assert all(isinstance(s, net.Socket) for s in found)


def test_a_cgroups_id_is_its_folders_inode(tmp_path):
    scope = tmp_path / "system.slice" / "docker-abc.scope"
    scope.mkdir(parents=True)
    found = net.cgroup_names(tmp_path, {"abc": "sheppy-fridge", "gone": "sheppy-arm"})
    assert found == {scope.stat().st_ino: "sheppy-fridge"}


def test_an_interval_gives_rates_drops_and_the_socket_that_dropped(tmp_path):
    load = net.NetworkLoad()
    quiet = net.Socket(inode=1, port=7400, cgroup=11, rcvbuf=212992)
    before = proc(tmp_path / "a", udp_in=1000, udp_out=500, rcvbuf=3, lo=1000, rx=0)
    first = load.sample(
        counters(before),
        net.read_interfaces(before),
        [quiet, net.Socket(inode=2, port=7412, cgroup=22, rcvbuf=425984, drops=3)],
        {22: "sheppy-fridge"},
        100.0,
        WALL,
    )
    # Nothing to compare with yet; drops a socket already had are from before the watch.
    assert first == (None, [], [])
    assert load.now_line() == "network: (first interval)"
    after = proc(
        tmp_path / "b",
        udp_in=6000, udp_out=1500, rcvbuf=28, in_errors=25, sndbuf=1, no_port=4,
        reqds=250, creates=100, fails=2, lo=1000, rx=6_250_000, rx_packets=5000,
        multicast=50, tx=625_000, softnet="00000064 00000002 00000005\n",
    )  # fmt: skip
    row, interfaces, drops = load.sample(
        counters(after),
        net.read_interfaces(after),
        [
            quiet,
            net.Socket(
                inode=2, port=7412, cgroup=22, rcvbuf=425984, queued=409600, drops=23
            ),
            net.Socket(inode=3, port=7413, cgroup=0, rcvbuf=212992, drops=5),
        ],
        {22: "sheppy-fridge"},
        105.0,
        WALL + timedelta(seconds=5),
        graph=(41, 230),
    )
    assert row == {
        "time": "2026-12-10T14:00:05-05:00",
        "udp_in_s": "1000",
        "udp_out_s": "200",
        "rcvbuf_drops": 25,
        "sndbuf_errors": 1,
        "udp_in_errors": 25,
        "no_port": 4,
        "frags_in_s": "50",
        "frags_out_s": "20",
        "reasm_fails": 2,
        "softnet_drops": 2,
        "softnet_squeezed": 5,
        "udp_sockets": 3,
        "nodes": 41,
        "topics": 230,
    }
    assert set(row) == set(net.FIELDS)
    # lo's packet counters did not move: no row. eno1: 6.25 MB in 5 s is 10 Mbit/s.
    assert [i["interface"] for i in interfaces] == ["eno1"]
    assert interfaces[0]["rx_mbit"] == "10.00" and interfaces[0]["tx_mbit"] == "1.00"
    assert (
        interfaces[0]["rx_pkt_s"] == "1000" and interfaces[0]["rx_multicast_s"] == "10"
    )
    assert set(interfaces[0]) == set(net.INTERFACE_FIELDS)
    # The socket that was already there and dropped 20 more; a new one's 5 are not counted.
    assert drops == [
        {
            "time": "2026-12-10T14:00:05-05:00",
            "container": "sheppy-fridge",
            "port": 7412,
            "rcvbuf_kb": "416",
            "queued_kb": "400",
            "drops": 20,
        }
    ]
    line = load.now_line()
    assert "1000 datagrams/s in, 200 out" in line
    assert "25 dropped at a full receive buffer" in line and "(0.50%)" in line
    assert "eno1 11.0 Mbit/s" in line


def test_a_counter_that_went_back_counts_as_nothing(tmp_path):
    load = net.NetworkLoad()
    before = proc(tmp_path / "a", udp_in=9000, rcvbuf=50)
    after = proc(tmp_path / "b", udp_in=100, rcvbuf=0)
    load.sample(counters(before), net.read_interfaces(before), None, {}, 0.0, WALL)
    row, _, drops = load.sample(
        counters(after), net.read_interfaces(after), None, {}, 5.0, WALL
    )
    assert row["udp_in_s"] == "0" and row["rcvbuf_drops"] == 0
    # No socket list: the count is blank, not zero.
    assert row["udp_sockets"] == "" and row["nodes"] == "" and drops == []


def test_a_host_socket_that_drops_is_named_host(tmp_path):
    load = net.NetworkLoad()
    path = proc(tmp_path)
    load.sample(
        counters(path), {}, [net.Socket(inode=9, port=5353, cgroup=77)], {}, 0.0, WALL
    )
    _, _, drops = load.sample(
        counters(path),
        {},
        [net.Socket(inode=9, port=5353, cgroup=77, drops=2)],
        {},
        5.0,
        WALL,
    )
    assert [(d["container"], d["drops"]) for d in drops] == [("host", 2)]


def test_the_settings_are_what_bounds_dds_here(tmp_path):
    core = tmp_path / "proc" / "sys" / "net" / "core"
    core.mkdir(parents=True)
    (core / "rmem_max").write_text("33554432\n")
    eno1 = tmp_path / "sys" / "eno1"
    eno1.mkdir(parents=True)
    (eno1 / "mtu").write_text("1500\n")
    (eno1 / "operstate").write_text("up\n")
    robot = tmp_path / "robot.xml"
    robot.write_text('<CycloneDDS><NetworkInterface name="eno1" /></CycloneDDS>\n')
    uri = f"file:///etc/cyclonedds/absent.xml,file://{robot}"
    found = net.settings(
        tmp_path / "proc",
        tmp_path / "sys",
        {"CYCLONEDDS_URI": uri, "ROS_DOMAIN_ID": "0", "HOME": "/root"},
    )
    assert found["sysctls"]["net.core.rmem_max"] == "33554432"
    assert found["sysctls"]["net.core.wmem_max"] is None
    assert found["interfaces"] == {"eno1": {"mtu": "1500", "operstate": "up"}}
    assert found["environment"] == {
        "RMW_IMPLEMENTATION": None,
        "ROS_DOMAIN_ID": "0",
        "CYCLONEDDS_URI": uri,
    }
    assert found["cyclonedds"] == {
        "file:///etc/cyclonedds/absent.xml": None,
        f"file://{robot}": robot.read_text().strip(),
    }
    # Once a session: a second write leaves the first.
    assert net.write_settings(tmp_path / "session", found)
    assert not net.write_settings(tmp_path / "session", {"sysctls": {}})
    assert json.loads((tmp_path / "session" / net.SETTINGS_NAME).read_text()) == found


def session(folder: Path) -> Path:
    rows = [
        {"time": "t1", "udp_in_s": "1000", "udp_out_s": "400", "rcvbuf_drops": 0, "frags_in_s": "10",
             "frags_out_s": "4", "udp_sockets": 60, "nodes": 40, "topics": 200},
        {"time": "t2", "udp_in_s": "3000", "udp_out_s": "600", "rcvbuf_drops": 50, "sndbuf_errors": 1,
             "udp_in_errors": 52, "reasm_fails": 3, "softnet_squeezed": 7, "frags_in_s": "30",
             "frags_out_s": "8", "udp_sockets": 64, "nodes": 41, "topics": 230},
    ]  # fmt: skip
    net.append_rows(folder / net.CSV_NAME, rows, net.FIELDS)
    net.append_rows(
        folder / net.INTERFACES_NAME,
        [
            {"time": "t1", "interface": "lo", "rx_mbit": "80.00", "tx_mbit": "80.00"},
            {"time": "t2", "interface": "lo", "rx_mbit": "120.00", "tx_mbit": "120.00"},
            {
                "time": "t2",
                "interface": "eno1",
                "rx_mbit": "12.00",
                "tx_mbit": "2.00",
                "rx_multicast_s": "40",
                "rx_drops": 6,
            },
        ],
        net.INTERFACE_FIELDS,
    )
    net.append_rows(
        folder / net.DROPS_NAME,
        [
            {
                "time": "t2",
                "container": "sheppy-fridge",
                "port": 7412,
                "rcvbuf_kb": "416",
                "drops": 45,
            },
            {
                "time": "t2",
                "container": "sheppy-fridge",
                "port": 7413,
                "rcvbuf_kb": "416",
                "drops": 3,
            },
            {
                "time": "t2",
                "container": "host",
                "port": 5353,
                "rcvbuf_kb": "208",
                "drops": 2,
            },
        ],
        net.DROP_FIELDS,
    )
    net.write_settings(
        folder,
        {
            "sysctls": {"net.core.rmem_max": "33554432", "net.core.wmem_max": None},
            "interfaces": {
                "eno1": {"mtu": "1500", "operstate": "up", "speed": "1000"},
                "enp9s0": {"mtu": "1500", "operstate": "down", "speed": "-1"},
            },
            "environment": {"CYCLONEDDS_URI": "file:///etc/cyclonedds/config.xml"},
            "cyclonedds": {},
        },
    )
    return folder


def test_the_stats_are_over_every_interval(tmp_path):
    s = net.stats(session(tmp_path / "2026-12-10" / "session_5"))
    assert s["minutes"] == pytest.approx(2 * net.INTERVAL_S / 60)
    assert s["udp_in_s"] == 2000 and s["udp_in_peak"] == 3000 and s["udp_out_s"] == 500
    # 50 of the (1000 + 3000) * 5 datagrams.
    assert s["rcvbuf_drops"] == 50 and s["rcvbuf_drop_pct"] == pytest.approx(0.25)
    assert (s["drop_intervals"], s["intervals"]) == (1, 2)
    assert (
        s["reasm_fails"] == 3 and s["sndbuf_errors"] == 1 and s["softnet_squeezed"] == 7
    )
    assert (s["nodes"], s["topics"], s["udp_sockets"]) == (41, 230, 64)
    by = {i["interface"]: i for i in s["interfaces"]}
    assert by["lo"]["rx_mbit"] == 100 and by["lo"]["rx_peak"] == 120
    # eno1 had traffic in one interval of two: its mean is over both.
    assert by["eno1"]["rx_mbit"] == 6 and by["eno1"]["multicast_s"] == 20
    assert by["eno1"]["drops"] == 6
    assert s["dropping"] == [
        {"container": "sheppy-fridge", "drops": 48, "intervals": 1, "rcvbuf_kb": 416},
        {"container": "host", "drops": 2, "intervals": 1, "rcvbuf_kb": 208},
    ]


def test_the_summary_reads_a_session_a_day_or_all(tmp_path):
    folder = session(tmp_path / "2026-12-10" / "session_5")
    for path in (folder, folder.parent, tmp_path):
        text = net.summary(path)
        assert (
            "Dropped at a full receive buffer           50   0.250% of datagrams in"
            in text
        )
        assert "in 1 of 2 intervals" in text
        assert "Datagrams lost to a lost fragment           3" in text
        # 52 receive errors, 50 of them the full buffer.
        assert "Other receive errors                        2" in text
        assert "At most: 41 nodes, 230 topics, 64 UDP sockets." in text
        assert "sheppy-fridge" in text and "416 KB" in text
        assert "net.core.rmem_max                33554432" in text
        assert "eno1                             mtu 1500, 1000 Mbit/s" in text
        # An interface that is down, and a sysctl this kernel lacks, are left out.
        assert "enp9s0" not in text and "wmem_max" not in text
        assert "CYCLONEDDS_URI" in text


def test_a_summary_of_nothing_says_so(tmp_path):
    with pytest.raises(SystemExit, match="no such folder"):
        net.summary(tmp_path / "absent")
    with pytest.raises(SystemExit, match="no network.csv rows"):
        net.summary(tmp_path)


def test_the_files_have_one_header(tmp_path):
    path = tmp_path / net.CSV_NAME
    net.append_rows(path, [{"time": "t1"}], net.FIELDS)
    net.append_rows(path, [{"time": "t2"}], net.FIELDS)
    net.append_rows(path, [], net.FIELDS)
    with path.open(newline="") as f:
        assert [r["time"] for r in csv.DictReader(f)] == ["t1", "t2"]


UDP_TABLE = """\
   sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode ref pointer drops
  238: 00000000:14E9 00000000:0000 07 00000000:00000000 00:00000000 00000000   123        0 37547 2 0000000000000000 0
 1337: C0A804C8:1CF4 00000000:0000 07 00000000:00019000 00:00000000 00000000     0        0 59920 2 0000000000000000 41
a line that is not a socket
"""


def test_without_sock_diag_the_sockets_come_from_the_udp_table(tmp_path):
    (tmp_path / "net").mkdir()
    (tmp_path / "net" / "udp").write_text(UDP_TABLE)
    assert net.read_udp_table(tmp_path) == [
        net.Socket(inode=37547, port=5353),
        net.Socket(inode=59920, port=7412, queued=0x19000, drops=41),
    ]


def test_a_socket_whose_cgroup_is_not_known_is_matched_by_who_holds_it(tmp_path):
    load = net.NetworkLoad()
    path = proc(tmp_path)
    asked = []

    def holder(inode):
        asked.append(inode)
        return {7: "sheppy-fridge"}.get(inode)

    quiet, held, lost = (net.Socket(inode=i, port=7400 + i) for i in (6, 7, 8))
    load.sample(counters(path), {}, [quiet, held, lost], {}, 0.0, WALL, holder=holder)
    more = [
        quiet,
        net.Socket(inode=7, port=7407, drops=4),
        net.Socket(inode=8, port=7408, drops=1),
    ]
    _, _, drops = load.sample(counters(path), {}, more, {}, 5.0, WALL, holder=holder)
    assert [(d["container"], d["drops"], d["rcvbuf_kb"]) for d in drops] == [
        ("sheppy-fridge", 4, ""),
        ("unknown", 1, ""),
    ]
    # Only the sockets that dropped were looked for.
    assert asked == [7, 8]


def test_a_sockets_container_is_the_one_whose_process_has_it_open(tmp_path):
    container = "ab" * 32
    for pid, inode, cgroup in (
        ("41", 500, f"0::/system.slice/docker-{container}.scope\n"),
        ("42", 501, "0::/system.slice/avahi-daemon.service\n"),
    ):
        fds = tmp_path / pid / "fd"
        fds.mkdir(parents=True)
        (fds / "3").symlink_to(f"socket:[{inode}]")
        (fds / "4").symlink_to("/dev/null")
        (tmp_path / pid / "cgroup").write_text(cgroup)
    assert net.socket_container(500, tmp_path) == container
    assert net.socket_container(501, tmp_path) == ""
    assert net.socket_container(999, tmp_path) is None
