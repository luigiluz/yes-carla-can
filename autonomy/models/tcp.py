"""
tcp.py — TCP (Bench2DriveZoo) as a yes-carla-can driving model
==============================================================

Adapter around the TCP model trained on Bench2Drive (``tcp_b2d.ckpt``). The
model code is NOT part of this repository: Bench2DriveZoo is licensed
CC BY-NC-ND 4.0, so it is imported from an external checkout
(``code_dir``, branch ``tcp/admlp``). This file is our own glue code and
reproduces, step by step, what ``team_code/tcp_b2d_agent.py`` does in
``tick()`` and ``run_step()``:

Inputs (from the decision engine's Observation)
  * cameras ``left``, ``front``, ``right`` (data/camera_rigs/tcp.json): each
    frame is resized to 1600x900, JPEG-compressed at quality 20 (as in
    training), cropped (front 200:1400, left :1400, right 200:), stitched
    left|front|right and resized to 900x256
  * speed (m/s) from CAN, divided by 12
  * route target point in the ego frame and the navigation command (one-hot)

Output: steer, throttle, brake from ``merge_ctrl_traj`` (average of the
control and trajectory branches, max of their brakes), then the same limits
as the agent: throttle <= 0.75, at most 0.05 above 1.5 m/s (1.0 m/s when
turning, i.e. the B2D agent drives slowly), any brake becomes full brake.

Config (``--model-config``):
  code_dir      Bench2DriveZoo checkout (default: $TCP_CODE_DIR)
  ckpt          tcp_b2d.ckpt            (default: $TCP_CKPT)
  planner_type  merge_ctrl_traj | only_ctrl | only_traj (default merge_ctrl_traj)
  device        cuda | cpu (default: cuda when available)
  tuning        profile name in data/models/tcp_profiles/ (e.g. "flow"), a JSON
                file path, or a dict of the keys below (default: "b2d")

Tuning (braking and speed; defaults = the Bench2Drive agent, see DEFAULT_TUNING):
  alpha                      weight of the trajectory branch in the merge (step)
  brake_merge                "max": either branch brakes (B2D) | "both": only when both
                             agree | "ctrl" | "traj": one branch decides (step)
  binary_brake               any brake > 0 becomes full brake and cuts throttle (limit_control)
  brake_speed, brake_ratio   TCP's trajectory branch brakes when its predicted speed
                             < brake_speed or speed > brake_ratio x predicted
                             (Bench2DriveZoo TCP/model.py control_pid, set on net.config)
  max_throttle               throttle limit of the merged control and of control_pid
  slow_speed                 above this speed (m/s) throttle <= throttle_above_slow_speed
  slow_speed_turning         same while turning (|steer| > turning_steer)
  throttle_below_slow_speed  throttle limit below that speed
  throttle_above_slow_speed  throttle limit above it (0.05: the car holds ~slow_speed)
  command_timeout            s; older commands are not used by the decision engine

The ResNet-34 backbone is built without its ImageNet weights: the checkpoint
contains every parameter and is loaded strictly, so no extra download is needed.

Self-check:  python -m autonomy.models.tcp --self-check
"""
from __future__ import annotations

import os
import sys
import time

import cv2
import numpy as np

from autonomy.interfaces import DriveCommand, DrivingModel, ModelSpec, Observation
from autonomy.registry import register

FULL_W, FULL_H = 1600, 900
STITCHED_H, STITCHED_W = 256, 900
JPEG_QUALITY = 20
IMAGENET_MEAN = (0.485, 0.456, 0.406)
IMAGENET_STD = (0.229, 0.224, 0.225)
PLANNER_TYPES = ("merge_ctrl_traj", "only_ctrl", "only_traj")
BRAKE_MERGES = ("max", "both", "ctrl", "traj")
PROFILES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                            "data", "models", "tcp_profiles")

# The Bench2Drive TCP agent (team_code/tcp_b2d_agent.py run_step) and TCP/config.py
DEFAULT_TUNING = {
    "alpha": 0.5,
    "brake_merge": "max",
    "binary_brake": True,
    "brake_speed": 0.4,
    "brake_ratio": 1.1,
    "max_throttle": 0.75,
    "slow_speed": 1.5,
    "slow_speed_turning": 1.0,
    "turning_steer": 0.07,
    "throttle_below_slow_speed": 0.5,
    "throttle_above_slow_speed": 0.05,
    "command_timeout": 0.2,
}


