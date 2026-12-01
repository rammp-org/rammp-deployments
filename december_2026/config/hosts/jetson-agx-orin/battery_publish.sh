#!/bin/bash
# Battery report on the docs site: once a day, the first time this host is on and online, turn battery_log.sh's CSVs
# into scripts/battery_report.py's page and push it to rammp-org.github.io's main as website/public/battery/index.html
# (https://rammp-org.github.io/battery/). README.md next to this file has the details.
#
#   sudo ./battery_publish.sh install   deploy key, systemd timer (10 min after boot, then hourly until it publishes)
#        ./battery_publish.sh check     report each piece; exit 1 if any is off
#        ./battery_publish.sh run       publish now if today's report isn't up yet (FORCE=1: publish anyway)
#   sudo ./battery_publish.sh undo      remove the timer (the key and the logs stay)
#
# The deploy key can write to rammp-org.github.io and nothing else. install prints its public half: an org admin adds
# it once (Settings > Deploy keys, "Allow write access"). Override LOG_DIR= as for battery_log.sh.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../../../.." && pwd)
SELF=$ROOT/december_2026/config/hosts/jetson-agx-orin/battery_publish.sh
SITE_REPO=rammp-org/rammp-org.github.io
PAGE=website/public/battery/index.html
UNIT=rammp-battery-publish
# The user that runs it: the sudo caller at install, the unit's User= after.
RUN_USER=${SUDO_USER:-$(id -un)}
RUN_HOME=$(getent passwd "$RUN_USER" 2>/dev/null | cut -d: -f6)
RUN_HOME=${RUN_HOME:-$(eval echo "~$RUN_USER")}
LOG_DIR=${LOG_DIR:-/home/snorlax/rammp_bags/battery}
KEY=$RUN_HOME/.ssh/rammp_battery_publish_ed25519
STATE=${STATE:-$RUN_HOME/.local/state/rammp-battery-publish}
SITE_URL=${SITE_URL:-git@github.com:$SITE_REPO.git}
export GIT_SSH_COMMAND="ssh -i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o BatchMode=yes"

# What GitHub says to this key: "Hi rammp-org/rammp-org.github.io! You've successfully authenticated" for a deploy key.
key_greeting() { ssh -i "$KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o BatchMode=yes \
  -o ConnectTimeout=10 -T git@github.com 2>&1; }

publish() {
  local site=$STATE/site today host i
  today=$(date +%F)
  host=$(hostname)
  if [ "$(cat "$STATE/published" 2>/dev/null)" = "$today" ] && [ "${FORCE:-}" != 1 ]; then
    echo "already published today ($today); FORCE=1 to publish again"
    return 0
  fi
  mkdir -p "$STATE"
  if [ ! -d "$site/.git" ]; then
    git clone -q --depth 1 "$SITE_URL" "$site" || return 1
  fi
  for i in 1 2 3; do
    # Start from the site's main every time: the page is regenerated, never merged.
    git -C "$site" fetch -q --depth 1 origin main && git -C "$site" reset -q --hard origin/main || return 1
    mkdir -p "$site/$(dirname $PAGE)"
    python3 "$ROOT/scripts/battery_report.py" "$LOG_DIR" -o "$site/$PAGE" || return 1
    # Refused if the site's .gitignore covers the page (website/.gitignore must keep !public/battery/).
    git -C "$site" add "$PAGE" || return 1
    if git -C "$site" diff --cached --quiet; then
      echo "report unchanged"
      break
    fi
    git -C "$site" -c user.name="$host battery log" -c user.email="$RUN_USER@$host" \
      commit -q -m "battery: chair battery report, $today ($host)" || return 1
    # A push that loses a race with another commit to main starts over from the new main.
    git -C "$site" push -q origin HEAD:main && break
    [ "$i" = 3 ] && return 1
  done
  echo "$today" >"$STATE/published"
  echo "published https://rammp-org.github.io/battery/ ($today)"
}

check() {
  local bad=0 greeting
  ok() { if eval "$2"; then echo "ok    $1"; else echo "FAIL  $1 -- fix: $3"; bad=1; fi; }
  ok "deploy key $KEY" "[ -f '$KEY' ]" "sudo $0 install"
  # shellcheck disable=SC2034 # read inside ok's eval
  greeting=$(key_greeting)
  ok "GitHub knows the key as $SITE_REPO's deploy key" "grep -q 'Hi $SITE_REPO!' <<<\"\$greeting\"" \
    "an org admin adds $KEY.pub to $SITE_REPO with write access (or no network: try again online)"
  ok "timer $UNIT.timer enabled and waiting" "systemctl is-active -q $UNIT.timer && systemctl is-enabled -q $UNIT.timer" \
    "sudo $0 install"
  ok "logs in $LOG_DIR" "[ -d '$LOG_DIR' ]" "$(dirname "$0")/battery_log.sh install"
  echo "info  last published: $(cat "$STATE/published" 2>/dev/null || echo never); last run: journalctl -u $UNIT"
  return $bad
}

install_() {
  if [ "$(id -u)" != 0 ] || [ -z "${SUDO_USER:-}" ]; then
    echo "run with sudo from the user that runs sheppy: the key and the job are theirs" >&2
    return 1
  fi
  if [ ! -f "$KEY" ]; then
    sudo -u "$RUN_USER" mkdir -p "$(dirname "$KEY")" &&
      sudo -u "$RUN_USER" ssh-keygen -q -t ed25519 -N "" -C "$(hostname) battery report" -f "$KEY" || return 1
  fi
  cat >/etc/systemd/system/$UNIT.service <<EOF
# Written by battery_publish.sh install (rammp-deployments config/hosts/jetson-agx-orin).
[Unit]
Description=Publish the chair battery report to rammp-org.github.io
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=$RUN_USER
Environment=LOG_DIR=$LOG_DIR
ExecStart=$SELF run
EOF
  cat >/etc/systemd/system/$UNIT.timer <<EOF
# Written by battery_publish.sh install (rammp-deployments config/hosts/jetson-agx-orin).
[Unit]
Description=Publish the chair battery report once a day, the first time this host is on and online

[Timer]
OnBootSec=10min
OnUnitActiveSec=1h

[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload
  systemctl enable --now $UNIT.timer
  echo
  echo "Deploy key for $SITE_REPO (an org admin adds it once, with write access):"
  echo "  gh repo deploy-key add $KEY.pub -R $SITE_REPO --allow-write -t '$(hostname) battery report'"
  echo "  or Settings > Deploy keys > Add deploy key, and paste:"
  echo "  $(cat "$KEY.pub")"
  echo
  check
}

undo() {
  systemctl disable --now $UNIT.timer 2>/dev/null
  rm -f /etc/systemd/system/$UNIT.service /etc/systemd/system/$UNIT.timer
  systemctl daemon-reload
  echo "removed $UNIT; left in place: $KEY and $LOG_DIR"
}

case "${1:-}" in
  install) install_ ;;
  check) check ;;
  run) publish ;;
  undo) undo ;;
  *) sed -n 2,13p "$0"; exit 2 ;;
esac
