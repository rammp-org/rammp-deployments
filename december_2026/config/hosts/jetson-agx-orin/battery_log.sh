#!/bin/bash
# Battery log: a container on this host, outside sheppy, that appends the MIB's /base/battery_state to one CSV per
# calendar day for as long as this host is on, and rebuilds the report on them (report.html, in the same directory) at
# start and hourly. README.md next to this file has the columns and how to read them.
#
#   ./battery_log.sh install   (re)create the logger container; run again after a pull that touches it
#   ./battery_log.sh check     report each piece; exit 1 if any is off
#   ./battery_log.sh undo      remove the container (the logs stay)
#
# Needs docker without sudo (the user that runs sheppy is in the docker group) and this host's robot set
# (scripts/set_robot.py): the logger joins the fleet's DDS the way the recorder node does. Override LOG_DIR= to log
# elsewhere.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../../../.." && pwd)
LOG_DIR=${LOG_DIR:-/home/snorlax/rammp_bags/battery}
NAME=rammp-battery-log
# The recorder node's image (sheppy-manifest.yaml, recorder): ROS 2 with sensor_msgs and the fleet's Cyclone config.
# tests/test_battery_log.py keeps the two the same.
IMAGE=ghcr.io/rammp-org/rammp-tools/foxglove:0.3.1
ROBOT_DDS=$ROOT/december_2026/config/robots/current/cyclonedds.xml

# Seconds since the newest line of today's file was written, or empty if there is no file yet.
latest_age() {
  local f
  f="$LOG_DIR/$(date +%F).csv"
  [ -s "$f" ] && echo $(($(date +%s) - $(stat -c %Y "$f")))
}

check() {
  local bad=0 age
  ok() { if eval "$2"; then echo "ok    $1"; else echo "FAIL  $1 -- fix: $3"; bad=1; fi; }
  ok "$NAME container running" "[ \"\$(docker inspect -f '{{.State.Running}}' $NAME 2>/dev/null)\" = true ]" \
    "$0 install, then docker logs $NAME"
  ok "restarts with docker (boot, crash)" \
    "[ \"\$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' $NAME 2>/dev/null)\" = unless-stopped ]" \
    "$0 install"
  ok "runs $IMAGE" "[ \"\$(docker inspect -f '{{.Config.Image}}' $NAME 2>/dev/null)\" = $IMAGE ]" "$0 install"
  ok "$LOG_DIR writable by uid 1000 (the container's user)" \
    "[ \"\$(stat -c %u \"$LOG_DIR\" 2>/dev/null)\" = 1000 ]" "sudo chown 1000:1000 $LOG_DIR"
  age=$(latest_age)
  if [ -z "$age" ]; then
    echo "info  no samples today in $LOG_DIR -- normal if the MIB has been off all day"
  elif [ "$age" -gt 30 ]; then
    echo "info  last sample ${age} s ago -- normal if the MIB is off; otherwise see docker logs $NAME"
  else
    echo "ok    sampling: last line ${age} s ago, $(($(wc -l <"$LOG_DIR/$(date +%F).csv") - 1)) today"
  fi
  if [ -f "$LOG_DIR/report.html" ]; then
    echo "info  report: $LOG_DIR/report.html, rebuilt $(date -r "$LOG_DIR/report.html" '+%F %H:%M') (hourly)"
  else
    echo "info  no report yet: the first is built when the container starts; see docker logs $NAME"
  fi
  return $bad
}

install_() {
  if [ ! -f "$ROBOT_DDS" ]; then
    echo "FAIL  no robot set on this host ($ROBOT_DDS) -- fix: uv run scripts/set_robot.py <robot dir>" >&2
    return 1
  fi
  mkdir -p "$LOG_DIR" || return 1
  if [ "$(stat -c %u "$LOG_DIR")" != 1000 ]; then
    echo "FAIL  $LOG_DIR is not owned by uid 1000 -- fix: sudo chown 1000:1000 $LOG_DIR" >&2
    return 1
  fi
  docker pull -q "$IMAGE" >/dev/null || echo "warn  could not pull $IMAGE; using the cached image"
  docker rm -f "$NAME" >/dev/null 2>&1
  # The scripts directory, not the file: a git pull replaces the file's inode, and a file mount would keep the old one.
  # /etc/localtime makes the container's calendar day this host's. --stop-signal: SIGINT closes the day's file.
  docker run -d --name "$NAME" --restart unless-stopped \
    --network host --ipc host --user 1000:1000 --stop-signal SIGINT \
    --log-opt max-size=1m --log-opt max-file=2 \
    -e HOME=/tmp -e ROS_DOMAIN_ID=0 \
    -e CYCLONEDDS_URI=file:///etc/cyclonedds/config.xml,file:///etc/cyclonedds/robot.xml \
    -v "$ROBOT_DDS":/etc/cyclonedds/robot.xml:ro \
    -v "$ROOT/scripts":/rammp-scripts:ro \
    -v /etc/localtime:/etc/localtime:ro \
    -v "$LOG_DIR":/logs \
    "$IMAGE" python3 /rammp-scripts/battery_logger.py --dir /logs --report /logs/report.html >/dev/null || return 1
  sleep 5
  check
}

undo() {
  docker rm -f "$NAME" >/dev/null 2>&1
  echo "removed $NAME; left in place: $LOG_DIR"
}

case "${1:-}" in
  install) install_ ;;
  check) check ;;
  undo) undo ;;
  *) sed -n 2,12p "$0"; exit 2 ;;
esac
