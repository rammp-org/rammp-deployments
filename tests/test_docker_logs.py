from __future__ import annotations

import json

import pytest
from conftest import load_script

dl = load_script("docker_logs")

# what the NVIDIA container toolkit leaves in a Jetson's daemon.json
NVIDIA = {
    "runtimes": {"nvidia": {"args": [], "path": "nvidia-container-runtime"}},
    "default-runtime": "nvidia",
}


@pytest.fixture(autouse=True)
def no_dockerd(monkeypatch):
    """No test asks this machine's dockerd, or its docker, anything."""
    monkeypatch.setattr(dl.shutil, "which", lambda name: None)


def test_install_adds_the_limit_and_keeps_every_other_key(tmp_path):
    path = tmp_path / "daemon.json"
    path.write_text(json.dumps(NVIDIA))
    assert dl.main(["install", "--file", str(path)]) == 0
    new = json.loads(path.read_text())
    assert new == {**NVIDIA, "log-driver": "json-file", "log-opts": dl.LIMITS}
    assert (
        json.loads((tmp_path / "daemon.json.before-log-limits").read_text()) == NVIDIA
    )
    assert dl.main(["check", "--file", str(path)]) == 0
    # again: nothing changes, and the file kept from before is still the first one
    assert dl.main(["install", "--file", str(path)]) == 0
    assert json.loads(path.read_text()) == new
    assert (
        json.loads((tmp_path / "daemon.json.before-log-limits").read_text()) == NVIDIA
    )


def test_install_makes_the_file_where_there_is_none(tmp_path):
    path = tmp_path / "docker" / "daemon.json"
    assert dl.main(["check", "--file", str(path)]) == 1
    assert dl.main(["install", "--file", str(path)]) == 0
    assert json.loads(path.read_text()) == {
        "log-driver": "json-file",
        "log-opts": dl.LIMITS,
    }
    assert not (path.parent / "daemon.json.before-log-limits").exists()


def test_other_log_options_stay_and_undo_takes_out_only_the_limit(tmp_path):
    path = tmp_path / "daemon.json"
    path.write_text(
        json.dumps({**NVIDIA, "log-opts": {"labels": "node", "max-size": "500m"}})
    )
    assert dl.main(["install", "--file", str(path)]) == 0
    assert json.loads(path.read_text())["log-opts"] == {"labels": "node", **dl.LIMITS}
    assert dl.main(["undo", "--file", str(path)]) == 0
    assert json.loads(path.read_text()) == {
        **NVIDIA,
        "log-driver": "json-file",
        "log-opts": {"labels": "node"},
    }
    assert dl.main(["check", "--file", str(path)]) == 1


def test_undo_of_an_install_is_the_file_as_it_was(tmp_path):
    path = tmp_path / "daemon.json"
    path.write_text(json.dumps(NVIDIA))
    dl.main(["install", "--file", str(path)])
    assert dl.main(["undo", "--file", str(path)]) == 0
    assert json.loads(path.read_text()) == NVIDIA


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[]",
        json.dumps({"log-driver": "journald"}),
        json.dumps({"log-opts": "max-size=10m"}),
    ],
)
def test_a_file_it_cannot_use_is_left_alone(tmp_path, text, capsys):
    path = tmp_path / "daemon.json"
    path.write_text(text)
    assert dl.main(["install", "--file", str(path)]) == 2
    assert path.read_text() == text and list(tmp_path.iterdir()) == [path]
    assert "error:" in capsys.readouterr().err


def test_a_file_dockerd_refuses_does_not_replace_the_old_one(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "daemon.json"
    path.write_text(json.dumps(NVIDIA))
    monkeypatch.setattr(
        dl.shutil,
        "which",
        lambda name: "/usr/bin/dockerd" if name == "dockerd" else None,
    )
    asked = []

    def run(argv, **kw):
        asked.append(argv)
        return dl.subprocess.CompletedProcess(
            argv, 1, "", "unable to configure the Docker daemon"
        )

    monkeypatch.setattr(dl.subprocess, "run", run)
    assert dl.main(["install", "--file", str(path)]) == 2
    assert asked[0][:2] == ["/usr/bin/dockerd", "--validate"]
    assert json.loads(path.read_text()) == NVIDIA and list(tmp_path.iterdir()) == [path]
    assert "dockerd refuses" in capsys.readouterr().err