def load_tuning(tuning=None) -> tuple[str, dict]:
    """(name, tuning) from a profile name, a JSON file path or a dict, over DEFAULT_TUNING."""
    import json

    name, values = "b2d", {}
    if isinstance(tuning, dict):
        name, values = "custom", dict(tuning)
    elif tuning:
        path = tuning if os.path.isfile(tuning) else os.path.join(PROFILES_DIR, f"{tuning}.json")
        if not os.path.isfile(path):
            available = sorted(f[:-5] for f in os.listdir(PROFILES_DIR) if f.endswith(".json"))
            raise FileNotFoundError(f"TCP tuning '{tuning}' not found: give a file or one of the profiles {available}")
        name = os.path.splitext(os.path.basename(path))[0]
        with open(path) as f:
            values = json.load(f)
    values = {k: v for k, v in values.items() if not k.startswith("_")}      # "_comment" keys
    unknown = set(values) - set(DEFAULT_TUNING)
    if unknown:
        raise ValueError(f"unknown TCP tuning key(s) {sorted(unknown)}; valid: {sorted(DEFAULT_TUNING)}")
    merged = {**DEFAULT_TUNING, **values}
    if merged["brake_merge"] not in BRAKE_MERGES:
        raise ValueError(f"brake_merge must be one of {BRAKE_MERGES}")
    return name, merged


def preprocess_cameras(left: np.ndarray, front: np.ndarray, right: np.ndarray) -> np.ndarray:
    """RGB frames of the 3 front cameras -> stitched 256x900 RGB uint8 image (TCP's ``rgb``)."""
    import torch

    def prepare(img):
        if img.shape[:2] != (FULL_H, FULL_W):
            img = cv2.resize(img, (FULL_W, FULL_H))            # cam-scale < 1: back to 1600x900
        _, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
        return cv2.imdecode(buf, cv2.IMREAD_COLOR)

    front, left, right = prepare(front), prepare(left), prepare(right)
    rgb = np.concatenate((left[:, :1400], front[:, 200:1400], right[:, 200:]), axis=1)
    t = torch.from_numpy(rgb).permute(2, 0, 1).unsqueeze(0).float()
    t = torch.nn.functional.interpolate(t, size=(STITCHED_H, STITCHED_W), mode="bilinear", align_corners=False)
    return t.squeeze(0).permute(1, 2, 0).byte().numpy()


def command_one_hot(command: int) -> list[int]:
    """RoadOption value -> TCP's 6-way one-hot (VOID counts as LANEFOLLOW)."""
    if command < 0:
        command = 4
    one_hot = [0] * 6
    one_hot[command - 1] = 1
    return one_hot


def limit_control(steer, throttle, brake, speed, tuning=DEFAULT_TUNING):
    """The agent's final limits (slow driving, binary brake)."""
    t = tuning
    speed_threshold = t["slow_speed_turning"] if abs(steer) > t["turning_steer"] else t["slow_speed"]
    max_throttle = t["throttle_above_slow_speed"] if speed > speed_threshold else t["throttle_below_slow_speed"]
    throttle = float(np.clip(throttle, 0.0, max_throttle))
    if t["binary_brake"] and brake > 0:
        brake = 1.0
    if brake > 0.5:
        throttle = 0.0
    return float(steer), throttle, float(brake)


def merge_brake(brake_ctrl, brake_traj, mode="max"):
    """Brake of the merged control: either branch (B2D), both, or one branch."""
    ctrl, traj = float(np.clip(brake_ctrl, 0, 1)), float(np.clip(brake_traj, 0, 1))
    if mode == "both":
        return min(ctrl, traj)
    if mode == "ctrl":
        return ctrl
    if mode == "traj":
        return traj
    return max(ctrl, traj)


