"""The monitor's web page (scripts/monitor_page.py): a session's folder to the page's data,
what differs between two sessions' builds, and the site it writes.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_monitor_page.py -q

The records are written here as the monitor writes them (tests/test_monitor.py covers that).
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import load_script

REPO = Path(__file__).resolve().parent.parent
page = load_script("monitor_page")
task_reasons = load_script("task_reasons")
network_load = load_script("network_load")

FRIDGE_A = "ghcr.io/rammp-org/engines/fridge:dev (aaaaaaaaaaaa), built 2026-12-09 18:05"
FRIDGE_B = "ghcr.io/rammp-org/engines/fridge:dev (bbbbbbbbbbbb), built 2026-12-10 09:00"
MIB = "bd7af08 (built Dec  7 2026 17:45:21)"


def write(folder: Path, name: str, text: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)


def record_session(folder: Path, day: str, fridge: str = FRIDGE_A) -> None:
    write(
        folder,
        "task_times.csv",
        "start,engine,action,duration_s,paused_s,outcome\n"
        f"{day}T10:00:00-05:00,fridge,open_door,47.12,0.0,succeeded\n",
    )
    write(
        folder,
        "task_phases.csv",
        "task_start,engine,action,phase,start_s,duration_s,message\n"
        f"{day}T10:00:00-05:00,fridge,open_door,line_up,0.0,10.0,\n"
        f"{day}T10:00:00-05:00,fridge,open_door,pull,10.0,37.1,\n",
    )
    write(
        folder,
        "engine_load.csv",
        "time,container,engine,state,cpu_pct,mem_mb\n"
        f"{day}T09:59:00-05:00,sheppy-fridge,fridge,idle,30.0,100\n"
        f"{day}T09:59:05-05:00,sheppy-fridge,fridge,idle,40.0,120\n"
        f"{day}T10:00:05-05:00,sheppy-fridge,fridge,executing,80.0,150\n",
    )
    write(folder, "idle_alerts.txt", "fridge idle at 35%\n")
    write(
        folder,
        "versions.csv",
        "time,change,kind,name,version\n"
        f'{day}T09:58:00-05:00,start,container,sheppy-fridge,"{fridge}"\n'
        f'{day}T09:58:00-05:00,start,firmware,RAMMP MIB (192.168.4.1),"{MIB}"\n'
        f"{day}T10:01:00-05:00,up,container,quick_test,box:test (cccccccccccc)\n"
        f"{day}T10:02:00-05:00,gone,container,quick_test,box:test (cccccccccccc)\n",
    )


def test_a_session_has_its_runs_with_phases_its_load_and_what_ran(tmp_path):
    folder = tmp_path / "2026-12-09" / "dry_run_1"
    record_session(folder, "2026-12-09")
    found = page.session(folder, "monitor")
    assert found["label"] == "dry_run_1" and found["source"] == "monitor"
    assert found["first"] == "2026-12-09T09:58:00-05:00"
    assert found["last"] == "2026-12-09T10:02:00-05:00"
    (run,) = found["runs"]
    assert run["duration_s"] == 47.1 and run["outcome"] == "succeeded"
    assert run["phases"] == [["line_up", 10.0], ["pull", 37.1]]
    (load,) = found["load"]
    assert load["engine"] == "fridge" and load["container"] == "sheppy-fridge"
    assert load["idle"]["cpu"] == 35.0 and load["idle"]["mem_high"] == 120.0
    assert load["busy"]["cpu"] == 80.0
    assert found["alerts"] == ["fridge idle at 35%"]
    by_name = {v["name"]: v for v in found["versions"]}
    assert by_name["sheppy-fridge"]["version"] == FRIDGE_A
    assert by_name["quick_test"]["gone"] is True
    assert "gone" not in by_name["sheppy-fridge"]
    assert [c["change"] for c in found["changes"]] == ["up", "gone"]


def test_a_run_timed_with_two_copies_up_says_so(tmp_path):
    folder = tmp_path / "2026-12-09" / "session_1"
    write(
        folder,
        "task_times_flagged.csv",
        "start,engine,action,duration_s,paused_s,outcome,copies\n"
        "2026-12-09T23:09:51-05:00,grab_container,grab_from_table,113.3,0.0,succeeded,2\n",
    )
    (run,) = page.session(folder, "monitor")["runs"]
    assert run["copies"] == 2


def test_a_folder_with_no_records_is_no_session(tmp_path):
    folder = tmp_path / "2026-12-09" / "empty"
    write(folder, "notes.txt", "nothing the page shows\n")
    assert page.session(folder, "monitor") is None


def test_firmware_comes_from_its_record_when_versions_has_none(tmp_path):
    folder = tmp_path / "2026-12-09" / "session_1"
    write(
        folder,
        "versions.csv",
        "time,change,kind,name,version\n"
        f'2026-12-09T09:58:00-05:00,start,container,sheppy-fridge,"{FRIDGE_A}"\n',
    )
    board = {"ip": "192.168.4.1", "product": "RAMMP MIB", "version": "bd7af08"}
    write(folder, "firmware.json", json.dumps({"boards": [board]}))
    ran, _ = page.versions(folder)
    assert [v["kind"] for v in ran] == ["container", "firmware"]
    assert "bd7af08" in ran[1]["version"]


def test_differences_are_new_builds_and_what_came_or_went():
    def ran(**versions):
        return [
            {"kind": "container", "name": n, "version": v} for n, v in versions.items()
        ]

    before = ran(fridge=FRIDGE_A, old="box:1 (111111111111)", same="x:1 (222222222222)")
    # The same image id under another tag or build-time text is the same build.
    after = ran(fridge=FRIDGE_B, new="box:2 (333333333333)", same="x:2 (222222222222)")
    assert page.differences(before, after) == [
        {"kind": "container", "name": "fridge", "was": FRIDGE_A, "now": FRIDGE_B},
        {"kind": "container", "name": "new", "now": "box:2 (333333333333)"},
        {"kind": "container", "name": "old", "was": "box:1 (111111111111)"},
    ]
    stopped = [{**after[0], "gone": True}]
    assert page.differences(ran(fridge=FRIDGE_A), stopped) == [
        {"kind": "container", "name": "fridge", "was": FRIDGE_A}
    ]


def test_the_site_is_the_page_and_its_data_the_same_for_the_same_records(tmp_path):
    monitor, older = tmp_path / "monitor", tmp_path / "task_times"
    record_session(monitor / "2026-12-09" / "dry_run_1", "2026-12-09")
    record_session(monitor / "2026-12-10" / "dry_run_1", "2026-12-10", FRIDGE_B)
    write(
        older / "2026-12-08" / "session_1",
        "task_times.csv",
        "start,engine,action,duration_s,paused_s,outcome\n"
        "2026-12-08T14:52:00-05:00,fridge,open_door,67.6,0.0,aborted\n",
    )
    write(monitor, "label", "dry_run_1\n2026-12-10\n")  # not a day: left out
    # The task timer ran that session too: the monitor's, given first, is the one shown.
    record_session(older / "2026-12-10" / "dry_run_1", "2026-12-10")
    site = tmp_path / "site"
    page.build([monitor, older], site)
    assert (site / "index.html").read_text() == page.PAGE.read_text()
    first = (site / "data.json").read_text()
    data = json.loads(first)
    assert data["updated"] == "2026-12-10T10:02:00-05:00"
    assert [d["day"] for d in data["days"]] == [
        "2026-12-08",
        "2026-12-09",
        "2026-12-10",
    ]
    timed, then, now = (d["sessions"][0] for d in data["days"])
    assert timed["source"] == "task_times" and timed["versions"] == []
    assert "differs" not in timed and "differs" not in then
    assert now["differs"]["from"] == "2026-12-09 dry_run_1"
    assert [d["name"] for d in now["differs"]["what"]] == ["sheppy-fridge"]
    page.build([monitor, older], site)
    assert (site / "data.json").read_text() == first


def test_the_page_reads_only_its_data_file_and_its_fonts():
    text = page.PAGE.read_text()
    assert 'fetch("data.json"' in text
    assert "<script src" not in text
    elsewhere = set(re.findall(r"https?://[^\s\"'<>)]+", text))
    assert all(url.startswith("https://fonts.googleapis.com") for url in elsewhere)


FAILED = {
    "start": "2026-12-10T01:22:49-05:00",
    "engine": "fridge",
    "action": "open_door",
    "duration_s": "94.8",
    "paused_s": "0.0",
    "outcome": "aborted",
}


def test_the_page_has_a_failed_runs_reasons_the_engines_answer_first(tmp_path):
    folder = tmp_path / "2026-12-10" / "dry_run_1"
    folder.mkdir(parents=True)
    (folder / "task_times.csv").write_text(
        "start,engine,action,duration_s,paused_s,outcome\n"
        + ",".join(FAILED.values())
        + "\n2026-12-10T02:03:30-05:00,microwave,open_door,78.3,0.0,succeeded\n"
    )
    task_reasons.append_rows(
        folder, task_reasons.log_rows(FAILED, 0.0, [(71.5, "stopped short")])
    )
    task_reasons.append_rows(
        folder, task_reasons.result_rows(FAILED, "SHORT", False, [])
    )
    failed, fine = page.runs(folder)
    assert failed["reasons"] == [
        ["result", "SHORT (not recoverable)"],
        ["log", "stopped short"],
    ]
    assert "reasons" not in fine


needs_openssl = pytest.mark.skipif(
    not shutil.which("openssl"), reason="no openssl here"
)


@needs_openssl
def test_the_encrypted_data_opens_with_the_key_the_way_the_page_opens_it(tmp_path):
    """What monitor_page.html's decrypt does, done here: the check, the keys, AES, gunzip."""
    key_file = tmp_path / "page.key"
    key_file.write_text("a-key-for-the-link\nnot part of the key\n")
    plain = b'{"days":[]}\n' * 50
    sealed = page.encrypt(plain, key_file)
    assert sealed == page.encrypt(plain, key_file)  # the same records: the same file
    assert sealed != page.encrypt(plain + b" ", key_file)
    assert plain not in sealed and sealed[:8] == b"Salted__"

    key = b"a-key-for-the-link"
    body, check = sealed[:-32], sealed[-32:]
    mac_key = hashlib.sha256(page.MAC_LABEL + key).digest()
    assert hmac.compare_digest(check, hmac.new(mac_key, body, hashlib.sha256).digest())
    bits = hashlib.pbkdf2_hmac("sha256", key, body[8:16], page.KEY_ROUNDS, 48)
    packed = subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-K", bits[:32].hex()]
        + ["-iv", bits[32:].hex()],
        input=body[16:],
        capture_output=True,
        check=True,
    ).stdout
    assert gzip.decompress(packed) == plain

    other = tmp_path / "other.key"
    other.write_text("another-key\n")
    assert page.encrypt(plain, other)[-32:] != check
    (tmp_path / "empty.key").write_text("\n")
    with pytest.raises(SystemExit):
        page.encrypt(plain, tmp_path / "empty.key")


