#!/bin/bash
# Battery log: a systemd service on this host, outside sheppy, that appends the MIB's /base/battery_state to one CSV
# per calendar day for as long as this host is on, and rebuilds the report on them (report.html, in the same
# directory) at start and hourly. It also keeps the MIB's latest /base/control_status in control_status.json there,
# for readers that must not start a ROS 2 node of their own. README.md next to this file has the columns and how to
# read them.
#
#   sudo ./battery_log.sh install   install and start the service; run again after a pull that touches it
#        ./battery_log.sh check     report each piece; exit 1 if any is off
#   sudo ./battery_log.sh undo      remove the service (the logs stay)
#
# Runs on this host's ROS 2 (/opt/ros/$ROS_DISTRO, rclpy and rmw_cyclonedds_cpp), as the user that owns this checkout
# (the one that runs sheppy; any sudoer can install it for them), and joins the fleet's DDS with
# config/dds/cyclonedds-host.xml plus this host's robot (scripts/set_robot.py). Override LOG_DIR= to log elsewhere.
# The control status needs rammp_common_interfaces: the service sources INTERFACES_SETUP when it exists, and logs the
# battery alone when it doesn't.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../../../.." && pwd)
LOG_DIR=${LOG_DIR:-/home/snorlax/rammp_bags/battery}
ROS_DISTRO=${ROS_DISTRO:-humble}
INTERFACES_SETUP=${INTERFACES_SETUP:-/home/snorlax/rammp-interfaces-ros2/install/setup.bash}
UNIT=rammp-battery-log
# The checkout's owner, not the sudo caller: they own the logs and the files the service runs.
RUN_USER=$(stat -c %U "$ROOT")
HOST_DDS=$ROOT/december_2026/config/dds/cyclonedds-host.xml
# Through the link, not its target: the service follows set_robot.py on its next restart.
ROBOT_DDS=$ROOT/december_2026/config/robots/current/cyclonedds.xml

# Seconds since the newest line of today's file was written, or empty if there is no file yet.
latest_age() {
  local f
  f="$LOG_DIR/$(date +%F).csv"
  [ -s "$f" ] && echo $(($(date +%s) - $(stat -c %Y "$f")))
}

# Whether the service's user can write the logs (from install, which runs as root, or from check, as that user).
writable() { if [ "$(id -u)" = 0 ]; then sudo -u "$RUN_USER" test -w "$LOG_DIR"; else test -w "$LOG_DIR"; fi; }

ros_ok() { bash -c "source /opt/ros/$ROS_DISTRO/setup.bash && python3 -c 'import rclpy, sensor_msgs.msg'" 2>/dev/null; }

# Whether the service's environment has ControlStatus (sourced as in ExecStart).
interfaces_ok() {
  bash -c "source /opt/ros/$ROS_DISTRO/setup.bash && source '$INTERFACES_SETUP' &&
    python3 -c 'import rammp_common_interfaces.msg as m; m.ControlStatus'" >/dev/null 2>&1
}

# Seconds since control_status.json was last written, or empty if there is none.
control_age() {
  local f="$LOG_DIR/control_status.json"
  [ -s "$f" ] && echo $(($(date +%s) - $(stat -c %Y "$f")))
}

