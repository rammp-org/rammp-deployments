#!/usr/bin/env bash
# Start, stop, label and rename the monitor's sessions (scripts/monitor.py: each engine's task
# times, its CPU and memory idle and busy, and what software ran). Run it on the robot as the
# user sheppy runs as (not with sudo):
#
#   scripts/monitor.sh help      # every command and what it does (below: usage)
#
# A session is /home/snorlax/daily/data/monitor/<YYYY-MM-DD>/<label>/, <YYYY-MM-DD> the day it
# began. In `rename`, <old> `unlabelled` is what the day recorded with no label.
#
# The monitor is the manifest's monitor node. A profile that selects it has it up with the
# stack, recording from the start. Otherwise `start` runs it here, the same container under the
# name sheppy gives it (sheppy-monitor), so that a later `sheppy up` of such a profile replaces
# it and nothing is written twice. Run this way it has every part on (the node's parameters'
# defaults). `stop` takes down a monitor `start` ran here; one sheppy started it leaves up,
# writing nothing (sheppy owns that container), and recording is on again at that container's
# next start or the next `start`.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# The checkout whose robot config the container reads: this one, or the robot's when this
# script was copied out of a checkout.
root=$(dirname "$here")
[ -d "$root/december_2026" ] || root=${RAMMP_DEPLOYMENTS:-$HOME/rammp-deployments}
data=${MONITOR_DIR:-/home/snorlax/daily/data/monitor}
# Keep in step with the manifest's monitor node (tests/test_monitor.py checks).
image=ghcr.io/rammp-org/rammp-tools/foxglove:0.3.3
name=sheppy-monitor

usage() {
    cat <<HELP
Usage: $(basename "$0") <command>

Records each robot task's time and phases, each engine's CPU and memory, and what ran.

Commands:
  start [label]                    Start recording a new session. Without a label it is named
                                   session_1, session_2, ... (the next number for today).
  dry-run                          Start recording an official dry run: dry_run_1, dry_run_2, ...
  stop                             Stop recording.
  label [name]                     Change the label from now on, without stopping.
                                   No name: the next session_<n>.
  rename <old> <new> [YYYY-MM-DD]  Rename a recorded session (today's unless a date is given).
                                   <old> "unlabelled" is the tasks recorded with no label.
  status                           Show whether it is recording, the label, and today's sessions.
  summary [label] [YYYY-MM-DD]     Show task and phase times, engine load and versions: a session,
                                   or the whole day.
  publish                          Put the records on the web page (scripts/monitor_publish.sh):
                                   needs the internet, and leave to push to the page's branch.
  help                             Show this.

Examples:
  $(basename "$0") dry-run
  $(basename "$0") rename session_2 morning_run
  $(basename "$0") summary morning_run

Records: $data/<YYYY-MM-DD>/<label>/, the day a session began: one that runs past midnight
         stays in one folder.
Live:    watch -n 5 cat $data/now.txt
HELP
}
running() { [ -n "$(docker ps -q --filter "name=^${name}$")" ]; }
# Started by this script (not by sheppy): `start` marks its container with this docker label.
ours() { [ -n "$(docker ps -q --filter "name=^${name}$" --filter label=monitor.started_by=script)" ]; }
today() { date +%F; }

# A folder name, as task_timer.py's read_label_text (monitor.py's labels) makes one of the label file's text.
clean() { printf '%s' "$1" | tr -s '[:space:]' '_' | tr -cd 'A-Za-z0-9_.-' | sed 's/^[._]*//; s/[._]*$//' | cut -c1-60; }

# The label file: the session's label, then the day it began (monitor.py's read_session).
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
as_container() { docker run --rm --network none -v "$data:/monitor" --entrypoint sh "$image" -c "$1"; }

# An official dry run is a session labelled the day's next dry_run_<n>.
if [ "${1:-}" = dry-run ]; then
    set -- start "$(python3 "$here/monitor.py" next-label "$data" --prefix dry_run_)"
fi

case ${1:-} in
start)
    label=$(clean "${2:-}")
    if ! running; then
        labelled=()
        [ -z "$label" ] || labelled=(--label "$label")
        docker rm -f "$name" >/dev/null 2>&1 || true
        docker run -d --rm --name "$name" --label monitor.started_by=script --network host --ipc host \
            --pid host --cap-add SYS_PTRACE \
            -v "$root/december_2026/config/robots/current/cyclonedds.xml:/etc/cyclonedds/robot.xml:ro" \
            -v "$here:/scripts:ro" \
            -v /var/run/docker.sock:/var/run/docker.sock \
            -v /sys/fs/cgroup:/host_cgroup:ro \
            -v "$data:/monitor" \
            -v /etc/localtime:/etc/localtime:ro \
            -e CYCLONEDDS_URI=file:///etc/cyclonedds/config.xml,file:///etc/cyclonedds/robot.xml \
            -e ROS_DOMAIN_ID=0 \
            "$image" python3 -u /scripts/monitor.py --out /monitor ${labelled[@]+"${labelled[@]}"} >/dev/null
        # As it starts it names the session (the label given, or the next session_<n>) and makes
        # the label and recording files writable by this user: wait until it has.
        for _ in $(seq 75); do docker logs "$name" 2>&1 | grep -q "monitor: session" && break; sleep 0.2; done
        [ -w "$data/label" ] || { echo "the monitor did not start: docker logs $name" >&2; exit 1; }
    else
        # Already up (sheppy's, or an earlier start): a new session from here on.
        [ -n "$label" ] || label=$(python3 "$here/monitor.py" next-label "$data")
        set_label "$label" >/dev/null
    fi
    echo on >"$data/recording"
    echo "recording to $data/$(label_day)/$(label_now)"
    ;;