@needs_openssl
def test_a_site_has_its_data_plain_or_encrypted_never_both(tmp_path):
    monitor, site = tmp_path / "monitor", tmp_path / "site"
    record_session(monitor / "2026-12-09" / "dry_run_1", "2026-12-09")
    key_file = tmp_path / "page.key"
    key_file.write_text("a-key\n")
    page.build([monitor], site)
    assert (site / "data.json").exists() and not (site / "data.enc").exists()
    page.build([monitor], site, key_file)
    assert (site / "data.enc").exists() and not (site / "data.json").exists()
    assert b"dry_run_1" not in (site / "data.enc").read_bytes()
    page.build([monitor], site)
    assert (site / "data.json").exists() and not (site / "data.enc").exists()


def test_a_session_has_its_network_and_the_settings_it_ran_under(tmp_path):
    folder = tmp_path / "2026-12-10" / "session_5"
    record_session(folder, "2026-12-10")
    assert page.session(folder, "monitor")["network"] is None
    network_load.append_rows(
        folder / network_load.CSV_NAME,
        [
            {
                "time": "2026-12-10T14:00:05-05:00",
                "udp_in_s": "1000",
                "rcvbuf_drops": 0,
            },
            {
                "time": "2026-12-10T14:00:10-05:00",
                "udp_in_s": "3000",
                "rcvbuf_drops": 50,
            },
        ],
        network_load.FIELDS,
    )
    network_load.append_rows(
        folder / network_load.DROPS_NAME,
        [{"time": "t", "container": "sheppy-fridge", "rcvbuf_kb": "416", "drops": 50}],
        network_load.DROP_FIELDS,
    )
    network_load.write_settings(
        folder,
        {
            "sysctls": {"net.core.rmem_max": "33554432", "net.core.wmem_max": None},
            "interfaces": {"eno1": {"mtu": "1500"}, "odd": {}},
            "cyclonedds": {"file:///etc/cyclonedds/robot.xml": "<CycloneDDS/>"},
        },
    )
    found = page.session(folder, "monitor")["network"]
    assert found["udp_in_s"] == 2000 and found["rcvbuf_drops"] == 50
    assert found["rcvbuf_drop_pct"] == 0.25
    assert found["dropping"][0]["container"] == "sheppy-fridge"
    assert found["sysctls"] == {"net.core.rmem_max": "33554432"}
    assert found["mtu"] == {"eno1": "1500"}
    assert found["cyclonedds"] == {"file:///etc/cyclonedds/robot.xml": "<CycloneDDS/>"}
    # It goes in the page's data as it is.
    json.dumps(found)
