#!/usr/bin/env python

# Copyright (c) 2019 Computer Vision Center (CVC) at the Universitat Autonoma de
# Barcelona (UAB).
#
# This work is licensed under the terms of the MIT license.
# For a copy, see <https://opensource.org/licenses/MIT>.

from __future__ import print_function

import argparse
import glob
import logging
import os
import signal
import sys

try:
    sys.path.append(
        glob.glob(
            "../carla/dist/carla-*%d.%d-%s.egg"
            % (
                sys.version_info.major,
                sys.version_info.minor,
                "win-amd64" if os.name == "nt" else "linux-x86_64",
            )
        )[0]
    )
except IndexError:
    pass

import tkinter as tk

import carla
import pygame

from can_network.network import CAN_Network, VCAN_CHANNEL
from gui import CANTrafficDisplay, HUD, KeyboardControl, World


def game_loop(args):
    pygame.init()
    pygame.font.init()

    try:
        root = tk.Tk()
        width, height = root.winfo_screenwidth(), root.winfo_screenheight()
        root.destroy()
    except tk.TclError:          # no display (headless runs with SDL_VIDEODRIVER=dummy)
        width, height = 1920, 1080
    print(f"width: {width}, height: {height}")

    world = None
    original_settings = None
    can_bus = CAN_Network(channel=args.vcan)
    can_display = CANTrafficDisplay(channel=args.vcan)

    try:
        client = carla.Client(args.host, args.port)
        client.set_timeout(2000.0)

        # Load the requested map (if any) before grabbing the world.
        if args.map:
            logging.info("Loading map %s ...", args.map)
            sim_world = client.load_world(args.map)
        else:
            sim_world = client.get_world()
            
        # Disable rendering and set fixed time step

        world_settings = sim_world.get_settings()
        world_settings.no_rendering_mode = False
        # fps = 30
        # world_settings.fixed_delta_seconds = round(1/fps, 2) # Set FPS
        sim_world.apply_settings(world_settings)

        if args.sync:
            original_settings = sim_world.get_settings()
            settings = sim_world.get_settings()
            if not settings.synchronous_mode:
                settings.synchronous_mode = True
                settings.fixed_delta_seconds = 0.05
            sim_world.apply_settings(settings)

            traffic_manager = client.get_trafficmanager()
            traffic_manager.set_synchronous_mode(True)

        if args.autopilot and not sim_world.get_settings().synchronous_mode:
            print(
                "WARNING: You are currently in asynchronous mode and could "
                "experience some issues with the traffic simulation"
            )

        display = pygame.display.set_mode(
            (width / 2, height / 2), pygame.HWSURFACE | pygame.DOUBLEBUF
        )
        display.fill((0, 0, 0))
        pygame.display.flip()

        hud = HUD(width / 2, height / 2)
        world = World(sim_world, hud, args, can_bus)
        controller = KeyboardControl(world, args.autopilot)

        if args.sync:
            sim_world.tick()
        else:
            sim_world.wait_for_tick()

        loop_hz = 60
        delta = sim_world.get_settings().fixed_delta_seconds
        if args.sync and delta:
            loop_hz = round(1.0 / delta)
            print(f"Synchronous mode: {delta} s per tick, client loop paced at {loop_hz} Hz (real time)")

        clock = pygame.time.Clock()
        while True:
            if args.sync:
                sim_world.tick()
            # In synchronous mode each loop advances the simulation by one fixed
            # step, so pace the loop at 1/fixed_delta (20 Hz) to keep simulated
            # time equal to wall-clock time (CAN timers and AVTP rely on it).
            clock.tick_busy_loop(loop_hz)
            if controller.parse_events(client, world, clock, args.sync, can_bus):
                return
            world.tick(clock)
            world.render(display)
            can_display.render(display)
            # Render PiP last so it sits above all other overlays.
            
            # Only the first camera of the rig is shown.
            if world.camera_sensors:
                pip_camera = world.camera_sensors[0]
                disp_w, disp_h = display.get_size()
                pip_w = pip_camera.DISPLAY_WIDTH
                pip_h = pip_camera.DISPLAY_HEIGHT
                pip_camera.render(
                    display, pos=(disp_w - pip_w - 10, disp_h - pip_h - 10)
                )
            pygame.display.flip()

    finally:
        # Stop CARLA sensor streams first so the server can close sessions cleanly
        # before any other teardown that might talk to the server or tear down the
        # CAN interface.
        if world is not None:
            try:
                world.destroy()
            except Exception:
                pass

        can_display.stop()
        can_bus.bus.shutdown()

        try:
            if original_settings:
                sim_world.apply_settings(original_settings)
        except Exception:
            pass

        try:
            if world and world.recording_enabled:
                client.stop_recorder()
        except Exception:
            pass

        pygame.quit()


def main():
    argparser = argparse.ArgumentParser(description="CARLA Manual Control Receiver Client")
    argparser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        dest="debug",
        help="print debug information",
    )
    argparser.add_argument(
        "--host",
        metavar="H",
        default="127.0.0.1",
        help="IP of the host server (default: 127.0.0.1)",
    )
    argparser.add_argument(
        "-p",
        "--port",
        metavar="P",
        default=2000,
        type=int,
        help="TCP port to listen to (default: 2000)",
    )
    argparser.add_argument(
        "-a", "--autopilot", action="store_true", help="enable autopilot"
    )
    argparser.add_argument(
        "--res",
        metavar="WIDTHxHEIGHT",
        default="1280x720",
        help="window resolution (default: 1280x720)",
    )
    argparser.add_argument(
        "--filter",
        metavar="PATTERN",
        default="vehicle.*",
        help='actor filter (default: "vehicle.*")',
    )
    argparser.add_argument(
        "--generation",
        metavar="G",
        default="2",
        help='restrict to certain actor generation (values: "1","2","All" - default: "2")',
    )
    argparser.add_argument(
        "--rolename",
        metavar="NAME",
        default="hero",
        help='actor role name (default: "hero")',
    )
    argparser.add_argument(
        "--gamma",
        default=2.2,
        type=float,
        help="Gamma correction of the camera (default: 2.2)",
    )
    argparser.add_argument(
        "--sync", action="store_true", help="Activate synchronous mode execution"
    )
    argparser.add_argument(
        "--vcan",
        default=VCAN_CHANNEL,
        help=f"Virtual CAN interface name (default: {VCAN_CHANNEL})",
    )
    argparser.add_argument(
        "--map",
        metavar="NAME",
        default=None,
        help='CARLA map to load (e.g. "Town01", "Town10HD"). '
             'If not set, the current world is used.',
    )
    argparser.add_argument(
        "--avtp",
        action="store_true",
        help="Stream the camera rig over the AVTP virtual network (requires the network from 1_up_environment.sh --avtp)",
    )
    argparser.add_argument(
        "--camera-rig",
        metavar="FILE",
        default=None,
        help="Camera rig JSON streamed with --avtp, one AVTP stream per camera "
             "(default: data/camera_rigs/hood.json)",
    )
    args = argparser.parse_args()

    args.width, args.height = [int(x) for x in args.res.split("x")]

    log_level = logging.DEBUG if args.debug else logging.INFO
    logging.basicConfig(format="%(levelname)s: %(message)s", level=log_level)
    logging.info("listening to server %s:%s", args.host, args.port)

    print(__doc__)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    try:
        game_loop(args)
    except KeyboardInterrupt:
        print("\nCancelled by user. Bye!")


if __name__ == "__main__":
    main()
