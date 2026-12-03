"""
compare_tcp_reference.py — Is our TCP adapter identical to Bench2DriveZoo's agent?

Feeds the SAME inputs to:

  * ours:      autonomy/models/tcp.py, run in the project env (n4s_env)
  * reference: the original team_code/tcp_b2d_agent.py (TCPAgent.run_step),
               run in an env with Bench2Drive's leaderboard deps (b2d_tcp)

and compares the controls step by step. Inputs: three camera images
(left/front/right PNGs, e.g. decoded_*.png saved by check_decoding.py) and a
scripted drive: the car moves east along a route that turns right, with
changing speed, so the route commands, target points and speed limits all
vary. Both sides start from a fresh model, so their PID states evolve alike.

    tools/verify/compare_tcp_reference.sh <dir with decoded_left/front/right.png>

(or run the two sides by hand with --side ours / --side reference).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys

import numpy as np

LAT_REF, LON_REF = 0.0, 0.0
LANEFOLLOW, RIGHT = 4, 2


def scripted_drive():
    """Route (world points + commands) and per-step ego (x, y, compass_deg, speed)."""
    route = [(0.0, 0.0, LANEFOLLOW), (50.0, 0.0, LANEFOLLOW), (95.0, 0.0, RIGHT),
             (105.0, 10.0, LANEFOLLOW), (105.0, 60.0, LANEFOLLOW)]
    speeds = [0.0, 0.0, 0.4, 0.9, 1.3, 1.7, 2.2, 1.2, 0.6, 0.0, 0.8, 1.6, 2.4, 3.0, 1.0, 0.5]
    steps = [(x, 0.0, 90.0, speeds[i % len(speeds)]) for i, x in enumerate(np.arange(0.0, 98.0, 3.5))]
    return route, steps


def world_to_gps(x, y):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from autonomy.navigation.geo import world_to_gps as w2g
    return w2g(x, y, LAT_REF, LON_REF)


def load_images(folder):
    from PIL import Image
    return {c: np.asarray(Image.open(os.path.join(folder, f"decoded_{c}.png")).convert("RGB"))
            for c in ("left", "front", "right")}


# ── ours ─────────────────────────────────────────────────────────────────────

def run_ours(args):
    from autonomy.inputs.can_state import EgoState
    from autonomy.inputs.video import Frame
    from autonomy.interfaces import Observation
    from autonomy.models.tcp import TCPModel
    from autonomy.navigation.route_input import RouteInput
    from autonomy.navigation.route_planner import Route

    images = load_images(args.images)
    route_pts, steps = scripted_drive()
    model = TCPModel(code_dir=args.code_dir, ckpt=args.ckpt)
    model.reset()
    ri = RouteInput(Route(points=route_pts, goal=route_pts[-1][:2], length=0.0), LAT_REF, LON_REF)
    frames = {c: Frame(image=img, timestamp=0.0, index=1) for c, img in images.items()}
    out = []
    for x, y, compass, speed in steps:
        lat, lon = world_to_gps(x, y)
        ego = EgoState(lat=lat, lon=lon, compass=compass, speed=speed)
        route = ri.update(ego)
        cmd = model.step(Observation(cameras=frames, ego=ego, route=route))
        out.append({"throttle": cmd.throttle, "steer": cmd.steer, "brake": cmd.brake,
                    "command": route.command, "target": list(route.target_point)})
    return out


# ── reference (original agent) ───────────────────────────────────────────────

def run_reference(args):
    import cv2
    from types import SimpleNamespace

    os.environ["IS_BENCH2DRIVE"] = "True"
    os.environ["PLANNER_TYPE"] = "merge_ctrl_traj"
    os.environ.pop("SAVE_PATH", None)
    for p in (args.code_dir, os.path.join(args.code_dir, "team_code"), args.leaderboard,
              args.scenario_runner, args.carla_pythonapi):
        sys.path.insert(0, p)
    import tcp_b2d_agent
    from agents.navigation.local_planner import RoadOption

    agent = object.__new__(tcp_b2d_agent.TCPAgent)      # skip __init__ (needs a CARLA hero)
    agent.setup(args.ckpt + "+compare")
    agent.get_metric_info = lambda: {}
    route_pts, steps = scripted_drive()
    agent._global_plan = [({"lat": world_to_gps(x, y)[0], "lon": world_to_gps(x, y)[1], "z": 0.0}, RoadOption(c))
                          for x, y, c in route_pts]
    agent._global_plan_world_coord = [(SimpleNamespace(location=SimpleNamespace(x=x, y=y, z=0.0)), RoadOption(c))
                                      for x, y, c in route_pts]
    images = load_images(args.images)
    # As FastTCPAgent: frames rendered at a smaller scale are resized to 1600x900 (BGRA, like CARLA).
    bgra = {c: cv2.cvtColor(cv2.resize(img, (1600, 900)), cv2.COLOR_RGB2BGRA) for c, img in images.items()}
    out = []
    for frame, (x, y, compass, speed) in enumerate(steps):
        lat, lon = world_to_gps(x, y)
        input_data = {
            "CAM_FRONT": (frame, bgra["front"]), "CAM_FRONT_LEFT": (frame, bgra["left"]),
            "CAM_FRONT_RIGHT": (frame, bgra["right"]), "bev": (frame, np.zeros((4, 4, 4), np.uint8)),
            "GPS": (frame, np.array([lat, lon, 0.0])), "SPEED": (frame, {"speed": speed}),
            "IMU": (frame, np.array([0, 0, 0, 0, 0, 0, math.radians(compass)])),
        }
        control = agent.run_step(input_data, frame * 0.05)
        out.append({"throttle": float(control.throttle), "steer": float(control.steer),
                    "brake": float(control.brake)})
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--side", choices=("ours", "reference"), required=True)
    parser.add_argument("--images", required=True, help="folder with decoded_left/front/right.png")
    parser.add_argument("--out", required=True, help="JSON file to write the controls to")
    parser.add_argument("--code-dir", default=os.environ.get("TCP_CODE_DIR"))
    parser.add_argument("--ckpt", default=os.environ.get("TCP_CKPT"))
    parser.add_argument("--leaderboard", default=os.path.expanduser("~/workspace/Bench2Drive/leaderboard"))
    parser.add_argument("--scenario-runner", default=os.path.expanduser("~/workspace/Bench2Drive/scenario_runner"))
    parser.add_argument("--carla-pythonapi", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "carla-0-9-15", "PythonAPI", "carla"))
    args = parser.parse_args()
    result = run_ours(args) if args.side == "ours" else run_reference(args)
    with open(args.out, "w") as f:
        json.dump(result, f, indent=1)
    print(f"[{args.side}] {len(result)} steps written to {args.out}")


if __name__ == "__main__":
    main()
