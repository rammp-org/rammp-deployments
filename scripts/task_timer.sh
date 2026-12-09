#!/usr/bin/env bash
# Start, stop, label and rename the task timer's recordings (scripts/task_timer.py: how long
# each engine's tasks and their phases took). Run it on the robot as the user sheppy runs
# as (not with sudo):
#
#   scripts/task_timer.sh help      # every command and what it does (below: usage)
#
# The records are /home/snorlax/daily/data/task_times/<YYYY-MM-DD>/[<label>/]task_times.txt (and
# two CSVs), <YYYY-MM-DD> the day the session began. In `rename`, <old> `unlabelled` is the
# day's tasks recorded with no label.
#
# The timer is the manifest's task_timer node. A profile that selects it has it up with the
# stack, recording from the start. Otherwise `start` runs it here, the same container under the
# name sheppy gives it (sheppy-task_timer), so that a later `sheppy up` of such a profile
# replaces it and a task is never written twice. `stop` takes down a timer `start` ran here; one
# sheppy started it leaves up and listening, writing nothing (sheppy owns that container), and
# recording is on again at that container's next start or the next `start`.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# The checkout whose robot config the container reads: this one, or the robot's when this
# script was copied out of a checkout.
root=$(dirname "$here")
[ -d "$root/december_2026" ] || root=${RAMMP_DEPLOYMENTS:-$HOME/rammp-deployments}
data=${TASK_TIMES_DIR:-/home/snorlax/daily/data/task_times}
# Keep in step with the manifest's task_timer node (tests/test_task_timer.py checks).
image=ghcr.io/rammp-org/rammp-tools/foxglove:0.3.3
name=sheppy-task_timer

usage() {
    cat <<HELP
Usage: $(basename "$0") <command>

Records how long each robot task, and each phase inside it, takes.

Commands:
  start [label]                    Start recording a new session. Without a label it is named
                                   session_1, session_2, ... (the next number for today).
  dry-run                          Start recording an official dry run: dry_run_1, dry_run_2, ...
  stop                             Stop recording.
  label [name]                     Change the label for tasks from now on, without stopping.
                                   No name: the next session_<n>.
  rename <old> <new> [YYYY-MM-DD]  Rename a recorded session (today's unless a date is given).
                                   <old> "unlabelled" is the tasks recorded with no label.
  status                           Show whether it is recording, the label, and today's sessions.
  summary [label] [YYYY-MM-DD]     Show the times per task and per phase: a session, or the whole day.
  help                             Show this.

Examples:
  $(basename "$0") dry-run
  $(basename "$0") rename session_2 morning_run
  $(basename "$0") summary morning_run

Records: $data/<YYYY-MM-DD>/[<label>/]task_times.txt, the day a session began: one that runs
past midnight stays in one folder.
HELP
}
running() { [ -n "$(docker ps -q --filter "name=^${name}$")" ]; }
# Started by this script (not by sheppy): `start` marks its container with this docker label.
ours() { [ -n "$(docker ps -q --filter "name=^${name}$" --filter label=task_timer.started_by=script)" ]; }
today() { date +%F; }

# A folder name, as task_timer.py's read_label_text makes one of the label file's text.
clean() { printf '%s' "$1" | tr -s '[:space:]' '_' | tr -cd 'A-Za-z0-9_.-' | sed 's/^[._]*//; s/[._]*$//' | cut -c1-60; }

# The label file: the session's label, then the day it began (task_timer.py's read_session).
label_now() { head -n1 "$data/label" 2>/dev/null || true; }
label_day() { sed -n 2p "$data/label" 2>/dev/null || true; }

# set_label <label> [day the session began: today]
set_label() {
    local label
    label=$(clean "${1:-}")
    printf '%s\n%s\n' "$label" "${2:-$(today)}" >"$data/label"
    if [ -n "$label" ]; then echo "label: $label"; else echo "label: none"; fi
}

# The folder is the container's (root's): its files change hands through a container.
as_container() { docker run --rm --network none -v "$data:/task_times" --entrypoint sh "$image" -c "$1"; }

# An official dry run is a session labelled the day's next dry_run_<n>.
if [ "${1:-}" = dry-run ]; then
    set -- start "$(python3 "$here/task_timer.py" next-label "$data" --prefix dry_run_)"
fi

case ${1:-} in
start)
    label=$(clean "${2:-}")
    if ! running; then
        labelled=()
        [ -z "$label" ] || labelled=(--label "$label")
        docker rm -f "$name" >/dev/null 2>&1 || true
        docker run -d --rm --name "$name" --label task_timer.started_by=script --network host --ipc host \
            -v "$root/december_2026/config/robots/current/cyclonedds.xml:/etc/cyclonedds/robot.xml:ro" \
            -v "$here/task_timer.py:/task_timer.py:ro" \
            -v "$data:/task_times" \
            -v /etc/localtime:/etc/localtime:ro \
            -e CYCLONEDDS_URI=file:///etc/cyclonedds/config.xml,file:///etc/cyclonedds/robot.xml \
            -e ROS_DOMAIN_ID=0 \
            "$image" python3 -u /task_timer.py --out /task_times ${labelled[@]+"${labelled[@]}"} >/dev/null
        # As it starts it names the session (the label given, or the next session_<n>) and makes
        # the label and recording files writable by this user: wait until it has.
        for _ in $(seq 75); do docker logs "$name" 2>&1 | grep -q "task times go to" && break; sleep 0.2; done
        [ -w "$data/label" ] || { echo "the timer did not start: docker logs $name" >&2; exit 1; }
    else
        # Already up (sheppy's, or an earlier start): a new session from here on.
        [ -n "$label" ] || label=$(python3 "$here/task_timer.py" next-label "$data")
        set_label "$label" >/dev/null
    fi
    echo on >"$data/recording"
    echo "recording to $data/$(label_day)/$(label_now)"
    ;;
