# Automated verification (no sudo)

`run_isolated.sh` runs a check script against a **private CARLA server** inside
an unprivileged user + network namespace (`unshare -rn`). No sudo is needed,
and it does not interfere with an environment started by `1_up_environment.sh`:
the namespace has its own ports and interfaces.

```bash
tools/verify/run_isolated.sh tools/verify/check_camera_rig.py                                   # default hood rig
tools/verify/run_isolated.sh tools/verify/check_camera_rig.py --rig data/camera_rigs/tcp.json   # TCP's 3 cameras
```

Inside the namespace the script:

1. creates the AVTP topology `veth-s ↔ veth-s-sw ─ br0 ─ veth-r-sw ↔ veth-r`
   (raw AF_PACKET sockets work there without sudo) and a `vcan0` CAN bus;
2. starts CARLA headless on port 2000, in a nested user namespace mapped back
   to your user (CARLA refuses to run as uid 0);
3. runs the check with `--port 2000 --out <dir>`.

Each check prints `PASS`/`FAIL` lines and exits non-zero on failure. Evidence
(CARLA log, check output, `result.json`, one PNG per camera) goes to
`traffic_logs/verify_<timestamp>_<check>/`.

| Check | Verifies |
|---|---|
| `check_camera_rig.py` | Camera poses, resolution, fov and frame rate match the rig; every stream ID arrives on `veth-r` with no sequence gaps and no lost packets |
| `check_receiver.py` | Paced at 20 Hz real time (`--fast`: as fast as possible, a stress test). `AvtpReceiver` splits the streams: no loss, one `avtp_<camera>.ts` per camera that `ffprobe` decodes at the rig's resolution with every frame, and the decision engine gets each camera's data |
| `check_decoding.py` | The decision engine decodes every camera at its frame rate with no errors; each decoded frame matches CARLA's image of that camera (PSNR ≥ 20 dB) and is clearly not another camera's (≥ 8 dB margin). Saves `decoded_stitched.png` |
| `check_can_state.py` | Runs the real `CARLA_client_module.py --sync` headless: ~20 ticks per wall second (real time), THROTTLE sent on CAN moves the car, and SPEED/GNSS/IMU_COMPASS read back from CAN match CARLA's ground truth; SPEED arrives at its 50 ms cycle |
| `check_model_control.py` | Real client module plus the vehicle controls' `KeyboardSenderControl` and `DecisionEngine` (keys simulated): with the model OFF the car stays still; **Y** engages the `cruise` model, which drives the car to its target speed through THROTTLE frames on CAN; **S** disengages it and THROTTLE on CAN returns to 0 |
| `check_navigation.py` | Fetches the real map, locates the car only from GNSS on CAN (≤ 2 m), plans a ≥ 100 m route and moves the car along it: the target point stays ahead, every route command is announced in order and the route ends at the goal. Saves `route.png` |
| `check_route_map.py` | Route mini-map on the real map: plans a route, moves the car along it by GNSS, and checks that goal, target point and car are drawn where they are, without replanning, in < 5 ms per frame. Saves `route_map_*.png` |
| `check_tcp_drive.py` | **Closed loop with TCP** (needs `TCP_CODE_DIR`, `TCP_CKPT` and `CARLA_QUALITY=Epic`): real client module streaming the 3 TCP cameras; receiver, decoders, navigation, TCP and the keyboard controller in-process. After Y, TCP must run at ~20 Hz, stay engaged, drive ≥ 30 m in 60 s along the route (within about a lane) with no collision. Traffic lights are frozen green (`--keep-traffic-lights` to disable). Options `--goal <spawn index>` (must arrive and hand back control), `--tcp-profile <name>`, `--keep-traffic-lights`, `--traffic <n>` (approximate). Reports time standing still while braking, by reason (red light / vehicle ahead / nothing obvious) and by TCP branch. Saves `drive.csv`, `route.png`, `tcp_input_*.png` |
| `check_modules_startup.py` | Launches the real `CARLA_client_module.py` and `vehicle_controls_module.py` as separate processes with the `--tcp` configuration (or `--model cruise`, `--no-avtp`): both keep running, the model and navigation load, 3 `.ts` files are written, and SIGTERM shuts both down cleanly |

`compare_tcp_reference.sh <folder>` (not a namespace check) runs our TCP adapter and Bench2DriveZoo's original agent on the same inputs (the `decoded_*.png` saved by `check_decoding.py` with the TCP rig) and requires identical controls. The original agent needs Bench2Drive's leaderboard dependencies (`REFERENCE_PYTHON`, default the `b2d_tcp` conda env).

Notes:

- `CARLA_QUALITY=Epic` renders like Bench2Drive (needed by `check_tcp_drive.py`);
  the default is Low, like `1_up_environment.sh`.
- If another CARLA server is running, the script stops (the GPU has limited
  memory). Set `VERIFY_FORCE=1` to run anyway.
- The namespace gets one non-loopback IPv4 address (`10.254.0.1` on a spare
  veth); without it the CARLA client cannot resolve `127.0.0.1`.
- Driving checks start the client module with a fixed vehicle and move it to
  the start of a long straight road, so results do not depend on the random
  spawn point.
- Checks that need your screen or keyboard (ffplay and pygame windows, keys)
  are not covered here.
