"""The boards' firmware (the monitor's firmware part): asking, what a reply keeps, the rounds of
asking, and firmware.json.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_firmware.py -q
"""

from __future__ import annotations

import json
import socket
import threading

import pytest

from conftest import load_script

fw = load_script("firmware")

MIB = {"product": "RAMMP MIB", "version": "bd7af08", "built": "Dec  7 2026 17:45:21"}
LEFT = {
    "product": "PACE RACER",
    "axis_name": "drive_left",
    "version": "v1.0.0-dirty",
    "built": "Dec  8 2026 13:22:43",
}


@pytest.fixture
def fake_boards():
    """Answers the MIB's and the PACE boards' queries on 127.0.0.1, like the real boards."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(0.1)
    answers = {
        b"MIB?": [b'{"product":"RAMMP MIB","version":"bd7af08","health":{"tasks":39}}'],
        b"PACE?": [],
    }
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                data, peer = sock.recvfrom(64)
            except OSError:
                continue
            for reply in answers.get(data, []):
                sock.sendto(reply, peer)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield sock.getsockname()[1], answers
    stop.set()
    thread.join()
    sock.close()


def test_query_keeps_what_is_flashed_and_drops_live_state(fake_boards):
    port, _ = fake_boards
    assert fw.query_boards("127.0.0.1", port, wait_s=0.3) == {
        "127.0.0.1": {"product": "RAMMP MIB", "version": "bd7af08"}
    }


def test_query_keeps_a_reply_that_is_not_json(fake_boards):
    port, answers = fake_boards
    answers[b"MIB?"] = [b"hello"]
    assert fw.query_boards("127.0.0.1", port, wait_s=0.3) == {
        "127.0.0.1": {"raw": "hello"}
    }


def test_firmware_waits_for_a_board_then_settles(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(fw.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(fw.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    answers = iter(
        [
            OSError("Network is unreachable"),  # t=0: eno1 not up yet
            {},  # t=10: chair off
            {"192.168.4.1": {"version": "old"}},  # t=20: the MIB is up
            {"192.168.4.1": {"version": "new"}, "192.168.4.10": {"version": "p"}},
            {},  # t=40: a board missing from one round stays in
            {
                "192.168.4.2": {"version": "h"}
            },  # t=50: 30 s after the first answer, the last
        ]
    )

    def query():
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    messages = []
    firmware = fw.Firmware(query=query, log=messages.append)
    firmware.run()
    assert clock[0] == 50.0
    assert next(answers, None) is None
    assert firmware.boards() == {
        "192.168.4.1": {"version": "new"},
        "192.168.4.10": {"version": "p"},
        "192.168.4.2": {"version": "h"},
    }
    assert (
        messages[0] == "asking the boards their firmware failed: Network is unreachable"
    )
    # Address order, not text order: .4.2 before .4.10.
    assert messages[-1] == "firmware: 192.168.4.1 new, 192.168.4.2 h, 192.168.4.10 p"


def answered(boards):
    firmware = fw.Firmware(query=lambda: boards, settle_s=0, log=lambda _: None)
    firmware.run()
    return firmware


def test_a_board_reads_as_its_name_version_and_build():
    boards = {"192.168.4.3": LEFT, "192.168.4.1": MIB, "192.168.4.9": {"raw": "hello"}}
    assert fw.boards_line(boards) == (
        "RAMMP MIB bd7af08 (built Dec  7 2026 17:45:21),"
        " PACE RACER drive_left v1.0.0-dirty (built Dec  8 2026 13:22:43),"
        " 192.168.4.9 hello"
    )
    assert fw.boards_line({}) == "no board answered"
    assert fw.board_versions(boards) == {
        ("firmware", "RAMMP MIB (192.168.4.1)"): "bd7af08 (built Dec  7 2026 17:45:21)",
        ("firmware", "PACE RACER drive_left (192.168.4.3)"): (
            "v1.0.0-dirty (built Dec  8 2026 13:22:43)"
        ),
        ("firmware", "192.168.4.9 (192.168.4.9)"): "hello",
    }


def test_each_session_folder_gets_the_firmware_once_and_again_when_it_changes(tmp_path):
    boards = {"192.168.4.3": LEFT, "192.168.4.1": MIB}
    firmware = answered(boards)
    for label in ("dry_run_1", "dry_run_2"):
        assert firmware.write(tmp_path / label)
        assert not firmware.write(tmp_path / label)  # the same: not written again
        record = json.loads((tmp_path / label / fw.NAME).read_text())
        assert [b["ip"] for b in record["boards"]] == ["192.168.4.1", "192.168.4.3"]
        assert record["boards"][1]["axis_name"] == "drive_left"
    boards["192.168.4.1"] = {**MIB, "uptime_s": 99}
    firmware.run()  # asked again: only the uptime moved
    assert not firmware.write(tmp_path / "dry_run_2")
    boards["192.168.4.2"] = {"product": "PACE RACER", "axis_name": "drive_right"}
    firmware.run()  # a slower board answered
    assert firmware.write(tmp_path / "dry_run_2")
    assert (
        len(json.loads((tmp_path / "dry_run_2" / fw.NAME).read_text())["boards"]) == 3
    )


def test_no_firmware_is_written_before_a_board_answers(tmp_path):
    firmware = fw.Firmware(
        query=lambda: {}, log=lambda _: None
    )  # never run: nothing yet
    assert firmware.record() is None
    assert not firmware.write(tmp_path / "s")
    assert not (tmp_path / "s").exists()


def test_asking_again_forgets_the_last_round():
    rounds = iter([{"192.168.4.1": MIB, "192.168.4.4": {"product": "RAMMP HMI"}}])
    firmware = fw.Firmware(
        query=lambda: next(rounds, {}), settle_s=0, log=lambda _: None
    )
    firmware.start()
    firmware.thread.join()
    assert set(firmware.boards()) == {"192.168.4.1", "192.168.4.4"}
    rounds = iter([{"192.168.4.1": {**MIB, "version": "c0ffee1"}}])
    firmware.ask_again()
    firmware.thread.join()
    assert firmware.boards() == {
        "192.168.4.1": {**MIB, "version": "c0ffee1"}
    }  # the HMI is gone
