# Seeed reComputer Robotics J5012

Host tuning for a Seeed Studio reComputer Robotics J5012 with GMSL: a Jetson AGX Orin 64GB module (L4T R36) on
Seeed's carrier. It runs the Kinova arm driver on one NIC and the OAK cameras on the other: flatbot's `snorlax`.
Everything here was measured on that Jetson on 2026-10-22 with the 1 kHz arm loop running under the full perception
load (rammp-deployments#120).

The arm NIC is one of the carrier's three Microchip LAN7430 ports (`lan743x`, `enp3s0`-`enp5s0`); the camera NIC is
the module's own `eno1` (`nvethernet`). The device tree still reports "NVIDIA Jetson AGX Orin Developer Kit"; the
carrier shows in `/etc/nv_boot_control.conf` (`recomputer-robo-agx-orin-j501x`).

```bash
sudo december_2026/config/hosts/jetson-agx-orin/tuning.sh install   # once per flash: persists and applies
december_2026/config/hosts/jetson-agx-orin/tuning.sh check           # any time: ok/FAIL per setting, with the fix
```

`install` copies the script to `/usr/local/sbin/rammp-host-tuning` and installs two triggers for `apply`:

- `rammp-host-tuning.service` runs at boot, once the arm NIC exists. It sets the multicast filter, which doesn't need
  the link up. The sysctl is in `/etc/sysctl.d` and needs neither.
- A NetworkManager dispatcher hook (`/etc/NetworkManager/dispatcher.d/60-rammp-host-tuning`) runs `apply` each time
  NetworkManager brings either NIC up. EEE and the camera IRQs can only be set on an open NIC, and every open resets
  them. At boot the NICs open after the unit has run, so the hook is what sets them. `nmcli con up` and
  `nmcli dev disconnect` don't close the NIC (snorlax, 2026-10-26), so they reset nothing; the hook runs anyway.

`apply` logs each step that fails and exits 1. The others still run. Its output is in
`journalctl -u rammp-host-tuning -u NetworkManager-dispatcher`. `undo` removes it all except the DDS buffer sysctl,
and EEE stays off until the next reboot: a live link refuses to turn it back on.
Default NICs follow flatbot's cabling (`config/robots/flatbot/network.yaml`); set `ARM_IF=` / `CAM_IF=` for another
robot.

| Setting                                                        | Why                                                                                                                                                                                                                                                                                                                                                             | Measured                                                                                                                                                                                                                 |
| -------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Drop IPv4 multicast leaving the arm NIC (tc clsact + flower)   | Cyclone DDS picks the arm NIC (`autodetermine`) and multicasts topic data on it. The NIC (lan743x) has one TX queue, so each camera frame delays the arm's packets. Local subscribers are unaffected. This drop is a backstop: the real fix is pinning Cyclone's interface.                                                                                     | 3.8 MB/s of DDS on the arm link: driver overruns ~0.05/s → ~14/s, 3–4 ms Kortex gaps. With the filter: 38 MB/s had no effect.                                                                                            |
| EEE off on the arm NIC                                         | Waking the link from low-power idle adds latency to every 1 kHz packet.                                                                                                                                                                                                                                                                                         | Kortex round trip p50 372 → 355 µs.                                                                                                                                                                                      |
| Camera NIC (`eno1`, nvethernet) queue IRQs vm0–vm4 → CPUs 4–8  | The arm NIC's interrupts are fixed on CPU0 (they come through the PCIe controller's MSI and can't be moved), and `eno1`'s default to CPU0 too.                                                                                                                                                                                                                  | Kortex round trip max 1.28 → 1.16 ms.                                                                                                                                                                                    |
| Threaded NAPI on the arm NIC, its threads on CPU 11 at FIFO 78 | The arm NIC's interrupts stay on CPU0, so its receive processing (softirq) ran there too, and under load in `ksoftirqd/0` at normal priority, behind everything else on CPU0. Threaded NAPI moves it into `napi/enp3s0-*` kthreads, pinned next to the RT loop (80) and Kortex's UDP receive thread (79). Tied to the driver's `--cpu 11` / `--rt-priority 80`. | 2026-10-26, 30 min, CPUs 0–10 ~90%, GPU ~64% (SAM3 bursts, RANSAC, cuRobo): max Kortex request gap 5.49 → 2.38 ms, reply max 4.4 → 1.28 ms; overruns 51 → 42 (kinova-gen3-ros2#62).                                      |
| `net.core.rmem_max` 32 MiB                                     | Cyclone asks for larger socket receive buffers than the stock 208 KiB cap allows. The kernel silently caps the request, Cyclone logs nothing, and DDS drops images. `rmem_default` stays stock: raising it changes every socket on the host, the arm driver's included, and DDS doesn't need it.                                                                | 2026-10-27, full flatbot stack, 5 min per setting: stock cap → 1.4% of UDP datagrams dropped (boxer 10.2k, RF-DETR 2.9k), cameras 12.3–13.8 Hz instead of 15. 32 MiB cap → 0 drops, with `rmem_default` 16 MiB or stock. |
| Checked only: `isolcpus=11 rcu_nocbs=11`, MAXN                 | The arm driver's RT loop runs on CPU 11 (`--cpu 11`). Edit `/boot/extlinux/extlinux.conf` by hand.                                                                                                                                                                                                                                                              | —                                                                                                                                                                                                                        |

Not set here, on purpose:

- **The whole arm driver on CPU 11:** worse. Missed deadlines rose ~6× and the host crashed 10 minutes in. The arm
  driver keeps only its loop and Kortex's receive thread there (kinova-gen3-ros2 `fix/kortex-rx-thread-rt`).
- **`kernel.sched_rt_runtime_us`:** this kernel ships `-1` (RT throttling off), so a stuck FIFO thread can starve
  its CPU. The kernel default `950000` is safer; it hasn't been tested with the arm loop yet.
- **Separating arm traffic from other traffic on the arm NIC:** lan743x has fixed-off ntuple filters and receive
  hashing (everything lands in RX queue 0), so the NAPI thread above processes every packet on the arm link. On
  flatbot that now includes the wrist camera, cabled through the arm's Vision Puck (~70 Mbit/s on `enp3s0`, from
  2026-11-17), so its packets land on CPU 11 too. The arm timing above was measured before that, with only Kortex
  on the link: re-measure it with the wrist camera streaming before relying on this setting.
