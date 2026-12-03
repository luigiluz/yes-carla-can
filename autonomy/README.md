# Driving models (decision engine)

The vehicle controls module contains a **decision engine** that can run a
driving model. The model sees only what the in-vehicle networks deliver, and
its output is sent on the CAN bus exactly like the keyboard's:

```
CARLA client (simulator side)                      vehicle_controls_module.py (the "brain")
 cameras ──AVTP (veth-s → br0 → veth-r)──────────► AvtpReceiver → StreamDecoder per camera ─┐
 GNSS / IMU / SPEED ──CAN (vcan0)────────────────► CanStateListener (ego state) ────────────┤
 road map ──(read-only CARLA client)─────────────► navigation (route) ──────────────────────┤
                                                    keyboard → driver control ───────────────┤
                                                                                              ▼
                                                         DecisionEngine.apply() → final control
 apply_control ◄── recv_msg() ◄──CAN (vcan0)───────── THROTTLE / STEER / BRAKE / … (same sender)
```

The CARLA client applies whatever arrives on CAN; it cannot tell whether a
frame came from the keyboard or from a model.

## Using a model

| Key / flag | Effect |
|---|---|
| `--model <name>` | Load a driving model (`cruise`, `tcp`) in the vehicle controls module |
| `--model-config <json>` | Its configuration (JSON object or file) |
| **Y** | Engage / disengage the model |
| **S / ↓** or **SPACE** | Driver takeover: braking disengages the model |

While the model is engaged it sets **throttle, steer and brake** (forward
gear). Lights, blinkers, doors and the hand brake stay with the keyboard. If
the model has no fresh command (older than 200 ms), or is still waiting for an
input (camera, ego state, route), the keyboard's control is sent. The vehicle
controls window shows the model's state, the last command, the route command
and the distance to the goal.

For models that need a route (TCP), the window also has a **route mini-map** on
the right (the whole map, north up): grey roads, the planned route in blue with
the points the model is given, the current target point in yellow, the goal in
red and the car in green (from GNSS and compass). It is drawn only in that
window, never in the simulator, so the cameras and the model's input are
unaffected.

### Choosing the route

| Action | Effect |
|---|---|
| **Left-click** on the mini-map | That point (snapped to the nearest lane) becomes the goal. Model off: the route is shown; model on: it re-routes at once |
| **Right-click** on the mini-map | Forget the chosen goal: random goals again |
| **Y** (engage) | A new route from where the car is now, to the chosen goal, or to a random goal ≥ 100 m away if none was chosen |
| Car > 15 m from the route | A new route to the **same** goal |
| Goal reached (< 5 m) | The model disengages ("goal reached") and the driver has control; click a new goal or press Y for a random one |

Route points the car has driven past are dropped even if it passed them more
than 4 m away (e.g. after a takeover or a lane drift), so the target the model
gets is never behind the car.

## Running TCP