def _load_tcp(code_dir: str, ckpt_path: str, device: str):
    """Import TCP from ``code_dir`` and load the checkpoint strictly."""
    import torch

    if not code_dir:
        raise FileNotFoundError(
            "TCP_CODE_DIR is not set (and no code_dir in --model-config): export TCP_CODE_DIR="
            "/path/to/Bench2DriveZoo, or start with ./1_up_environment.sh --tcp (see autonomy/README.md)")
    if not os.path.isfile(os.path.join(code_dir, "TCP", "model.py")):
        raise FileNotFoundError(
            f"TCP code not found in '{code_dir}': clone Bench2DriveZoo with "
            f"'git clone -b tcp/admlp https://github.com/Thinklab-SJTU/Bench2DriveZoo.git' "
            f"and set TCP_CODE_DIR (see autonomy/README.md)")
    if not os.path.isfile(ckpt_path):
        raise FileNotFoundError(
            f"TCP checkpoint not found: '{ckpt_path}': download tcp_b2d.ckpt from "
            f"https://huggingface.co/rethinklab/Bench2DriveZoo and set TCP_CKPT (see autonomy/README.md)")
    if code_dir not in sys.path:
        sys.path.insert(0, code_dir)
    import TCP.model as tcp_model
    from TCP.config import GlobalConfig

    original_resnet34 = tcp_model.resnet34
    tcp_model.resnet34 = lambda pretrained=False, **kw: original_resnet34(pretrained=False, **kw)
    try:
        config = GlobalConfig()
        net = tcp_model.TCP(config)
    finally:
        tcp_model.resnet34 = original_resnet34

    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    state = {(k[len("model."):] if k.startswith("model.") else k): v for k, v in ckpt["state_dict"].items()}
    result = net.load_state_dict(state, strict=False)
    if result.missing_keys or result.unexpected_keys:
        raise RuntimeError(
            f"'{ckpt_path}' does not match the TCP model: {len(result.missing_keys)} missing, "
            f"{len(result.unexpected_keys)} unexpected parameters (is it tcp_b2d.ckpt?)")
    return net.to(device).eval(), config