stop)
    [ -w "$data/recording" ] || { echo "nothing to stop: the monitor has never run here" >&2; exit 1; }
    echo off >"$data/recording"
    if ours; then
        docker stop -t 5 "$name" >/dev/null
        echo "stopped recording (monitor down)"
    elif running; then
        echo "stopped recording (sheppy's monitor stays up, writing nothing)"
    else
        echo "stopped recording (the monitor was not running)"
    fi
    ;;
publish)
    MONITOR_ROBOT_DIRS="$data $(dirname "$data")/task_times" "$here/monitor_publish.sh" --here
    ;;
label)
    [ -w "$data/label" ] || { echo "no $data/label yet: run '$0 start' first" >&2; exit 1; }
    label=$(clean "${2:-}")
    [ -n "$label" ] || label=$(python3 "$here/monitor.py" next-label "$data")
    set_label "$label"
    ;;
rename)
    [ $# -ge 3 ] || { usage >&2; exit 2; }
    day=${4:-$(today)}
    new=$(clean "$3")
    [ -n "$new" ] || { echo "'$3' leaves no folder name" >&2; exit 2; }
    [ ! -e "$data/$day/$new" ] || { echo "$day/$new already exists: nothing renamed" >&2; exit 1; }
    if [ "$2" = unlabelled ]; then
        files=$(cd "$data/$day" 2>/dev/null && find . -maxdepth 1 -type f ! -name '.*' -printf '%f ' || true)
        [ -n "$files" ] || { echo "nothing unlabelled on $day" >&2; exit 1; }
        as_container "cd /monitor/$day && mkdir $new && mv $files $new/"
    else
        old=$(clean "$2")
        [ -n "$old" ] && [ -d "$data/$day/$old" ] || { echo "no session '$2' on $day" >&2; exit 1; }
        as_container "mv /monitor/$day/$old /monitor/$day/$new"
        # Still the session being recorded: carry on under the new name, in the same day.
        session_day=$(label_day)
        if [ "$day" = "${session_day:-$(today)}" ] && [ "$(label_now)" = "$old" ]; then set_label "$new" "$day"; fi
    fi
    echo "$day: $2 -> $new"
    ;;
status)
    if ! running; then
        echo "monitor: not running ('$0 start' runs it)"
    elif [ "$(cat "$data/recording" 2>/dev/null)" = off ]; then
        echo "monitor: up, recording stopped ('$0 start' records again)"
    else
        echo "monitor: recording"
    fi
    label=$(label_now)
    session_day=$(label_day)
    echo "label: ${label:-none}${session_day:+ (began $session_day)}"
    echo "today ($(today)):"
    found=0
    for folder in "$data/$(today)" "$data/$(today)"/*/; do
        folder=${folder%/}
        [ -d "$folder" ] || continue
        session=$(basename "$folder")
        if [ "$session" = "$(today)" ]; then
            session=unlabelled
            [ -n "$(find "$folder" -maxdepth 1 -type f -print -quit)" ] || continue
        fi
        found=1
        tasks=0
        [ ! -f "$folder/task_times.csv" ] || tasks=$(($(wc -l <"$folder/task_times.csv") - 1))
        alerts=0
        [ ! -f "$folder/idle_alerts.txt" ] || alerts=$(grep -vc "back under" "$folder/idle_alerts.txt" || true)
        echo "  $session: $tasks tasks, $alerts idle-load alerts"
    done
    [ "$found" = 1 ] || echo "  nothing recorded"
    ;;
summary)
    label= day=$(today)
    for arg in "${@:2}"; do
        if [[ $arg =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then day=$arg; else label=$(clean "$arg"); fi
    done
    python3 "$here/monitor.py" summary "$data/$day/$label"
    ;;
-h | --help | help) usage ;;
"") usage ;;
*) echo "Unknown command '$1'." >&2; echo >&2; usage >&2; exit 2 ;;
esac