stop)
    [ -w "$data/recording" ] || { echo "nothing to stop: the timer has never run here" >&2; exit 1; }
    echo off >"$data/recording"
    if ours; then
        docker stop -t 5 "$name" >/dev/null
        echo "stopped recording (timer down)"
    elif running; then
        echo "stopped recording (sheppy's timer stays up, writing nothing)"
    else
        echo "stopped recording (the timer was not running)"
    fi
    ;;
label)
    [ -w "$data/label" ] || { echo "no $data/label yet: run '$0 start' first" >&2; exit 1; }
    label=$(clean "${2:-}")
    [ -n "$label" ] || label=$(python3 "$here/task_timer.py" next-label "$data")
    set_label "$label"
    ;;
rename)
    [ $# -ge 3 ] || { usage >&2; exit 2; }
    day=${4:-$(today)}
    new=$(clean "$3")
    [ -n "$new" ] || { echo "'$3' leaves no folder name" >&2; exit 2; }
    [ ! -e "$data/$day/$new" ] || { echo "$day/$new already exists: nothing renamed" >&2; exit 1; }
    if [ "$2" = unlabelled ]; then
        [ -f "$data/$day/task_times.csv" ] || { echo "no unlabelled tasks on $day" >&2; exit 1; }
        as_container "cd /task_times/$day && mkdir $new && mv task_times.txt task_times.csv $new/ && { [ ! -f task_phases.csv ] || mv task_phases.csv $new/; }"
    else
        old=$(clean "$2")
        [ -n "$old" ] && [ -d "$data/$day/$old" ] || { echo "no session '$2' on $day" >&2; exit 1; }
        as_container "mv /task_times/$day/$old /task_times/$day/$new"
        # Still the session being recorded: carry on under the new name, in the same day.
        session_day=$(label_day)
        if [ "$day" = "${session_day:-$(today)}" ] && [ "$(label_now)" = "$old" ]; then set_label "$new" "$day"; fi
    fi
    echo "$day: $2 -> $new"
    ;;
status)
    if ! running; then
        echo "timer: not running ('$0 start' runs it)"
    elif [ "$(cat "$data/recording" 2>/dev/null)" = off ]; then
        echo "timer: up, recording stopped ('$0 start' records again)"
    else
        echo "timer: recording"
    fi
    label=$(label_now)
    session_day=$(label_day)
    echo "label: ${label:-none}${session_day:+ (began $session_day)}"
    echo "today ($(today)):"
    found=0
    for csv in "$data/$(today)"/task_times.csv "$data/$(today)"/*/task_times.csv; do
        [ -f "$csv" ] || continue
        found=1
        session=$(basename "$(dirname "$csv")")
        [ "$session" != "$(today)" ] || session=unlabelled
        echo "  $session: $(($(wc -l <"$csv") - 1)) tasks"
    done
    [ "$found" = 1 ] || echo "  nothing recorded"
    ;;
summary)
    label= day=$(today)
    for arg in "${@:2}"; do
        if [[ $arg =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then day=$arg; else label=$(clean "$arg"); fi
    done
    python3 "$here/task_timer.py" summary "$data/$day/$label"
    ;;
-h | --help | help) usage ;;
"") usage ;;
*) echo "Unknown command '$1'." >&2; echo >&2; usage >&2; exit 2 ;;
esac