- **Arm traffic priority on the Jetson:** this kernel has no `prio`/`htb` qdiscs and no DSCP marking. The only lever
  is `SO_PRIORITY` on the Kortex socket, in the driver.

## Time server for the MIB

The MIB (RAMMP-mib-fw) stamps `/odom` and `/tf` from its own clock, which counts from boot until something sets it.
Its SNTP client syncs that clock to this host every 15 s, finding it by name (`snorlax.local`, over mDNS): the MIB is
the DHCP server on the sensor network (`eno1`, 192.168.4.0/24), so this host's address there can change.
`time_server.sh` makes this host answer:

```bash
sudo december_2026/config/hosts/jetson-agx-orin/time_server.sh install   # once per flash
december_2026/config/hosts/jetson-agx-orin/time_server.sh check           # any time: ok/FAIL per piece, with the fix
```

- chrony replaces systemd-timesyncd, which can sync this host's clock but can't serve time.
- `/etc/chrony/conf.d/rammp-mib.conf` allows the MIB's network and sets `local stratum 10`, so chrony serves the MIB
  with or without internet. ROS stamps need the MIB to agree with this host, not with UTC. If internet drops after
  a sync, chrony keeps serving that sync's time. If this host booted offline and has never synced, it serves its
  own clock at stratum 10. The PMIC RTC sets that clock at boot.
