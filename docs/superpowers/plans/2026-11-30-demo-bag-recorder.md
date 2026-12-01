# Demo bag recorder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record the momentum observer's residual (and optionally everything else) from every demo on snorlax, via a hand-started manifest node.

**Architecture:** Turn on the arm driver's existing residual topic, and add one `recorder` node to
`december_2026/sheppy-manifest.yaml` with two docker alternatives (`force`, `everything`) that run plain
`ros2 bag record` in an existing image. No custom code; no profile selects it.

**Tech Stack:** sheppy manifest YAML, ROS 2 Humble rosbag2 (sqlite3), pytest + pyyaml.

**Spec:** `docs/superpowers/specs/2026-11-30-demo-bag-recorder-design.md`

## Global Constraints

- Branch is based on `origin/dev`; PR targets `dev`.
- Image for both alternatives: `ghcr.io/rammp-org/rammp-tools/foxglove:0.3.1` (has rosbag2_transport and every rammp interface; no ffmpeg packet type).
- Bags land on the host at `/home/snorlax/rammp_bags/<force|everything>/<YYYY-MM-DD_HHMMSS>/`, split every 600 s.
- No profile under `december_2026/profiles/` selects `recorder`.
- Never record raw images (`…/image_raw`, `…/image_rect_raw`) or transports nobody asked for: subscribing makes the camera node encode them.
- Tests: `uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests -q`; manifest check: `python3 scripts/validate_manifest.py` with sheppy's interpreter (CI installs sheppy@dev).

## Review Focus

- Recorder started before `/home/snorlax/rammp_bags` exists: docker creates it root-owned and the 1000:1000 recorder can't write. Expect the node comment to say "once per host: mkdir -p", and Task 3 to confirm the failure is loud, not silent.
- Stop via sheppy (SIGINT): the bag must close with a `metadata.yaml`. Verified in Task 3 by `ros2 bag info` on a stopped bag.
- Hidden action topics (`…/_action/status`) silently dropped without `--include-hidden-topics`. Pinned by the Task 2 test asserting the flag, and by Task 3's `ros2 bag info`.
- A regex the Python test accepts but rosbag2's std::regex reads differently. Task 3 checks the live topic list in the recorded bag against the test's expected topics.
- `everything` quietly picking up some other large topic (e.g. an overlay image). Task 3 lists per-topic message counts and total size after 60 s.

______________________________________________________________________

### Task 1: The arm publishes the observer residual

**Files:**

- Modify: `december_2026/sheppy-manifest.yaml` (the `kinova_gen3_driver_nightly` alternative of node `arm`, params at ~line 559, publishes at ~line 567)
- Test: `tests/test_manifest.py`

**Interfaces:**

- Produces: topic `/contact_monitor/residual` (`sensor_msgs/JointState`, effort = r in N·m, 50 Hz) in that alternative's `publishes`.

- [ ] **Step 1: Write the failing test**

```python
def _alternative(node_name: str, alt_id: str) -> dict:
    data = yaml.safe_load(MANIFEST.read_text())
    (node,) = [n for n in data["nodes"] if n["name"] == node_name]
    (alt,) = [a for a in node["alternatives"] if a["id"] == alt_id]
    return alt


def test_nightly_arm_publishes_the_contact_residual():
    arm = _alternative("arm", "kinova_gen3_driver_nightly")
    assert arm["params"]["contact_debug_topic"] is True
    assert arm["params"]["contact_detection"] == "observe"
    assert "/contact_monitor/residual" in arm["publishes"]
```

- [ ] **Step 2: Run it; expect FAIL** (`KeyError: 'contact_debug_topic'`)

Run: `uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_manifest.py -q`

