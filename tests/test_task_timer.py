"""The task timer (the monitor's timing part): how a run is timed, and the files it writes.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_task_timer.py -q

No ROS: task_timer.py imports ROS only in time_bag(). Sessions and the node's wiring:
tests/test_monitor.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path


from conftest import load_script

REPO = Path(__file__).resolve().parent.parent
DECEMBER = REPO / "december_2026"
WALL = datetime(2026, 12, 8, 14, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
GOAL, OTHER_GOAL = b"\x01" * 16, b"\x02" * 16

timer = load_script("task_timer")


def started(action: str = "open", at: float = 10.0):
    """A TaskTimes whose microwave was idle, then began `action` at `at`."""
    times = timer.TaskTimes()
    assert times.on_status("microwave", "idle", "", at - 1.0, WALL) == []
    assert times.on_status("microwave", "executing", action, at, WALL) == []
    return times


def test_a_run_is_timed_from_executing_to_idle_with_its_goals_outcome():
    times = started()
    assert times.on_goal_status("microwave", [(GOAL, timer.EXECUTING)]) == []
    assert times.on_status("microwave", "executing", "open", 11.0, WALL) == []
    assert (
        times.on_goal_status("microwave", [(GOAL, 4)]) == []
    )  # outcome first: still running
    (run,) = times.on_status("microwave", "idle", "", 52.3, WALL)
    assert run.row() == {
        "start": "2026-12-08T14:00:00-05:00",
        "engine": "microwave",
        "action": "open",
        "duration_s": "42.3",
        "paused_s": "0.0",
        "outcome": "succeeded",
    }
    assert times.tick(100.0) == []  # written once


def test_the_outcome_may_come_after_the_idle():
    times = started()
    times.on_goal_status("microwave", [(GOAL, timer.EXECUTING)])
    assert times.on_status("microwave", "idle", "", 30.0, WALL) == []
    assert times.on_status("microwave", "idle", "", 31.0, WALL) == []
    (run,) = times.on_goal_status("microwave", [(OTHER_GOAL, 4), (GOAL, 6)])
    assert run.row()["outcome"] == "aborted"  # its own goal's, not an earlier goal's
    assert run.row()["duration_s"] == "20.0"


def test_the_goal_may_be_executing_before_the_engine_says_so():
    times = timer.TaskTimes()
    times.on_status("microwave", "idle", "", 9.0, WALL)
    assert (
        times.on_goal_status("microwave", [(OTHER_GOAL, 4), (GOAL, timer.EXECUTING)])
        == []
    )
    times.on_status("microwave", "executing", "open", 10.0, WALL)
    assert times.on_goal_status("microwave", [(OTHER_GOAL, 4), (GOAL, 5)]) == []
    (run,) = times.on_status("microwave", "idle", "", 18.0, WALL)
    assert (run.row()["duration_s"], run.row()["outcome"]) == ("8.0", "canceled")
    # That goal is over: the next run does not take its outcome.
    times.on_status("microwave", "executing", "close", 20.0, WALL)
    times.on_goal_status("microwave", [(GOAL, 5)])
    assert times.on_status("microwave", "idle", "", 25.0, WALL) == []
    (run,) = times.tick(30.0)
    assert run.row()["outcome"] == "unknown"


def test_no_outcome_in_time_is_written_as_unknown():
    times = started()
    times.on_status("microwave", "idle", "", 30.0, WALL)
    waited = 30.0 + timer.IDLE_CONFIRM_S + timer.OUTCOME_WAIT_S
    assert times.tick(30.0 + timer.IDLE_CONFIRM_S) == []  # the idle is confirmed
    assert times.tick(waited - 0.1) == []
    (run,) = times.tick(waited + 0.1)
    assert run.row()["outcome"] == "unknown"
    assert (
        run.row()["duration_s"] == "20.0"
    )  # ended at the idle, not when it was confirmed


def two_copies(goal_outcome=None):
    """place_container up twice: one copy stuck executing, the other running a real place_here
    from 10 s to 30 s, then idle; their statuses interleave every second."""
    times = timer.TaskTimes()
    times.set_copies("place_container", 2)
    times.on_status("place_container", "idle", "", 9.0, WALL)
    times.on_goal_status("place_container", [(GOAL, timer.EXECUTING)])
    done = []
    for second in range(10, 60):
        now = float(second)
        if goal_outcome is not None and second == 31:
            done += times.on_goal_status("place_container", [(GOAL, goal_outcome)])
        done += times.on_status("place_container", "executing", "place_here", now, WALL)
        real = "executing" if second < 30 else "idle"
        done += times.on_status("place_container", real, "place_here", now + 0.3, WALL)
        done += times.tick(now + 0.5)
    return done


def test_two_copies_of_an_engine_do_not_make_a_run_a_second():
    # Without the goal's outcome the idle is never confirmed: one run, still open.
    assert two_copies() == []
    # With it, the real run ends at its idle, flagged.
    (run,) = two_copies(goal_outcome=4)
    assert (run.row()["duration_s"], run.row()["outcome"]) == ("20.3", "succeeded")
    assert run.copies == 2
    assert "2 copies of place_container were running: may be wrong" in run.text()


def test_a_stuck_copy_running_another_action_does_not_split_the_run():
    """One copy stuck executing retrieve, the other running a real place_here from 10 s."""
    times = timer.TaskTimes()
    times.set_copies("place_container", 2)
    times.on_status("place_container", "idle", "", 9.0, WALL)
    times.on_goal_status("place_container", [(GOAL, timer.EXECUTING)])
    done = []
    for second in range(10, 30):
        now = float(second)
        done += times.on_status("place_container", "executing", "place_here", now, WALL)
        done += times.on_status(
            "place_container", "executing", "retrieve", now + 0.3, WALL
        )
        done += times.tick(now + 0.5)
    assert done == []  # not a run a second
    times.on_status("place_container", "idle", "", 30.0, WALL)
    times.on_status("place_container", "executing", "retrieve", 30.3, WALL)
    (run,) = times.on_goal_status("place_container", [(GOAL, 4)])
    assert (run.action, run.row()["duration_s"], run.copies) == (
        "place_here",
        "20.0",
        2,
    )


def test_runs_while_two_copies_are_up_are_kept_out_of_the_csvs(tmp_path):
    times = timer.TaskTimes()
    times.set_copies("place_container", 2)
    times.on_status("place_container", "idle", "", 9.0, WALL)
    times.on_goal_status("place_container", [(GOAL, timer.EXECUTING)])
    times.on_status("place_container", "executing", "place_here", 10.0, WALL)
    times.on_goal_status("place_container", [(GOAL, 4)])
    (first,) = times.on_status("place_container", "idle", "", 20.0, WALL)
    # The stuck copy's next "executing" opens a run at once, which takes in the next real goal.
    times.on_status("place_container", "executing", "place_here", 20.5, WALL)
    times.on_goal_status("place_container", [(OTHER_GOAL, timer.EXECUTING)])
    times.on_status("place_container", "executing", "place_here", 30.0, WALL)
    times.on_status("place_container", "idle", "", 40.0, WALL)
    (second,) = times.on_goal_status("place_container", [(OTHER_GOAL, 4)])
    assert (
        second.row()["duration_s"] == "19.5"
    )  # the real goal took 10 s: wrong, so flagged
    assert (first.copies, second.copies) == (2, 2)
    for run in (first, second):
        timer.write_run(tmp_path, run, "s")
    folder = tmp_path / "2026-12-08" / "s"
    assert sorted(p.name for p in folder.iterdir()) == [
        timer.TEXT_NAME,
        timer.FLAGGED_NAME,
    ]
    flagged = (folder / timer.FLAGGED_NAME).read_text().splitlines()
    assert flagged[0] == ",".join(timer.FLAGGED_FIELDS)
    assert [line.rsplit(",", 2)[1:] for line in flagged[1:]] == [["succeeded", "2"]] * 2
    assert (folder / timer.TEXT_NAME).read_text().count("may be wrong") == 2
    timer.write_run(
        tmp_path, fed(), "s"
    )  # one copy: in the CSVs and the summary as ever
    assert timer.summary(folder).splitlines()[1].split()[3:5] == ["1", "1"]


def test_a_bags_publishers_are_counted_from_its_metadata():
    humble = "- history: 3\n  depth: 0\n  reliability: 1\n- history: 3\n  depth: 0\n"
    assert timer.publishers_offered(humble) == 2
    assert timer.publishers_offered("- history: 1\n") == 1
    assert timer.publishers_offered("") == 0
    assert timer.publishers_offered([object(), object(), object()]) == 3


def test_an_idle_blip_does_not_split_a_run():
    times = started()
    times.on_progress("microwave", "pull", "", 12.0)
    times.on_status("microwave", "idle", "", 15.0, WALL)
    times.on_progress("microwave", "swing", "", 15.5)  # held: the run may not be over
    assert times.tick(16.0) == []
    times.on_status("microwave", "executing", "open", 16.2, WALL)  # it was not
    times.on_status("microwave", "idle", "", 25.0, WALL)
    (run,) = times.tick(40.0)
    assert run.row()["duration_s"] == "15.0"
    assert [r["phase"] for r in run.phase_rows()] == ["(start)", "pull", "swing"]
    assert run.copies == 1 and "copies" not in run.text()


def test_paused_time_is_counted_and_reported():
    times = started()
    times.on_status("microwave", "paused", "open", 15.0, WALL)
    times.on_status("microwave", "paused", "open", 16.0, WALL)
    times.on_status("microwave", "executing", "open", 20.0, WALL)
    times.on_status("microwave", "paused", "open", 28.0, WALL)
    times.on_status("microwave", "idle", "", 30.0, WALL)  # ended while paused
    (run,) = times.tick(40.0)
    assert (run.row()["duration_s"], run.row()["paused_s"]) == ("20.0", "7.0")


def test_a_run_under_way_at_start_is_skipped():
    times = timer.TaskTimes()
    assert times.on_status("fridge", "executing", "open", 5.0, WALL) == []
    assert times.on_status("fridge", "idle", "", 9.0, WALL) == []
    assert times.tick(60.0) == []
    times.on_status("fridge", "executing", "close", 70.0, WALL)  # the next one is timed
    times.on_status("fridge", "idle", "", 80.0, WALL)
    (run,) = times.tick(90.0)
    assert (run.action, run.row()["duration_s"]) == ("close", "10.0")


def test_an_engine_that_goes_quiet_mid_run_ends_at_its_last_status():
    times = started()
    times.on_status("microwave", "executing", "open", 14.0, WALL)
    assert times.tick(14.0 + timer.LOST_AFTER_S - 0.1) == []
    (run,) = times.tick(14.0 + timer.LOST_AFTER_S + 0.1)
    assert (run.row()["duration_s"], run.row()["outcome"]) == ("4.0", "engine_lost")
    # It comes back mid-run: start unknown again, so not timed until it has been idle.
    assert times.on_status("microwave", "executing", "open", 30.0, WALL) == []
    assert times.on_status("microwave", "idle", "", 35.0, WALL) == []
    assert times.tick(60.0) == []


def test_back_to_back_runs_are_two_rows():
    times = started("open")
    (first,) = times.on_status("microwave", "executing", "close", 25.0, WALL)
    assert (first.action, first.row()["duration_s"]) == ("open", "15.0")
    times.on_status("microwave", "idle", "", 31.0, WALL)
    (second,) = times.on_status(
        "microwave", "executing", "open", 31.5, WALL
    )  # before the outcome
    assert (second.action, second.row()["duration_s"]) == ("close", "6.0")


def test_engines_are_timed_independently():
    times = started()
    times.on_status("fridge", "idle", "", 10.0, WALL)
    times.on_status("fridge", "executing", "open", 12.0, WALL)
    times.on_status("microwave", "idle", "", 20.0, WALL)
    times.on_status("fridge", "idle", "", 42.0, WALL)
    assert {(r.engine, r.row()["duration_s"]) for r in times.tick(50.0)} == {
        ("microwave", "10.0"),
        ("fridge", "30.0"),
    }


def test_a_bags_engines_are_those_with_both_topics():
    goal = "/microwave/execute_action/_action/status"
    feedback = "/microwave/execute_action/_action/feedback"
    orchestrator = "/rammp_orchestrator/execute_action/_action"
    assert timer.engines_in(
        {
            "/microwave/status": "std_msgs/msg/String",
            goal: "action_msgs/msg/GoalStatusArray",
            feedback: timer.FEEDBACK_TYPE,
            "/arm/status": "std_msgs/msg/String",  # no execute_action: not an engine
            f"{orchestrator}/status": "action_msgs/msg/GoalStatusArray",
            f"{orchestrator}/feedback": timer.FEEDBACK_TYPE,
            "/joint_states": "sensor_msgs/msg/JointState",
        }
    ) == {"/microwave/status": "microwave", goal: "microwave", feedback: "microwave"}


def test_a_run_a_bag_ends_in_is_unfinished():
    times = started()
    assert [run.action for run in times.unfinished()] == ["open"]
    times.on_status("microwave", "idle", "", 20.0, WALL)
    assert times.unfinished() == []


def test_parse_status_takes_only_an_engines_status():
    assert timer.parse_status(
        '{"state": "executing", "action": "open", "mock": false}'
    ) == (
        "executing",
        "open",
    )
    for other in ("ready", '"ready"', "[1]", '{"state": "idle"}', ""):
        assert timer.parse_status(other) is None


def fed(outcome: int = 4):
    """A feeding run of 30 s: 2 s before its first phase, then fork 8 s, bowl 5 s, a tap 15 s."""
    times = timer.TaskTimes()
    times.on_status("feeding", "idle", "", 99.0, WALL)
    times.on_goal_status("feeding", [(GOAL, timer.EXECUTING)])
    times.on_status("feeding", "executing", "start_meal", 100.0, WALL)
    times.on_progress("feeding", "pick_up_fork", "Picking up the fork", 102.0)
    times.on_progress("feeding", "pick_up_fork", "Still picking it up", 105.0)
    times.on_progress("feeding", "locate", "Finding the bowl", 110.0)
    times.on_progress("feeding", "wait_tap", "Waiting for a tap", 115.0)
    times.on_goal_status("feeding", [(GOAL, outcome)])
    (run,) = times.on_status("feeding", "idle", "", 130.0, WALL)
    return run


def test_phases_last_from_their_first_progress_to_the_next_phase_or_the_end():
    rows = fed().phase_rows()
    assert [(r["phase"], r["start_s"], r["duration_s"]) for r in rows] == [
        ("(start)", "0.0", "2.0"),
        ("pick_up_fork", "2.0", "8.0"),
        ("locate", "10.0", "5.0"),
        ("wait_tap", "15.0", "15.0"),
    ]
    assert rows[1]["message"] == "Picking up the fork"  # the phase's first
    assert {(r["task_start"], r["engine"], r["action"]) for r in rows} == {
        ("2026-12-08T14:00:00-05:00", "feeding", "start_meal")
    }
    assert set(rows[0]) == set(timer.PHASE_FIELDS)


def test_progress_just_before_the_run_starts_is_its_first_phase():
    times = timer.TaskTimes()
    times.on_status("fridge", "idle", "", 9.0, WALL)
    times.on_progress("fridge", "stale", "", 5.0)  # an earlier run's, long before
    times.on_status("fridge", "executing", "open", 10.0, WALL)
    times.on_status("fridge", "idle", "", 20.0, WALL)
    (run,) = times.tick(30.0)
    assert run.phase_rows() == []  # no phases: the task row alone
    times.on_progress("fridge", "approach", "", 39.8)
    times.on_status("fridge", "executing", "close", 40.0, WALL)
    times.on_progress("fridge", "push", "", 44.0)
    times.on_status("fridge", "idle", "", 50.0, WALL)
    times.on_progress("fridge", "late", "", 50.5)  # after the end: not this run's
    (run,) = times.tick(60.0)
    assert [(r["phase"], r["start_s"], r["duration_s"]) for r in run.phase_rows()] == [
        ("approach", "0.0", "4.0"),
        ("push", "4.0", "6.0"),
    ]


def test_a_lost_engines_last_phase_ends_at_its_last_status():
    times = started()
    times.on_progress("microwave", "pull", "", 12.0)
    times.on_status("microwave", "executing", "open", 14.0, WALL)
    (run,) = times.tick(30.0)
    assert [(r["phase"], r["duration_s"]) for r in run.phase_rows()] == [
        ("(start)", "2.0"),
        ("pull", "2.0"),
    ]


def test_durations_read_as_seconds_then_minutes():
    assert [timer.fmt(s) for s in (0.04, 41.44, 59.9, 59.96, 82.1, 600.0)] == [
        "0.0 s",
        "41.4 s",
        "59.9 s",
        "1 min 00 s",
        "1 min 22 s",
        "10 min 00 s",
    ]


def test_a_run_reads_as_a_task_line_with_its_phases_under_it():
    assert fed().text().splitlines() == [
        "2026-12-08 14:00:00  feeding / start_meal: 30.0 s, succeeded",
        "    (start)                   2.0 s",
        "    pick_up_fork              8.0 s   Picking up the fork",
        "    locate                    5.0 s   Finding the bowl",
        "    wait_tap                 15.0 s   Waiting for a tap",
    ]


def test_a_long_message_is_cut_in_the_text_and_kept_in_the_csv():
    times = started()
    times.on_progress("microwave", "line_up", "x" * 200, 10.0)
    times.on_status("microwave", "idle", "", 20.0, WALL)
    (run,) = times.tick(30.0)
    assert run.text().splitlines()[1].endswith("x" * 69 + "…")
    assert run.phase_rows()[0]["message"] == "x" * 200


def test_runs_append_to_their_days_three_files_and_summarise(tmp_path):
    for outcome in (4, 4, 6):
        timer.write_run(tmp_path, fed(outcome))
    day = tmp_path / "2026-12-08"
    assert [p.name for p in tmp_path.iterdir()] == ["2026-12-08"]
    tasks = (day / timer.CSV_NAME).read_text().splitlines()
    assert tasks[0] == ",".join(timer.FIELDS)
    assert [line.rsplit(",", 1)[1] for line in tasks[1:]] == [
        "succeeded",
        "succeeded",
        "aborted",
    ]
    phases = (day / timer.PHASES_NAME).read_text().splitlines()
    assert phases[0] == ",".join(timer.PHASE_FIELDS) and len(phases) == 1 + 3 * 4
    assert (day / timer.TEXT_NAME).read_text() == fed().text() * 2 + fed(6).text()
    for path in (day, day / timer.CSV_NAME, tmp_path):
        header, task, *under = timer.summary(path).splitlines()
        assert header.split()[3:] == ["runs", "ok", "mean", "shortest", "longest"]
        assert task.split() == "feeding / start_meal 3 2 30.0 s 30.0 s 30.0 s".split()
        assert [line.split()[:2] for line in under] == [
            ["(start)", "3"],
            ["pick_up_fork", "3"],
            ["locate", "3"],
            ["wait_tap", "3"],
        ]
        assert under[1].split() == "pick_up_fork 3 8.0 s 8.0 s 8.0 s".split()


def test_a_run_goes_in_the_day_it_started_and_the_folder_of_days_summarises_all(
    tmp_path,
):
    late = fed()
    late.start_wall = WALL.replace(hour=23, minute=59)  # ends after midnight
    next_day = fed()
    next_day.start_wall = WALL.replace(day=9)
    for run in (late, next_day, next_day):
        timer.write_run(tmp_path, run)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-12-08", "2026-12-09"]
    runs = [
        timer.summary(p).splitlines()[1].split()[3] for p in sorted(tmp_path.iterdir())
    ]
    assert runs == ["1", "2"]
    assert timer.summary(tmp_path).splitlines()[1].split()[3] == "3"


def test_a_label_is_a_folder_under_the_day_and_summaries_nest(tmp_path):
    timer.write_run(tmp_path, fed())
    for _ in range(2):
        timer.write_run(tmp_path, fed(), "dry_run_2")
    day = tmp_path / "2026-12-08"
    assert sorted(p.name for p in day.iterdir()) == [
        "dry_run_2",
        timer.PHASES_NAME,
        timer.CSV_NAME,
        timer.TEXT_NAME,
    ]

    def runs(path):
        return timer.summary(path).splitlines()[1].split()[3]

    assert (runs(day / "dry_run_2"), runs(day), runs(tmp_path)) == ("2", "3", "3")


def test_a_run_goes_in_its_sessions_day_when_given(tmp_path):
    after_midnight = fed()
    after_midnight.start_wall = WALL.replace(day=9, hour=0, minute=30)
    timer.write_run(tmp_path, after_midnight, "dry_run_2", "2026-12-08")
    assert (tmp_path / "2026-12-08" / "dry_run_2" / timer.CSV_NAME).exists()
    assert not (tmp_path / "2026-12-09").exists()
    timer.write_run(
        tmp_path, after_midnight, "dry_run_2", None
    )  # no day: the run's own
    assert (tmp_path / "2026-12-09" / "dry_run_2" / timer.CSV_NAME).exists()


def test_a_label_is_always_one_safe_folder_name():
    assert [
        timer.read_label_text(text)
        for text in (
            "  Tuesday 8b ",
            "../../etc",
            "a/b\\c",
            "..",
            "x" * 100,
            "ok-1.2_z",
        )
    ] == ["Tuesday_8b", "etc", "abc", "", "x" * 60, "ok-1.2_z"]


def test_a_summary_needs_no_phases_file(tmp_path):
    timer.append_row(tmp_path / timer.CSV_NAME, fed(6).row())
    _, task = timer.summary(tmp_path).splitlines()
    assert task.split() == ["feeding", "/", "start_meal", "1", "0", "-", "-", "-"]


def test_a_summary_of_a_folder_with_no_times_says_so(tmp_path):
    import pytest

    with pytest.raises(SystemExit, match="no task_times.csv"):
        timer.summary(tmp_path)