- The same file caps chrony's slew rate at 500 ppm (`maxslewrate`; chrony's default is 83333). Linux applies a slew to
  `CLOCK_MONOTONIC`'s rate too, so at the default a large correction, e.g. after a reconnect, would run the arm
  driver's 1 kHz loop up to 8% off. 500 ppm is the kernel PLL's cap under timesyncd.
- chrony still steps the clock if it's off by more than 1 s in its first three updates after starting
  (`makestep 1 3`): in practice, the first upstream sync after an offline boot. A step moves `CLOCK_REALTIME` only, so
  ROS stamps and TF jump, and the MIB follows within 15 s. `install` restarts chrony only when the drop-in changes, so
  a re-run doesn't reopen that window.
- `check` also covers what `snorlax.local` needs: avahi-daemon running, and the name it announces. That's the hostname
  unless avahi lost a name conflict and renamed itself (`snorlax-2.local`). Another robot's Jetson needs `NTP_NAME=`
  here and `ntp_server` changed in the firmware's `MIBconfig.hpp`.

To see the MIB syncing: `sudo chronyc clients` lists 192.168.4.1, with an NTP count that grows every 15 s, and the
MIB logs `System clock synced to snorlax.local` once, at its first sync.

## Battery log

The MIB publishes the chair battery's voltage on `/base/battery_state` (`sensor_msgs/BatteryState`, 2 Hz, while the
chair is on; RAMMP-mib-fw#91). Two pieces on this host keep it, outside sheppy, so they run whether or not a stack is
up:

```bash
december_2026/config/hosts/jetson-agx-orin/battery_log.sh install        # once per robot set, and after a pull that touches it
sudo december_2026/config/hosts/jetson-agx-orin/battery_publish.sh install
december_2026/config/hosts/jetson-agx-orin/battery_log.sh check          # any time: ok/FAIL per piece, with the fix
december_2026/config/hosts/jetson-agx-orin/battery_publish.sh check
```

- `battery_log.sh` starts the `rammp-battery-log` container (`--restart unless-stopped`) on the recorder node's image
  and DDS config. It runs `scripts/battery_logger.py`, which appends every sample to
  `/home/snorlax/rammp_bags/battery/<YYYY-MM-DD>.csv`, one file per calendar day in this host's time zone. Columns:
  `time_local` (ISO 8601, with the UTC offset), `unix_s`, `mib_stamp_s` (the MIB's clock, synced to this host by the
  time server above) and `voltage_v`. Each line is flushed, and the file fsynced every 5 s, because switching the chair
  off can take this host down with it. About 12 MB per day of chair-on time. `check` also says when the last sample
  arrived; none for a while just means the MIB is off.
- `battery_publish.sh` turns the logs into `scripts/battery_report.py`'s page and pushes it to rammp-org.github.io's
  `main` as `website/public/battery/index.html`: <https://rammp-org.github.io/battery/>. A systemd timer tries 10 min
  after boot and then hourly, and stops for the day after the first push that goes through, so the page is updated
  once a day, the first time the chair's Jetson is on and online. `run` publishes now (`FORCE=1` to publish again the
  same day).
- `install` makes an SSH key for the push (`~/.ssh/rammp_battery_publish_ed25519`) and prints its public half. An org
  admin adds it once to rammp-org.github.io as a deploy key with write access; it can push to that repo and nothing
  else. `check` asks GitHub whether the key is in place.
- The page is public: it shows each run's start and end time and the hours on per day.

To read the logs anywhere else, copy them off and point the report at them, any number of days and copies at once:

```bash
uv run scripts/battery_report.py ~/battery_logs/ -o battery.html --runs-csv runs.csv
```

A run is a stretch of samples no more than 120 s apart (the chair being on). The report gives the number of runs, mean,
median and longest run time, total on time, the mean voltage drop per hour, the lowest voltage, and each run's voltage
on its own chart.
