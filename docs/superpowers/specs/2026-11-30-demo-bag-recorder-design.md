# Demo bag recorder: force data (and everything) from every demo run

Issue: rammp-org/rammp-deployments#193. Date: 2026-11-30.

## Why

The momentum observer's default thresholds trip on normal demo motion (the microwave door pull), so the
nightly arm runs `contact_detection: "observe"`. To set real limits we need the observer's residual from
every task the arm does during the next two weeks of all-day demos, and we want enough of each demo to
replay it in RAMMS later. The demos run on the real system (UI + orchestrator), not the daily runner, so
recording is a manifest node, started by hand alongside the stack.

## Goals / non-goals

- Goal: every demo on snorlax leaves a bag with the residual, the active threshold profile, and enough
  action traffic to say which engine was running when.
- Goal: a second, heavier choice that also keeps camera data for RAMMS replay.
- Non-goal (this change): the daily offload (the user runs it), the labelling script, setting the thresholds,
  and adding the recorder to any profile (the user starts it by hand).
- Anti-goal: recording that slows the arm or the cameras, or fills the disk mid-demo unnoticed.

## Approaches

Considered: (A) two always-on recorders, state + compressed cameras; (B) cameras gated on active engine
actions (custom node); (C) force only now, cameras later. **Picked:** one node, two alternatives, plain
`ros2 bag record`, no custom code: `force` (small) and `everything` (heavy), picked when starting it.

## Measured on snorlax (2026-11-30)

- `/data` and `/home/snorlax` are the same 1 TB Samsung 990 PRO (~900 GB free). Write speed is not the
  limit; size is.
- Scene OAK raw: color 45 MB/s, depth 30 MB/s. Raw images are out (≈450 GB/h with the wrist).
- Scene OAK compressed: color JPEG 4.7 MB/s, depth PNG (`compressedDepth`) 6.0 MB/s.
- `/joint_states` ≈ 18 KB/s. The residual (7 joints, 50 Hz) is similar.
- Candidate images (`rammp-tools/foxglove:0.3.1`, `kinova-gen3-ros2:nightly`, `fridge:dev`) all ship
  `rosbag2_transport` and every rammp interface, but **not** `ffmpeg_image_transport_msgs`: H.264 topics
  can't be recorded with them.

## Design

**Arm.** Set `contact_debug_topic: true` on the nightly arm alternative → `/contact_monitor/residual`
(`sensor_msgs/JointState`, effort = r in N·m, 50 Hz; enough, since the observer at K = 25 rad/s is ≈4 Hz
wide). Read-only parameter: takes effect on arm restart. `/diagnostics` (Contact detection) already
carries the active `profile`, `thresholds_nm`, and `would_trips`, so profile switches mid-task (fridge)
are in the bag.

**Node `recorder`, `select: single`, two docker alternatives on one pinned image** (my call:
`rammp-tools/foxglove:0.3.1`, a tools image that's already pulled and has every interface package). Not
selected by any profile:

- `force`: `/contact_monitor/residual`, `/joint_states`, `/ee_state`, `/control_status`, `/stream_status`, `/diagnostics`,
  `/gripper_state`, `/setpoint/*`, `/tf`, `/tf_static`, `/rosout`, `/rammp_orchestrator/progress`, and
  every engine's `/<engine>/status` and `execute_action/_action/{status,feedback}`. ≈1–2 MB/s, ≈30–60 GB per 8 h day.
- `everything`: all topics, except image topics, plus `…/color/image_raw/compressed` (JPEG) and
  `…/depth/image_rect_raw/compressedDepth` (PNG) from both cameras. Every other image variant is excluded
  on purpose: subscribing to a transport makes the camera node encode it. ≈18 MB/s with both cameras,
  ≈500 GB per 8 h day. **Without the daily offload the disk fills in under two days.**
- Output: `/home/snorlax/rammp_bags/<alternative>/<YYYY-MM-DD_HHMMSS>/` (create once per host), split every 10 min, so
  an offload can copy closed splits and a crash loses at most the open one. Files owned by the deploy user.

**Task labels, after the fact.** The bag gives engine-level windows: each engine's action status and
feedback per goal id, and `/rammp_orchestrator/progress` (`phase` = `engine_id:phase`). The goal itself
(`engine_id`, `action_id`, `params_json`) is sent as a service request, which Humble can't record, and
the orchestrator (dev) neither publishes nor logs `action_id`. Action-level labels therefore need the
orchestrator to publish or log `action_id` per goal: a module change for its owner, a gap to raise, not
something to patch here. Until then, engine + time + `/rosout` is what we have.

## Left to the builder

- The exact `ros2 bag record` flags in Humble (topic regex vs. explicit list; `-a` with `-x` for `everything`).
- Running as the deploy user (`user:` in the inline container, if sheppy passes it through).
- Check camera-node CPU with `everything` on, since its compressed subscriptions start JPEG/PNG encoding.

## Measured after the build (snorlax, 2026-11-30, 60 s each, arm idle, no engines up)

- `force`: 0.14 MB/s; the bag closes cleanly (metadata.yaml) on SIGINT. Recorder ≈15% CPU.
- `everything`: 7.8 MB/s ≈ 225 GB per 8 h day; hidden `…/_action/status` topics are recorded. Camera
  CPU while it runs: scene 18% → 54%, wrist 22% → 37%.
- Gaps: the wrist publishes no JPEG transport, so `everything` has no wrist color; the image lacks
  `rammp_curobo_interfaces`, so the planner's action feedback is skipped. Both need a change outside
  this repo (a JPEG transport on the wrist node, or ffmpeg/curobo types in the recorder image).
- The residual itself appears only after the arm restarts with `contact_debug_topic: true`.