check() {
  local bad=0 age
  ok() { if eval "$2"; then echo "ok    $1"; else echo "FAIL  $1 -- fix: $3"; bad=1; fi; }
  ok "ROS 2 $ROS_DISTRO with rclpy and sensor_msgs" ros_ok "sudo apt install ros-$ROS_DISTRO-ros-base"
  ok "rmw_cyclonedds_cpp" "[ -e /opt/ros/$ROS_DISTRO/lib/librmw_cyclonedds_cpp.so ]" \
    "sudo apt install ros-$ROS_DISTRO-rmw-cyclonedds-cpp"
  ok "robot set ($ROBOT_DDS)" "[ -f '$ROBOT_DDS' ]" "uv run scripts/set_robot.py <robot dir>"
  ok "$UNIT running, and enabled at boot" "systemctl is-active -q $UNIT && systemctl is-enabled -q $UNIT" \
    "sudo $0 install, then journalctl -u $UNIT"
  ok "$LOG_DIR writable by $RUN_USER" writable "sudo chown $RUN_USER: $LOG_DIR"
  age=$(latest_age)
  if [ -z "$age" ]; then
    echo "info  no samples today in $LOG_DIR -- normal if the MIB has been off all day"
  elif [ "$age" -gt 30 ]; then
    echo "info  last sample ${age} s ago -- normal if the MIB is off; otherwise see journalctl -u $UNIT"
  else
    echo "ok    sampling: last line ${age} s ago, $(($(wc -l <"$LOG_DIR/$(date +%F).csv") - 1)) today"
  fi
  if ! interfaces_ok; then
    echo "info  no rammp_common_interfaces from $INTERFACES_SETUP: battery only, no control_status.json" \
      "-- build rammp-interfaces-ros2 there (or set INTERFACES_SETUP=), then sudo $0 install"
  else
    age=$(control_age)
    if [ -z "$age" ]; then
      echo "info  no control_status.json yet -- normal if the MIB is off"
    elif [ "$age" -gt 10 ]; then
      echo "info  control_status.json last written ${age} s ago -- normal if the MIB is off"
    else
      echo "ok    control status: $LOG_DIR/control_status.json, written ${age} s ago"
    fi
  fi
  if [ -f "$LOG_DIR/report.html" ]; then
    echo "info  report: $LOG_DIR/report.html, rebuilt $(date -r "$LOG_DIR/report.html" '+%F %H:%M') (hourly)"
  else
    echo "info  no report yet: the first is built when the service starts; see journalctl -u $UNIT"
  fi
  return $bad
}

install_() {
  if [ "$(id -u)" != 0 ]; then
    echo "run with sudo (any sudoer): the service runs as $RUN_USER, who owns $ROOT" >&2
    return 1
  fi
  if ! ros_ok; then
    echo "FAIL  no ROS 2 $ROS_DISTRO with rclpy here -- fix: sudo apt install ros-$ROS_DISTRO-ros-base" >&2
    return 1
  fi
  if [ ! -f "$ROBOT_DDS" ]; then
    echo "FAIL  no robot set on this host ($ROBOT_DDS) -- fix: uv run scripts/set_robot.py <robot dir>" >&2
    return 1
  fi
  sudo -u "$RUN_USER" mkdir -p "$LOG_DIR" || return 1
  cat >/etc/systemd/system/$UNIT.service <<EOF
# Written by battery_log.sh install (rammp-deployments config/hosts/jetson-agx-orin).
[Unit]
Description=Log the chair battery (/base/battery_state) to one CSV per day, and its report
Wants=network-online.target
After=network-online.target

[Service]
User=$RUN_USER
Environment=ROS_DOMAIN_ID=0
Environment=RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
Environment=CYCLONEDDS_URI=file://$HOST_DDS,file://$ROBOT_DDS
# The interfaces add /base/control_status; without them (or if they fail to source) the battery is still logged.
ExecStart=/bin/bash -c 'source /opt/ros/$ROS_DISTRO/setup.bash && { [ ! -f $INTERFACES_SETUP ] || source $INTERFACES_SETUP || true; } && exec python3 $ROOT/scripts/battery_logger.py --dir $LOG_DIR --report $LOG_DIR/report.html'
# SIGINT closes the day's file; a crash or a missing NIC at boot (eno1) retries.
KillSignal=SIGINT
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable -q $UNIT
  systemctl restart $UNIT
  sleep 5
  check
}

undo() {
  systemctl disable -q --now $UNIT 2>/dev/null
  rm -f /etc/systemd/system/$UNIT.service
  systemctl daemon-reload
  echo "removed $UNIT; left in place: $LOG_DIR"
}

case "${1:-}" in
  install) install_ ;;
  check) check ;;
  undo) undo ;;
  *) sed -n 2,16p "$0"; exit 2 ;;
esac