[TCP](https://github.com/OpenDriveLab/TCP), as trained for
[Bench2Drive](https://github.com/Thinklab-SJTU/Bench2Drive) in
[Bench2DriveZoo](https://github.com/Thinklab-SJTU/Bench2DriveZoo), drives from
three front cameras, the speed, and a route target point plus command.

### 1. Downloads (once)

| What | Size | How |
|---|---|---|
| Bench2DriveZoo code, branch **`tcp/admlp`** | small | `git clone -b tcp/admlp https://github.com/Thinklab-SJTU/Bench2DriveZoo.git` |
| Checkpoint **`tcp_b2d.ckpt`** | 320 MB | `wget https://huggingface.co/rethinklab/Bench2DriveZoo/resolve/main/tcp_b2d.ckpt` |

Then point the scripts at them (e.g. in `~/.bashrc`):

```bash
export TCP_CODE_DIR=/path/to/Bench2DriveZoo     # the tcp/admlp checkout
export TCP_CKPT=/path/to/tcp_b2d.ckpt
```

Nothing else is downloaded: the ImageNet weights of TCP's ResNet-34 backbone
are not needed, because the checkpoint contains every parameter and is loaded
strictly (a wrong or incomplete checkpoint is an error, not a silent fallback
to random weights).

**Python:** nothing to install beyond the project's environment (`n4s_env`,
which has `torch` with CUDA and `opencv-python`). A CUDA GPU is strongly
recommended: one TCP step takes ~35 ms on an RTX 4070 Laptop GPU, and the
model must keep up with 20 Hz. CARLA at Epic quality and TCP share the GPU
memory (8 GB were enough in our tests).

Check the setup without starting CARLA:

```bash
PYTHONPATH=. python -m autonomy.models.tcp --self-check
# [TCP] loaded tcp_b2d.ckpt on cuda in 0.4 s (planner merge_ctrl_traj)
# [TCP] self-check OK: device cuda, 35 ms per step, ...
```

### 2. Run

```bash
./1_up_environment.sh --tcp
```

`--tcp` is the same as `--avtp --camera-rig data/camera_rigs/tcp.json --sync
--model tcp`, and starts CARLA at **Epic** quality. It checks `TCP_CODE_DIR` and
`TCP_CKPT` before starting anything.

1. Drive off with the keyboard if you like (vehicle controls window).
2. Optionally click a goal on the route mini-map. Press **Y**: TCP plans a
   route from the car's GNSS position (to your goal, or a random one) and starts
   driving; at the goal it hands control back (see *Choosing the route*).
3. Press **S** to take over; **Y** to give control back.

The ffplay window shows the front camera (`--video-stream left|right` to change).
The run folder (`traffic_logs/run_<timestamp>/`) contains `can.log` (TCP's
commands are the THROTTLE/STEER/BRAKE frames), `avtp.pcap` and
`avtp_front/left/right.ts`.

### What to expect

- **It drives slowly.** The Bench2Drive TCP agent limits the throttle to 0.05
  once the car is faster than 1.5 m/s (1.0 m/s while turning), so it cruises at
  about 1–2 m/s. The adapter keeps this behaviour to stay identical to the
  agent; see `limit_control` in `models/tcp.py`.
- **Rendering quality matters.** TCP was trained on images rendered at Epic
  quality. On the Low-quality render (the default of `1_up_environment.sh`
  without `--tcp`) it stays stopped. `--tcp` therefore uses Epic; override with
  `CARLA_QUALITY` only if you know why.
- **Traffic lights:** TCP was trained to stop at red lights, so expect it to
  wait at junctions (the automated check freezes all lights at green to
  measure route following; this behaviour itself was not verified here).
- Its driving is imperfect: it weaves slightly on straight roads and may drift
  about one lane wide after a turn.

### Tuning TCP: braking and speed (profiles)

The slow driving and most of the braking are not the network itself but the
Bench2Drive agent's rules around it, which the adapter reproduces. They are
configurable with a **profile** (`data/models/tcp_profiles/<name>.json`):

```bash
./1_up_environment.sh --tcp --tcp-profile flow       # or: TCP_PROFILE=flow
TCP_TUNING=/path/my_tuning.json ./1_up_environment.sh --tcp   # your own file
```

| Profile | Changes from `b2d` | Expected behaviour |
|---|---|---|
| `b2d` (default) | — | Identical to the Bench2Drive agent: ~1.5 m/s, brakes when either branch says so |
| `less-braking` | brake only when **both** branches agree, `brake_speed` 0.2, `command_timeout` 0.5 | Fewer stops, same speed |
| `faster` | cruise ~5 m/s (3 in turns), `command_timeout` 0.5 | Faster, braking as in b2d |
| `flow` | `less-braking` + `faster` | Smoother urban driving at ~5 m/s |
| `fast-flow` | `flow` at ~8 m/s (4 in turns) | Fastest; furthest from what TCP was evaluated at |

The vehicle controls log prints `[TCP] profile flow: …` and the status line
shows `model tcp [flow]`. To make your own, copy `b2d.json` (it lists every
key) and change values; unknown keys are an error.

| Key (default) | What it does | Where in the code |
|---|---|---|
| `brake_merge` (`"max"`) | How the two TCP branches' brakes are combined: `max` either brakes, `both` only when both agree, `ctrl` / `traj` one branch decides | `merge_brake()` called from `TCPModel.step()`, `models/tcp.py` |
| `binary_brake` (`true`) | Any brake > 0 becomes full brake and cuts the throttle | `limit_control()`, `models/tcp.py` |
| `brake_speed` (0.4) | Trajectory branch brakes when its predicted speed is below this (m/s) | Bench2DriveZoo `TCP/model.py` `control_pid` (brake line), set on `net.config` |
| `brake_ratio` (1.1) | ... or when the speed is above this × the predicted speed | same |
| `slow_speed` (1.5) | Above this speed (m/s) the throttle is limited to `throttle_above_slow_speed` | `limit_control()` |
| `slow_speed_turning` (1.0), `turning_steer` (0.07) | Same limit while turning (\|steer\| > `turning_steer`) | `limit_control()` |
| `throttle_above_slow_speed` (0.05) | Throttle above that speed: 0.05 means the car holds ~`slow_speed` | `limit_control()` |
| `throttle_below_slow_speed` (0.5) | Throttle limit below that speed (acceleration) | `limit_control()` |
| `max_throttle` (0.75) | Overall throttle limit (merged control and `control_pid`) | `TCPModel.step()`, `net.config` |
| `alpha` (0.5) | Weight of the trajectory branch vs the control branch in steer/throttle | `TCPModel.step()` |
| `command_timeout` (0.2) | Older TCP commands are not used: the driver's (idle) control is sent instead. 0.5 helps when TCP is slower than 20 Hz on your GPU | `DecisionEngine.apply()`, `decision_engine.py` |

Things to know when experimenting:

- The **control branch** picks one of 39 discrete actions; action 0 is full
  brake (`Discrete_Actions_DICT` at the top of Bench2DriveZoo `TCP/model.py`).
  With `brake_merge: "max"` that alone stops the car; with `"both"` the
  trajectory branch must agree.
- Removing the speed cap completely (`throttle_above_slow_speed: 0.75`) is not
  a profile on purpose: the control branch's actions have a constant throttle
  (0.7 / 0.3), so the car keeps accelerating. Raise `slow_speed` instead.
- `brake_merge: "both"` and higher speeds trade safety for flow: TCP may react
  later to red lights or cars that only one branch noticed, and it was trained
  and evaluated at the slow speeds of `b2d`.
- The defaults are verified identical to the original agent
  (`tools/verify/compare_tcp_reference.sh`).

### How the adapter works

`models/tcp.py` is our own code (MIT). It imports TCP's network from
`TCP_CODE_DIR` and reproduces `team_code/tcp_b2d_agent.py` (`tick` and
`run_step`): each camera frame (800×450 over AVTP) is resized to 1600×900,
JPEG-compressed at quality 20, cropped and stitched left|front|right, and
resized to 900×256; the state is speed/12, the target point in the car's frame
and the one-hot command; the control and trajectory branches are merged
(`merge_ctrl_traj`) and the agent's limits applied.

`tools/verify/compare_tcp_reference.sh` runs the adapter and the **original**
agent (in an environment with Bench2Drive's leaderboard dependencies, e.g.
`b2d_tcp`) on identical inputs; the controls agree to 1e-5.

### Licence

Bench2DriveZoo (TCP's code and `tcp_b2d.ckpt`) is licensed **CC BY-NC-ND 4.0**:
non-commercial use, no redistribution of modified versions. That is why it is
not part of this repository and is imported from your own checkout. This
repository (MIT) only contains the glue code.

## Inputs and their sources

| Input | Module | Source |
|---|---|---|
| Camera frames | `inputs/video.py` (`StreamDecoder`) | AVTP streams, one per camera of the rig (`data/camera_rigs/*.json`) |
| Ego state (GNSS, compass, speed, IMU) | `inputs/can_state.py` (`CanStateListener`) | CAN messages sent by the CARLA client |
| Road map | `navigation/map_source.py` | Fetched from CARLA (read-only, nothing else is taken from the simulator) |
| Route | `navigation/route_planner.py` | CARLA's `GlobalRoutePlanner` on that map, random goal ≥ 100 m away |
| Route input (target point, command) | `navigation/route_input.py` | Route + GNSS/compass, same rules as the Bench2Drive agents |
| Route mini-map (display only) | `navigation/route_map.py` | Route + ego state, drawn in the vehicle controls window |

## Adding a model

1. Create `autonomy/models/<name>.py` with a class implementing `DrivingModel`
   (`autonomy/interfaces.py`):
   - `spec = ModelSpec(cameras=(...), rate_hz=..., needs_ego=..., needs_route=...)`
     — the cameras must exist in the camera rig you run with;
   - `step(obs: Observation) -> DriveCommand | None` with `obs.cameras[name].image`
     (RGB numpy), `obs.ego` (`EgoState`) and `obs.route` (`RouteInfo`);
   - optionally `reset()` (called on every engage) and `close()`.
2. Register a factory with `@register("<name>")` and add the module to
   `_MODULES` in `autonomy/registry.py`.
3. Run it with `--model <name>` (plus `--avtp --camera-rig ...` if it needs cameras).

`models/cruise.py` is a minimal example (speed only); `models/tcp.py` uses every input.

## Verification

Automated checks (no sudo; private CARLA in a network namespace, see
[`tools/verify/README.md`](../tools/verify/README.md)):

```bash
PYTHONPATH=. python -m pytest tests/                                            # unit tests
tools/verify/run_isolated.sh tools/verify/check_model_control.py                # cruise model drives over CAN
tools/verify/run_isolated.sh tools/verify/check_navigation.py                   # map, route, route input
tools/verify/run_isolated.sh tools/verify/check_route_map.py                    # route mini-map on the real map
CARLA_QUALITY=Epic tools/verify/run_isolated.sh tools/verify/check_tcp_drive.py # TCP closed loop
tools/verify/compare_tcp_reference.sh traffic_logs/verify_<ts>_check_decoding   # adapter == original agent
```
