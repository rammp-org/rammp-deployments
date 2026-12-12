# gen_1_5

The Gen1.5 wheelchair: a Kinova Gen3 with a Robotiq 2F-85 on the 30° adapter plate
(`mount.yaml`), the sensor puck at the wrist, run from `snorlax` as
[flatbot](../flatbot/README.md) is. Profiles: `gen_1_5` (the chair in every planner world),
`gen_1_5_empty_world` (the arm alone) and `gen_1_5_full` (`gen_1_5` plus the touchscreen UI,
UI bridge, orchestrator and arm control panel). `0_december_2026_demo_launch` runs the
demo: `gen_1_5_full` with every node but the engines and the UI pinned.

## Shared with flatbot

The host, the arm and the cameras are flatbot's, so these are symlinks to flatbot's files:
`cyclonedds.xml`, `network.yaml`, `arm.yaml`, `oak_d.yaml`. Cabling, applying them after a
reflash, and switching the wrist camera are in [flatbot's README](../flatbot/README.md).
Files the containers read through `config/robots/current` (`curobo/`, `transforms/`) are
copies: a link out of this directory does not resolve inside them.

## Its own

- `curobo/`: the planner config. The chair is a 3D scan of the Gen1.5
  (`wheelchair-clean-mm.stl`, 2026-11-17) boxed by this repo's `scripts/scan_to_boxes.py`
  into the seat layer: one box under the seat, one for the backrest, 12 for the rest
  (armrests, joystick, front casters). The occupant is flatbot's tape-measured profile with
  the legs cut to our user's, 7 in beyond the cushion's front, and the thighs and legs
  narrowed to our user's 14 in knees, taken as centred (the torso and hips stay 19 in). `mebot_layers.yaml` is the
  input; regenerate the layers from a RAMMP-CuRobo checkout:

  ```bash
  make layers DATA=<this directory>/curobo/mebot_layers.yaml OUTDIR=<this directory>/curobo
  ```

  There is no Gen1.5 URDF, and the generator needs one: its inputs pin the Gen1.2 drive
  base at the Gen1.5's drive axle, which puts the floor on the scanned ground. Its
  `layer_mebot_platform.yaml` is written but not in `planner.yaml`; the under-seat box
  covers the base. `robot.yaml` and `arm_kinematics.json` equal flatbot's: the same arm,
  mount and puck.

- `transforms/`: `cameras.yaml` is calibrated on this chair (2026-11-18), both cameras. The scene
  camera's mount was re-fitted to the wrist camera on 2026-12-09 (still wrist views of vertical
  structure, through the arm), which takes back 2026-12-08's 4.7° yaw on `arm_mount -> scene_camera`.
  `world.yaml`'s `base_link -> arm_mount` is fitted to the scene camera's depth against the
  wheel odometry (2026-12-08), not measured; the fisheyes placed through the arm move with it.
  `ui.yaml` is a UI-only trim: `scene_camera_ui`, the scene camera at its pre-#300 pose, which
  RammpUI places the scene depth at. Delete it once the cameras are re-solved together.

## Not done yet

- The cushion and the footrests are not in the planner's chair.
- `base_link -> arm_mount`: separate it from `arm_mount -> scene_camera` (a bag with the arm in the
  scene camera's view), or measure it on the chair. With the scene camera fitted to the arm
  (2026-12-09), keeping 2026-12-08's odometry fit of the scene camera in `base_link` would turn
  `base_link -> arm_mount` about 8.4° in yaw; not done.
- A rest pose clear of the chair: flatbot's puts the arm's upper arm 100 mm into the
  arm-side armrest, so the planner refuses plans that start there.
