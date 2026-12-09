"""The task timer: how a run is timed, the CSV it writes, and its wiring in the manifest.

    uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_task_timer.py -q

No ROS: task_timer.py imports rclpy only in watch().
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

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
    assert timer.read_label(tmp_path) == ""  # no label file
    timer.write_run(tmp_path, fed())
    (tmp_path / timer.LABEL_NAME).write_text("dry run 2\n")
    label = timer.read_label(tmp_path)
    assert label == "dry_run_2"
    for _ in range(2):
        timer.write_run(tmp_path, fed(), label)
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
    (tmp_path / timer.LABEL_NAME).write_text("\n")  # emptied: no label again
    assert timer.read_label(tmp_path) == ""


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


def test_recording_is_on_unless_the_file_says_off(tmp_path):
    assert timer.recording(tmp_path)  # no file
    for text, on in (("on\n", True), ("off\n", False), ("", True), (" off ", False)):
        (tmp_path / timer.RECORDING_NAME).write_text(text)
        assert timer.recording(tmp_path) is on


def test_a_summary_needs_no_phases_file(tmp_path):
    timer.append_row(tmp_path / timer.CSV_NAME, fed(6).row())
    _, task = timer.summary(tmp_path).splitlines()
    assert task.split() == ["feeding", "/", "start_meal", "1", "0", "-", "-", "-"]


def test_a_summary_of_a_folder_with_no_times_says_so(tmp_path):
    import pytest

    with pytest.raises(SystemExit, match="no task_times.csv"):
        timer.summary(tmp_path)


def test_the_node_runs_the_script_from_this_checkout_and_keeps_its_csv_on_the_host():
    manifest = yaml.safe_load((DECEMBER / "sheppy-manifest.yaml").read_text())
    (node,) = [n for n in manifest["nodes"] if n["name"] == "task_timer"]
    alt, dry_run = node["alternatives"]
    assert (alt["id"], dry_run["id"]) == ("task_timer_docker", "task_timer_dry_run")
    # The dry-run alternative is the same container, its sessions named dry_run_<n>.
    assert dry_run["container"]["command"] == [
        *alt["container"]["command"],
        "--dry-run",
    ]
    assert {k: v for k, v in dry_run["container"].items() if k != "command"} == {
        k: v for k, v in alt["container"].items() if k != "command"
    }
    assert dry_run["publishes"] == [] and "params" not in dry_run
    container = alt["container"]
    assert "../scripts/task_timer.py:/task_timer.py:ro" in container["volumes"]
    assert (REPO / "scripts" / "task_timer.py").is_file()
    assert "/home/snorlax/daily/data/task_times:/task_times" in container["volumes"]
    assert container["command"] == [
        "python3",
        "-u",
        "/task_timer.py",
        "--out",
        "/task_times",
    ]
    # The host's time zone: the files' start times are local, not the image's UTC.
    assert "/etc/localtime:/etc/localtime:ro" in container["volumes"]
    # A listener: it declares no topics of its own and takes no params.
    assert alt["publishes"] == [] and "params" not in alt


def test_both_demo_profiles_run_the_task_timer():
    # The pinned demo launch is the official dry runs' profile; the dev one is for testing.
    for name, alt in (
        ("0_december_2026_demo_launch", "task_timer_dry_run"),
        ("0_december_2026_demo_launch_dev", "task_timer_docker"),
    ):
        profile = yaml.safe_load((DECEMBER / "profiles" / f"{name}.yaml").read_text())
        assert profile["selections"]["task_timer"] == alt, name


def test_the_node_names_its_session_by_whether_it_is_a_dry_run(tmp_path, monkeypatch):
    monkeypatch.setattr(timer, "watch", lambda out, ros_args: None)
    (tmp_path / timer.today() / "session_1").mkdir(parents=True)
    for argv, label in (
        ([], "session_2"),
        (["--dry-run"], "dry_run_1"),
        (["--dry-run", "--label", "rehearsal"], "rehearsal"),
    ):
        assert timer.main(["--out", str(tmp_path), *argv]) == 0
        assert timer.read_session(tmp_path) == (label, timer.today())
        assert timer.recording(tmp_path)


SH = REPO / "scripts" / "task_timer.sh"


def test_the_host_script_runs_the_manifests_container_under_sheppys_name():
    """`start` must be the node sheppy would start, so a later `sheppy up` replaces it."""
    script = SH.read_text()
    manifest = yaml.safe_load((DECEMBER / "sheppy-manifest.yaml").read_text())
    (node,) = [n for n in manifest["nodes"] if n["name"] == "task_timer"]
    container = node["alternatives"][0]["container"]
    assert f"image={container['image']}\n" in script
    assert "name=sheppy-task_timer\n" in script
    for key, value in container["environment"].items():
        assert f"-e {key}={value}" in script
    for flag in (
        "--network host",
        "--ipc host",
        "python3 -u /task_timer.py --out /task_times",
    ):
        assert flag in script
    for mount in (
        ":/etc/cyclonedds/robot.xml:ro",
        "/task_timer.py:ro",
        "/etc/localtime:/etc/localtime:ro",
    ):
        assert mount in script
    assert (
        len(container["volumes"]) == script.count(" -v ") - 1
    )  # as_container's is the other
    assert SH.stat().st_mode & 0o111


def test_the_default_label_is_the_days_next_session(tmp_path):
    day = tmp_path / "2026-12-08"
    assert timer.next_label(tmp_path, "2026-12-08") == "session_1"  # no day folder yet
    for name in ("session_1", "session_3", "session_x", "morning_run", "session_10"):
        (day / name).mkdir(parents=True)
    (day / "session_99").write_text("")  # a file, not a session
    (tmp_path / "2026-12-07" / "session_40").mkdir(parents=True)  # another day's
    assert timer.next_label(tmp_path, "2026-12-08") == "session_11"
    assert timer.next_label(tmp_path, "2026-12-09") == "session_1"
    # Official dry runs are numbered apart from the sessions.
    assert timer.next_label(tmp_path, "2026-12-08", timer.DRY_RUN_LABEL) == "dry_run_1"
    (day / "dry_run_2").mkdir()
    assert timer.next_label(tmp_path, "2026-12-08", "dry_run_") == "dry_run_3"
    assert timer.next_label(tmp_path, "2026-12-08") == "session_11"


def test_a_session_past_midnight_stays_in_the_day_it_began(tmp_path):
    (tmp_path / timer.LABEL_NAME).write_text("dry run 2\n2026-12-08\n")
    assert timer.read_session(tmp_path) == ("dry_run_2", "2026-12-08")
    after_midnight = fed()
    after_midnight.start_wall = WALL.replace(day=9, hour=0, minute=30)
    timer.write_run(tmp_path, after_midnight, *timer.read_session(tmp_path))
    assert (tmp_path / "2026-12-08" / "dry_run_2" / timer.CSV_NAME).exists()
    assert not (tmp_path / "2026-12-09").exists()
    # A label file with no day (or not a day): the run's own day, as before.
    for text in ("dry_run_2\n", "dry_run_2\nyesterday\n"):
        (tmp_path / timer.LABEL_NAME).write_text(text)
        assert timer.read_session(tmp_path) == ("dry_run_2", None)
    timer.write_run(tmp_path, after_midnight, *timer.read_session(tmp_path))
    assert (tmp_path / "2026-12-09" / "dry_run_2" / timer.CSV_NAME).exists()
    (tmp_path / timer.LABEL_NAME).write_text("")
    assert timer.read_session(tmp_path) == ("", None)
    timer.write_session(tmp_path, "session_4", "2026-12-10")
    assert timer.read_session(tmp_path) == ("session_4", "2026-12-10")


def test_the_host_script_labels_sessions_as_the_timer_does(tmp_path):
    import subprocess

    fake = tmp_path / "bin"
    fake.mkdir()
    # `ps` lists a container only while tmp_path/up exists; `logs` shows the timer started.
    (fake / "docker").write_text(
        "#!/bin/sh\n"
        f"case $1 in ps) [ ! -e {tmp_path}/up ] || echo abc ;;"
        ' logs) echo "task times go to" ;; esac\n'
    )
    (fake / "docker").chmod(0o755)
    data = tmp_path / "task_times"
    data.mkdir()
    (data / "label").write_text("")
    (data / "recording").write_text("on\n")
    env = {
        "PATH": f"{fake}:/usr/bin:/bin",
        "TASK_TIMES_DIR": str(data),
        "HOME": str(tmp_path),
    }

    def run(*args):
        return subprocess.run([str(SH), *args], env=env, capture_output=True, text=True)

    def label_after(*args):
        assert run(*args).returncode == 0
        return timer.read_label(data)

    for text in ("  Tuesday 8b ", "../../etc", "ok-1.2_z", "dry run 2"):
        assert label_after("label", text) == timer.read_label_text(text)
        # Read as the timer reads it: the label, and the day the session began.
        assert timer.read_session(data) == (timer.read_label_text(text), timer.today())
    assert run("stop").returncode == 0 and not timer.recording(data)

    # The timer already up: `start` and a bare `label` begin the day's next session_<n>.
    (tmp_path / "up").write_text("")
    today = data / timer.today()
    assert label_after("start") == "session_1" and timer.recording(data)
    assert label_after("start") == "session_1"  # nothing was recorded in it
    (today / "session_1").mkdir(parents=True)
    assert label_after("start") == "session_2"
    (today / "session_2").mkdir()
    assert label_after("label") == "session_3"
    # `dry-run`: the day's next dry_run_<n>, numbered apart from the sessions.
    assert label_after("dry-run") == "dry_run_1" and timer.recording(data)
    (today / "dry_run_1").mkdir()
    assert label_after("dry-run") == "dry_run_2"
    assert label_after("start", "dry run 7") == "dry_run_7"
    assert "recording stopped" not in run("status").stdout

    # Renaming the session being recorded carries on under the new name, in its own day,
    # even when that day is not today (a session past midnight).
    (data / "2026-12-08" / "dry_run_2").mkdir(parents=True)
    timer.write_session(data, "dry_run_2", "2026-12-08")
    (fake / "docker").write_text(
        "#!/bin/sh\n"
        f"case $1 in ps) [ ! -e {tmp_path}/up ] || echo abc ;;"
        ' logs) echo "task times go to" ;;'
        # as_container's `run` runs its command here, on tmp_path's folder.
        ' run) case "$*" in *--entrypoint*) for a; do last=$a; done;'
        f' sh -c "$(printf %s "$last" | sed "s#/task_times#{data}#g")" ;; esac ;; esac\n'
    )
    renamed = run("rename", "dry_run_2", "dry_run_1", "2026-12-08")
    assert renamed.returncode == 0, renamed.stderr
    assert (data / "2026-12-08" / "dry_run_1").is_dir()
    assert timer.read_session(data) == ("dry_run_1", "2026-12-08")

    # Not up: `start` runs the container, which names the session itself (a fake here).
    timer.write_session(data, "dry_run_7", timer.today())
    (tmp_path / "up").unlink()
    assert label_after("start") == "dry_run_7"

    assert run("rename", "nope", "x").returncode == 1
    assert run("bogus").returncode == 2
    for args in (("help",), ("--help",), ("-h",), ()):
        shown = run(*args)
        assert shown.returncode == 0 and shown.stdout.startswith("Usage: task_timer.sh")
        for command in (
            "start",
            "dry-run",
            "stop",
            "label",
            "rename",
            "status",
            "summary",
            "help",
        ):
            assert f"\n  {command}" in shown.stdout
    assert "Unknown command 'bogus'" in run("bogus").stderr