- [ ] **Step 3: Edit the manifest.** Add `contact_debug_topic: true` under `contact_detection`, with a comment: why (issue #193: the residual from every demo, to set real thresholds), that it's read-only (arm restart), and the topic/type/rate. Add `/contact_monitor/residual` to `publishes`. Change the existing comment's "the daily demo runs every kitchen task on this arm" to "the demos run every kitchen task on this arm".

- [ ] **Step 4: Run tests and the validator; expect PASS**

Run: `uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests -q` and `$(head -1 ~/.local/bin/sheppy | cut -c3-) scripts/validate_manifest.py` (or install sheppy@dev as CI does).

- [ ] **Step 5: Commit** — `git commit -m "arm (nightly): publish the contact observer's residual (#193)"`

### Task 2: The `recorder` node

**Files:**

- Modify: `december_2026/sheppy-manifest.yaml` (new node after `foxglove`, ~line 420)
- Test: `tests/test_manifest.py`

**Interfaces:**

- Consumes: `_alternative(node_name, alt_id) -> dict` from Task 1.
- Produces: node `recorder`, `select: single`, alternatives `force` and `everything`, both `kind: docker`.

Node shape (both alternatives): container copied from `foxglove_bridge_docker` (image, `network_mode: host`,
`ipc: host`, the robot cyclonedds volume, `CYCLONEDDS_URI`, `ROS_DOMAIN_ID: "0"`) plus
`user: "1000:1000"`, `stop_signal: SIGINT`, volume `/home/snorlax/rammp_bags:/bags`, `publishes: []`,
`subscribes: []`, and no mock (comment why, like foxglove's). The command is
`["bash", "-c", "exec ros2 bag record -o /bags/<alt>/$(date +%F_%H%M%S) --max-bag-duration 600 --include-hidden-topics <selection>"]`, where `<selection>` is:

- `force`: `-e '<FORCE_RE>'` with
  `^/(contact_monitor/residual|joint_states|ee_state|control_status|stream_status|diagnostics|gripper_state|setpoint/[a-z_]+|tf|tf_static|rosout|rammp_orchestrator/progress|[a-z_]+/status|[a-z_]+/execute_action/_action/(status|feedback))$`
- `everything`: `-a -x '<EXCLUDE_RE>'` with
  `.*/(image_raw|image_rect_raw)(/(theora|ffmpeg))?$|.*/color/image_raw/compressedDepth$|.*/depth/image_rect_raw/compressed$|^/engine_overlay/.*|^/perception/scene_segmenter/overlay/.*`

The node's comment block carries: what each alternative records and its measured cost (force ≈1–2 MB/s;
everything ≈18 MB/s ≈ 500 GB per 8 h day, offload daily), "once per host: mkdir -p /home/snorlax/rammp_bags",
started by hand (no profile selects it), and that H.264 isn't recordable with this image.

- [ ] **Step 1: Write the failing tests**

```python
FORCE_TOPICS = [
    "/contact_monitor/residual", "/joint_states", "/ee_state", "/control_status", "/stream_status",
    "/diagnostics", "/gripper_state", "/setpoint/joint_position", "/tf", "/tf_static", "/rosout",
    "/rammp_orchestrator/progress", "/fridge/status", "/fridge/execute_action/_action/status",
    "/microwave_place/execute_action/_action/feedback",
]
IMAGES_KEPT = [
    "/scene_camera/color/image_raw/compressed", "/wrist_camera/color/image_raw/compressed",
    "/scene_camera/depth/image_rect_raw/compressedDepth", "/wrist_camera/depth/image_rect_raw/compressedDepth",
]
IMAGES_DROPPED = [
    "/scene_camera/color/image_raw", "/scene_camera/depth/image_rect_raw",
    "/wrist_camera/color/image_raw/ffmpeg", "/scene_camera/depth/image_rect_raw/theora",
    "/scene_camera/color/image_raw/compressedDepth", "/wrist_camera/depth/image_rect_raw/compressed",
    "/engine_overlay/image_raw", "/perception/scene_segmenter/overlay/compressed",
]


def _recorder_regex(alt_id: str, flag: str) -> re.Pattern:
    cmd = _alternative("recorder", alt_id)["container"]["command"][-1]
    return re.compile(re.search(rf"{flag} '([^']+)'", cmd).group(1))


def test_recorder_alternatives_differ_only_in_command():
    force, everything = (_alternative("recorder", a)["container"] for a in ("force", "everything"))
    assert {k: v for k, v in force.items() if k != "command"} == {
        k: v for k, v in everything.items() if k != "command"}
    assert force["user"] == "1000:1000" and force["stop_signal"] == "SIGINT"
    assert "/home/snorlax/rammp_bags:/bags" in force["volumes"]
    for alt_id, c in (("force", force), ("everything", everything)):
        assert f"-o /bags/{alt_id}/" in c["command"][-1]
        assert "--max-bag-duration 600" in c["command"][-1]
        assert "--include-hidden-topics" in c["command"][-1]


def test_no_profile_selects_the_recorder():
    for p in (MANIFEST.parent / "profiles").glob("*.yaml"):
        assert "recorder" not in yaml.safe_load(p.read_text()).get("selections", {}), p.name


def test_force_records_force_topics_and_no_images():
    rx = _recorder_regex("force", "-e")
    assert [t for t in FORCE_TOPICS if not rx.search(t)] == []
    assert [t for t in IMAGES_KEPT + IMAGES_DROPPED if rx.search(t)] == []


def test_everything_keeps_only_compressed_color_and_png_depth():
    exclude = _recorder_regex("everything", "-x")
    assert [t for t in IMAGES_KEPT + FORCE_TOPICS if exclude.search(t)] == []
    assert [t for t in IMAGES_DROPPED if not exclude.search(t)] == []
```

(`import re` at the top of the file.)

- [ ] **Step 2: Run them; expect FAIL** (no `recorder` node: `ValueError: not enough values to unpack`)

Run: `uv run --with pytest==8.3.4 --with pyyaml==6.0.2 pytest tests/test_manifest.py -q`

- [ ] **Step 3: Add the node** as specified above.

- [ ] **Step 4: Run tests and the validator; expect PASS** (same commands as Task 1 Step 4)

- [ ] **Step 5: Commit** — `git commit -m "recorder: hand-started bag recorder, force and everything (#193)"`

### Task 3: Verify on snorlax (no arm motion, no checkout changes)

Snorlax's `~/rammp-deployments` has local edits: never `hil sync` it. Run the recorder with `docker run`,
using exactly the container settings from Task 2, while the stack is up. Don't restart the arm: the residual
topic only appears after the user restarts it, so for now `force` is verified on the other topics.

- [ ] **Step 1:** `mkdir -p /home/snorlax/rammp_bags` on snorlax.
- [ ] **Step 2:** Run `force` for 60 s, stop it with `docker kill -s INT`, and run `ros2 bag info` on the result. Expect: a `metadata.yaml`; topics include `/joint_states`, `/diagnostics`, `/tf`, `/rosout` and any engine's `…/_action/status` that's up; no image topics; size about 60–120 MB/min or less.
- [ ] **Step 3:** Same for `everything`. Expect: the 4 kept image topics only (those that are published), no raw or overlay images; record the total MB/s and the 5 biggest topics. Watch `docker stats` on the camera containers during the run, and report their CPU against an idle baseline.
- [ ] **Step 4:** Delete the test bags from snorlax and post the numbers on the PR.

### Task 4: Retire the daily report

- [ ] **Step 1:** Disable the Orca automation `daily-demo-report` on muk (the user approved, 2026-11-30). Leave `~/daily` and snorlax's `~/daily` in place.
- [ ] **Step 2:** Confirm with the `orca` CLI that it shows as disabled.
