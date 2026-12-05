#!/bin/bash
# The touchscreen UI without the desktop: boot to a text console (no GNOME) and let X start from an SSH session, so
# sheppy's unreal_ui node (rammp_ui_bare_x) can run RammpUI's rammpui-x.sh. README.md next to this file has why.
#
#   sudo ./headless_ui.sh install   install the X and GStreamer packages, let any user start X, boot to multi-user.target
#        ./headless_ui.sh check     report each piece; exit 1 if any is off
#   sudo ./headless_ui.sh undo      boot to the desktop again, and X back to console users only
#
# install and undo change the boot target only: reboot, or `sudo systemctl stop gdm` / `start gdm`, to switch now.
set -uo pipefail
WRAPPER=/etc/X11/Xwrapper.config
PACKAGES="xinit xserver-xorg-legacy x11-xserver-utils xinput"
# GStreamer WebRTC (webrtcbin, ICE via libnice) with its Python bindings, and X capture: to stream the UI off the robot.
PACKAGES+=" python3-gi gir1.2-gst-plugins-bad-1.0 gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-nice"
PACKAGES+=" gstreamer1.0-x"

# A key=value line of Xwrapper.config.
wrapper_has() { grep -qx "$1" "$WRAPPER" 2>/dev/null; }

check() {
  local bad=0
  ok() { if eval "$2"; then echo "ok    $1"; else echo "FAIL  $1 -- fix: $3"; bad=1; fi; }
  ok "packages installed: $PACKAGES" "dpkg -s $PACKAGES >/dev/null 2>&1" "sudo $0 install"
  ok "any user can start X, as root (Xwrapper.config)" \
    "wrapper_has allowed_users=anybody && wrapper_has needs_root_rights=yes" "sudo $0 install"
  ok "boots to a text console (multi-user.target)" "[ \"\$(systemctl get-default)\" = multi-user.target ]" \
    "sudo $0 install"
  ok "the desktop is not running now (else rammpui-x.sh refuses to start)" "! systemctl is-active -q gdm" \
    "reboot, or sudo systemctl stop gdm"
  return $bad
}

install_() {
  if ! dpkg -s $PACKAGES >/dev/null 2>&1; then
    { apt-get update && apt-get install -y $PACKAGES; } || { echo "FAIL  installing $PACKAGES" >&2; return 1; }
  fi
  # Started from SSH, X has no console to its name, so the wrapper must allow any user, and run it as root to open
  # the GPU and input devices.
  printf 'allowed_users=anybody\nneeds_root_rights=yes\n' >"$WRAPPER"
  systemctl set-default multi-user.target
  check
}

undo() {
  # The package's defaults.
  printf 'allowed_users=console\nneeds_root_rights=auto\n' >"$WRAPPER"
  systemctl set-default graphical.target
  echo "left in place: $PACKAGES"
}

case "${1:-}" in
  install) install_ ;;
  check) check ;;
  undo) undo ;;
  *) sed -n 2,9p "$0"; exit 2 ;;
esac
