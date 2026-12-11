"""Why a run did not succeed (scripts/task_reasons.py): the errors kept per engine, the rows
written, and what the summary reads back.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_task_reasons.py -q

No ROS in task_reasons.py. The node's wiring: tests/test_monitor.py.
"""

from __future__ import annotations

import pytest

from conftest import load_script

reasons = load_script("task_reasons")

RUN = {
    "start": "2026-12-10T01:22:49-05:00",
    "engine": "fridge",
    "action": "open_door",
    "duration_s": "94.8",
    "paused_s": "0.0",
    "outcome": "aborted",
}


def test_a_logger_belongs_to_the_engine_its_node_is_named_for():
    engines = {"microwave", "microwave_place"}
    assert reasons.node_engine("microwave", engines) == "microwave"
    assert reasons.node_engine("microwave_place.planner", engines) == "microwave_place"
    assert reasons.node_engine("microwave_grab", engines) is None
    assert reasons.node_engine("arm", engines) is None


def test_a_run_gets_the_errors_its_engine_logged_since_it_started():
    errors = reasons.EngineErrors()
    errors.on_log("fridge", 40, "left over from the run before", 5.0)
    errors.on_log("fridge", 20, "info: not kept", 11.0)
    errors.on_log("fridge", 40, "blend:  plan\nrejected", 12.0)
    errors.on_log("fridge", 40, "blend: plan rejected", 12.5)  # said again
    errors.on_log("fridge", 50, "the open stopped short", 20.0)
    errors.on_log("microwave", 40, "another engine's", 13.0)
    assert errors.take("fridge", since=10.0) == [
        (12.0, "blend: plan rejected"),
        (20.0, "the open stopped short"),
    ]
    assert errors.take("fridge", since=0.0) == []  # taken once
    assert (
        errors.take_warnings("fridge", since=0.0) == []
    )  # a warning is level 30 and up
    assert errors.take("microwave", since=0.0) == [(13.0, "another engine's")]


def test_an_engine_that_repeats_itself_keeps_only_its_last_errors():
    errors = reasons.EngineErrors()
    for n in range(reasons.MAX_LINES + 30):
        errors.on_log("fridge", 40, f"error {n} " + "x" * 1000, float(n))
    kept = errors.take("fridge", since=0.0)
    assert len(kept) == reasons.MAX_LINES
    assert kept[-1][1].startswith(f"error {reasons.MAX_LINES + 29} ")
    assert all(len(text) <= reasons.MAX_TEXT for _, text in kept)


def test_the_rows_written_are_read_back_by_run_and_summarised(tmp_path):
    folder = tmp_path / "2026-12-10" / "dry_run_1"
    reasons.append_rows(
        folder, reasons.log_rows(RUN, 100.0, [(171.5, "the open stopped short")])
    )
    reasons.append_rows(
        folder,
        reasons.result_rows(RUN, "OPEN_STOPPED_SHORT", True, ["try again", "  "]),
    )
    reasons.append_rows(folder, reasons.result_rows(RUN, "", False, []))  # no answer
    (rows,) = reasons.read(folder).values()
    assert [(r["source"], r["at_s"], r["text"]) for r in rows] == [
        ("log", "71.5", "the open stopped short"),
        ("result", "", "OPEN_STOPPED_SHORT (recoverable)"),
        ("suggestion", "", "try again"),
    ]
    text = reasons.summary(tmp_path)
    assert "2026-12-10 01:22:49  fridge / open_door" in text
    assert " ".join(text.split()).count("result OPEN_STOPPED_SHORT (recoverable)") == 1
    assert "log 71.5 s the open stopped short" in " ".join(text.split())
    with pytest.raises(SystemExit):
        reasons.summary(tmp_path / "2026-12-10" / "none")


def test_a_runs_last_warnings_are_kept_apart_from_its_errors():
    errors = reasons.EngineErrors()
    errors.on_log("place_mug", 30, "from the run before", 5.0)
    for n in range(reasons.WARN_LINES + 2):
        errors.on_log("place_mug", 30, f"warning {n}", 10.0 + n)
    errors.on_log("place_mug", 30, "UI: Stop pressed; cancelling the action", 20.0)
    errors.on_log("place_mug", 40, "an error", 21.0)
    assert errors.take("place_mug", since=10.0) == [(21.0, "an error")]
    warned = errors.take_warnings("place_mug", since=10.0)
    assert len(warned) == reasons.WARN_LINES
    assert warned[-1] == (20.0, "UI: Stop pressed; cancelling the action")
    assert errors.take_warnings("place_mug", since=0.0) == []  # taken once
    rows = reasons.log_rows(RUN, 10.0, warned[-1:], "warning")
    assert [(r["source"], r["at_s"], r["text"]) for r in rows] == [
        ("warning", "10.0", "UI: Stop pressed; cancelling the action")
    ]


def test_a_run_with_nothing_to_find_says_so():
    (row,) = reasons.silent_row(RUN)
    assert row["source"] == "none" and row["text"] == reasons.SILENT
    assert (row["task_start"], row["engine"]) == (RUN["start"], RUN["engine"])
