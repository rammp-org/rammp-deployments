#!/bin/bash
# Launch at boot: a systemd unit that runs `sheppy up <profile>` on this deployment's manifest once docker and the
# network are up, and `sheppy down` at shutdown. README.md next to this file has what that means for a robot that
# powers on with nobody watching it.
#
#   sudo ./boot_launch.sh install <profile>   launch profiles/<profile>.yaml at every boot, from the next one
#        ./boot_launch.sh check               report each piece and how the last launch went; exit 1 if any is off
#   sudo ./boot_launch.sh undo                stop launching at boot (a stack that is up stays up)
#
# The unit runs sheppy as the user that owns this checkout (the one that runs sheppy by hand; any sudoer can install
# it for them), so `sheppy status`, `down` and `up` from their shell reach the same sheppyd. Override SHEPPY= if
# sheppy isn't in that user's ~/.local/bin.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../../../.." && pwd)
MANIFEST=$ROOT/december_2026/sheppy-manifest.yaml
PROFILES=$ROOT/december_2026/profiles
ROBOT_DDS=$ROOT/december_2026/config/robots/current/cyclonedds.xml
UNIT=rammp-boot-launch
UNIT_FILE=/etc/systemd/system/$UNIT.service
# The checkout's owner, not the sudo caller: sheppyd and its state (~/.sheppy) are theirs.
RUN_USER=$(stat -c %U "$ROOT")
SHEPPY=${SHEPPY:-$(getent passwd "$RUN_USER" | cut -d: -f6)/.local/bin/sheppy}

# The unit that launches profile $1.
unit() {
  cat <<EOF
# Written by boot_launch.sh install (rammp-deployments config/hosts/jetson-agx-orin).
[Unit]
Description=Bring the RAMMP stack up at boot (sheppy up $1)
Wants=network-online.target
After=network-online.target docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
User=$RUN_USER
# After a power cut sheppyd's state file still lists the last stack. While docker is slow to answer, as it is at
# boot, \`up\` takes those containers for running, starts none of them and exits 0. \`down\` empties the state; with
# nothing recorded it does nothing.
ExecStartPre=-$SHEPPY down
ExecStart=$SHEPPY up $1 --manifest $MANIFEST
ExecStop=$SHEPPY down
# sheppyd and the process nodes (the UI) run in this unit's cgroup. They are sheppy's to stop: with the default,
# one node failing to start (\`up\` exits 1) has systemd kill them and leave the containers running.
KillMode=process

[Install]
WantedBy=multi-user.target
EOF
}

# The profile the installed unit launches, or empty.
installed_profile() { sed -n 's/^ExecStart=.* up \([^ ]*\) --manifest .*/\1/p' $UNIT_FILE 2>/dev/null; }

check() {
  local bad=0 profile
  ok() { if eval "$2"; then echo "ok    $1"; else echo "FAIL  $1 -- fix: $3"; bad=1; fi; }
  ok "sheppy for $RUN_USER ($SHEPPY)" "[ -x '$SHEPPY' ]" \
    "install sheppy as $RUN_USER (the repo's README.md, step 1), or set SHEPPY="
  ok "docker starts at boot" "systemctl is-enabled -q docker" "sudo systemctl enable docker"
  ok "robot set ($ROBOT_DDS)" "[ -f '$ROBOT_DDS' ]" "uv run scripts/set_robot.py <robot dir>"
  ok "$UNIT enabled at boot" "systemctl is-enabled -q $UNIT" "sudo $0 install <profile>"
  profile=$(installed_profile)
  [ -n "$profile" ] || return $bad
  ok "it launches $profile, which exists" "[ -f '$PROFILES/$profile.yaml' ]" "sudo $0 install <profile>"
  ok "it is the unit this checkout writes" "unit '$profile' | cmp -s - $UNIT_FILE" "sudo $0 install $profile"
  if systemctl is-failed -q $UNIT; then
    echo "FAIL  the last launch: a node did not come up -- see: sheppy status, journalctl -u $UNIT -b"
    bad=1
  elif systemctl is-active -q $UNIT; then
    echo "ok    the last launch: every node came up ($(systemctl show -p ActiveEnterTimestamp --value $UNIT))"
  else
    echo "info  not launched since it was installed: it runs at the next boot, or now with sudo systemctl start $UNIT"
  fi
  return $bad
}

install_() {
  local profile=${1:-}
  if [ "$(id -u)" != 0 ]; then
    echo "run with sudo (any sudoer): the unit runs sheppy as $RUN_USER, who owns $ROOT" >&2
    return 1
  fi
  if [ ! -f "$PROFILES/$profile.yaml" ]; then
    echo "FAIL  no profile '$profile' -- one of: $(basename -s .yaml "$PROFILES"/*.yaml | xargs)" >&2
    return 1
  fi
  if [ ! -x "$SHEPPY" ]; then
    echo "FAIL  no sheppy at $SHEPPY -- fix: install it as $RUN_USER (the repo's README.md, step 1), or set SHEPPY=" >&2
    return 1
  fi
  unit "$profile" >$UNIT_FILE
  systemctl daemon-reload
  systemctl enable -q $UNIT
  # Not started here: that would take down whatever is up now, and start a driver that can move the arm.
  check
}

undo() {
  systemctl disable -q $UNIT 2>/dev/null
  rm -f $UNIT_FILE
  systemctl daemon-reload
  echo "removed $UNIT; a stack that is up stays up (sheppy down stops it)"
}

case "${1:-}" in
  install) install_ "${2:-}" ;;
  check) check ;;
  undo) undo ;;
  *) sed -n 2,12p "$0"; exit 2 ;;
esac