class TCPModel(DrivingModel):
    name = "tcp"

    def __init__(self, code_dir: str | None = None, ckpt: str | None = None,
                 planner_type: str = "merge_ctrl_traj", device: str | None = None,
                 cameras: tuple = ("left", "front", "right"), tuning=None):
        import torch

        code_dir = code_dir or os.environ.get("TCP_CODE_DIR", "")
        code_dir = os.path.abspath(os.path.expanduser(code_dir)) if code_dir else ""
        ckpt = os.path.abspath(os.path.expanduser(ckpt or os.environ.get("TCP_CKPT", "")))
        if planner_type not in PLANNER_TYPES:
            raise ValueError(f"planner_type must be one of {PLANNER_TYPES}")
        self.planner_type = planner_type
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.cameras = tuple(cameras)
        self.profile, self.tuning = load_tuning(tuning)
        self.spec = ModelSpec(cameras=self.cameras, rate_hz=20.0, needs_ego=True, needs_route=True,
                              command_timeout=float(self.tuning["command_timeout"]))
        t0 = time.time()
        self.net, self.config = _load_tcp(code_dir, ckpt, self.device)
        # TCP's own trajectory controller (control_pid) reads these from its config
        for key in ("brake_speed", "brake_ratio", "max_throttle"):
            setattr(self.net.config, key, float(self.tuning[key]))
        self._mean = torch.tensor(IMAGENET_MEAN, device=self.device).view(1, 3, 1, 1)
        self._std = torch.tensor(IMAGENET_STD, device=self.device).view(1, 3, 1, 1)
        self._step = -1
        self.last = {}
        print(f"[TCP] loaded {os.path.basename(ckpt)} on {self.device} in {time.time() - t0:.1f} s "
              f"(planner {planner_type})")
        changed = {k: v for k, v in self.tuning.items() if DEFAULT_TUNING[k] != v}
        print(f"[TCP] profile {self.profile}: " +
              (", ".join(f"{k}={v}" for k, v in changed.items()) if changed else "Bench2Drive defaults"))

    def reset(self) -> None:
        self._step = -1      # the agent outputs a zero control on its first step

    def _to_tensor(self, rgb: np.ndarray):
        import torch
        t = torch.from_numpy(rgb).to(self.device).permute(2, 0, 1).unsqueeze(0).float() / 255.0
        return (t - self._mean) / self._std

    def step(self, obs: Observation) -> DriveCommand | None:
        import torch

        if obs.route is None or obs.ego.speed is None:
            return None
        self._step += 1
        left, front, right = (obs.cameras[c].image for c in self.cameras)
        rgb = preprocess_cameras(left, front, right)
        if self._step < self.config.seq_len:
            return DriveCommand(0.0, 0.0, 0.0)

        dev = self.device
        speed_ms = float(obs.ego.speed)
        command = int(obs.route.command)
        with torch.no_grad():
            gt_velocity = torch.tensor([speed_ms], dtype=torch.float32, device=dev)
            speed = torch.tensor([[speed_ms / 12.0]], dtype=torch.float32, device=dev)
            target_point = torch.tensor([list(obs.route.target_point)], dtype=torch.float32, device=dev)
            cmd = torch.tensor([command_one_hot(command)], dtype=torch.float32, device=dev)
            state = torch.cat([speed, target_point, cmd], 1)
            pred = self.net(self._to_tensor(rgb), state, target_point)
            steer_ctrl, throttle_ctrl, brake_ctrl, _ = self.net.process_action(pred, command, gt_velocity, target_point)
            steer_traj, throttle_traj, brake_traj, _ = self.net.control_pid(pred["pred_wp"], gt_velocity, target_point)

        t = self.tuning
        max_thr = t["max_throttle"]
        if self.planner_type == "only_traj":
            steer, throttle, brake = steer_traj, np.clip(throttle_traj, 0, max_thr), np.clip(brake_traj, 0, 1)
        elif self.planner_type == "only_ctrl":
            steer, throttle, brake = steer_ctrl, np.clip(throttle_ctrl, 0, max_thr), np.clip(brake_ctrl, 0, 1)
        else:
            alpha = t["alpha"]
            steer = alpha * steer_traj + (1 - alpha) * steer_ctrl
            throttle = np.clip(alpha * throttle_traj + (1 - alpha) * throttle_ctrl, 0, max_thr)
            brake = merge_brake(float(brake_ctrl), float(brake_traj), t["brake_merge"])
        steer = float(np.clip(steer, -1, 1))
        steer, throttle, brake = limit_control(steer, throttle, brake, speed_ms, t)
        self.last = {"steer_ctrl": float(steer_ctrl), "steer_traj": float(steer_traj),
                     "throttle_ctrl": float(throttle_ctrl), "throttle_traj": float(throttle_traj),
                     "brake_ctrl": float(brake_ctrl), "brake_traj": float(brake_traj)}
        return DriveCommand(throttle=throttle, steer=steer, brake=brake)

    def close(self) -> None:
        try:
            import torch
            del self.net
            if self.device.startswith("cuda"):
                torch.cuda.empty_cache()
        except Exception:
            pass


@register("tcp")
def _factory(config: dict) -> TCPModel:
    return TCPModel(**config)


def _self_check(argv=None) -> int:
    """Load the checkpoint and run a few inferences on synthetic inputs."""
    import argparse

    from autonomy.inputs.can_state import EgoState
    from autonomy.inputs.video import Frame
    from autonomy.interfaces import RouteInfo

    parser = argparse.ArgumentParser(description="TCP adapter self-check")
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--code-dir", default=None)
    parser.add_argument("--ckpt", default=None)
    parser.add_argument("--device", default=None)
    args = parser.parse_args(argv)

    model = TCPModel(code_dir=args.code_dir, ckpt=args.ckpt, device=args.device)
    rng = np.random.default_rng(0)
    frames = {c: Frame(image=rng.integers(0, 255, (450, 800, 3), dtype=np.uint8), timestamp=0.0, index=1)
              for c in model.cameras}
    obs = Observation(cameras=frames, ego=EgoState(lat=0, lon=0, compass=0, speed=0.0),
                      route=RouteInfo(target_point=(20.0, 0.0), command=4))
    model.reset()
    times = []
    for _ in range(6):
        t0 = time.time()
        cmd = model.step(obs)
        times.append(time.time() - t0)
    ok = cmd is not None and all(np.isfinite([cmd.throttle, cmd.steer, cmd.brake]))
    print(f"[TCP] self-check {'OK' if ok else 'FAILED'}: device {model.device}, "
          f"{1000 * float(np.median(times[1:])):.0f} ms per step, last command {cmd}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(_self_check())
