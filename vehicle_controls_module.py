import functools
import signal
import sys
import time
import tkinter as tk

import can
import carla

import can_network
from can_network import VCAN_CHANNEL
from can_network.dbc import ACTUATION_SENDERS, MESSAGE_SENDERS
from autonomy.inputs.can_state import CanStateListener
from autonomy.registry import parse_config
from decision_engine import DecisionEngine

try:
    import pygame
    from pygame.locals import (
        K_COMMA,
        K_DOWN,
        K_ESCAPE,
        K_LEFT,
        K_PERIOD,
        K_RIGHT,
        K_SPACE,
        K_UP,
        KMOD_CTRL,
        KMOD_SHIFT,
        K_a,
        K_d,
        K_i,
        K_l,
        K_m,
        K_o,
        K_q,
        K_s,
        K_w,
        K_x,
        K_y,
        K_z,
    )
except ImportError:
    raise RuntimeError("cannot import pygame, make sure pygame package is installed")


class KeyboardSenderControl(object):
    """Class that handles keyboard input and periodic CAN message sending."""

    def __init__(self, can_net, start_in_autopilot=False, decision_engine=None, on_click=None):
        self._autopilot_enabled = start_in_autopilot
        self._on_click = on_click          # on_click(pos, button): mouse clicks (route mini-map)
        self._ackermann_enabled = False
        self._ackermann_reverse = 1

        self._can_net = can_net  # store the CAN_Network instance
        # Optional camera -> decision engine stage between driver input and CAN
        self._decision_engine = decision_engine

        self._control = carla.VehicleControl()       # driver's control (keyboard state)
        self._sent_control = self._control            # what goes on CAN (after the decision engine)
        self._ackermann_control = carla.VehicleAckermannControl()
        self._lights = carla.VehicleLightState.NONE

        self._steer_cache = 0.0

        # Build per-message timers from cycle times already loaded by CAN_Network.
        now = time.time()
        # _msg_timers: {msg_name: [interval_seconds, last_sent_timestamp]}
        self._msg_timers = {
            name: [interval, now]
            for name, interval in can_net.cycle_times.items()
            if name in ACTUATION_SENDERS   # sensor messages come from the CARLA client
        }

    # ------------------------------------------------------------------
    # Periodic sending
    # ------------------------------------------------------------------

    def _send_periodic_messages(self):
        """Fire each message independently according to its DBC cycle time."""
        now = time.time()
        for msg_name, (interval, last_sent) in self._msg_timers.items():
            if now - last_sent >= interval:
                method = getattr(self._can_net, MESSAGE_SENDERS[msg_name], None)
                if method is not None:
                    try:
                        method(self._sent_control)
                    except Exception as e:
                        print(f"[CAN] Failed to send {msg_name}: {e}")
                else:
                    print(
                        f"[CAN] Method {self.MESSAGE_SENDERS[msg_name]} not found on CAN_Network"
                    )
                self._msg_timers[msg_name][1] = now

    # ------------------------------------------------------------------
    # Key parsing (unchanged logic)
    # ------------------------------------------------------------------

    def _parse_vehicle_keys(self, keys, milliseconds):
        if keys[K_UP] or keys[K_w]:
            if not self._ackermann_enabled:
                self._control.throttle = min(self._control.throttle + 0.1, 1.00)
            else:
                self._ackermann_control.speed += (
                    round(milliseconds * 0.005, 2) * self._ackermann_reverse
                )
        else:
            if not self._ackermann_enabled:
                self._control.throttle = 0.0

        if keys[K_DOWN] or keys[K_s]:
            if not self._ackermann_enabled:
                self._control.brake = min(self._control.brake + 0.2, 1)
            else:
                self._ackermann_control.speed -= (
                    min(
                        abs(self._ackermann_control.speed),
                        round(milliseconds * 0.005, 2),
                    )
                    * self._ackermann_reverse
                )
                self._ackermann_control.speed = (
                    max(0, abs(self._ackermann_control.speed)) * self._ackermann_reverse
                )
        else:
            if not self._ackermann_enabled:
                self._control.brake = 0

        steer_increment = 5e-4 * milliseconds
        if keys[K_LEFT] or keys[K_a]:
            if self._steer_cache > 0:
                self._steer_cache = 0
            else:
                self._steer_cache -= steer_increment
        elif keys[K_RIGHT] or keys[K_d]:
            if self._steer_cache < 0:
                self._steer_cache = 0
            else:
                self._steer_cache += steer_increment
        else:
            self._steer_cache = 0.0
        self._steer_cache = min(0.7, max(-0.7, self._steer_cache))
        if not self._ackermann_enabled:
            self._control.steer = round(self._steer_cache, 1)
            self._control.hand_brake = keys[K_SPACE]
        else:
            self._ackermann_control.steer = round(self._steer_cache, 1)

    def parse_events(self, clock, can_network):
        current_lights = self._lights
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                return True
            elif event.type == pygame.MOUSEBUTTONUP and self._on_click is not None:
                self._on_click(event.pos, event.button)
            elif event.type == pygame.KEYUP:
                if self._is_quit_shortcut(event.key):
                    return True
                elif event.key == K_y:
                    if self._decision_engine is not None and self._decision_engine.model is not None:
                        self._decision_engine.toggle()
                    else:
                        print("[Decision engine] no driving model (start with --model <name>)")
                elif event.key == K_o:
                    try:
                        can_network.send_switch_door_state_msg()
                    except:
                        pass
                elif event.key == K_l and pygame.key.get_mods() & KMOD_CTRL:
                    current_lights ^= carla.VehicleLightState.Special1
                elif event.key == K_l and pygame.key.get_mods() & KMOD_SHIFT:
                    current_lights ^= carla.VehicleLightState.HighBeam
                elif event.key == K_l:
                    if not self._lights & carla.VehicleLightState.Position:
                        current_lights |= carla.VehicleLightState.Position
                    else:
                        current_lights |= carla.VehicleLightState.LowBeam
                    if self._lights & carla.VehicleLightState.LowBeam:
                        current_lights |= carla.VehicleLightState.Fog
                    if self._lights & carla.VehicleLightState.Fog:
                        current_lights ^= carla.VehicleLightState.Position
                        current_lights ^= carla.VehicleLightState.LowBeam
                        current_lights ^= carla.VehicleLightState.Fog
                elif event.key == K_i:
                    current_lights ^= carla.VehicleLightState.Interior
                elif event.key == K_z:
                    current_lights ^= carla.VehicleLightState.LeftBlinker
                elif event.key == K_x:
                    current_lights ^= carla.VehicleLightState.RightBlinker
                elif event.key == K_q:
                    if not self._ackermann_enabled:
                        self._control.gear = 1 if self._control.reverse else -1
                    else:
                        self._ackermann_reverse *= -1
                        self._ackermann_control = carla.VehicleAckermannControl()
                elif event.key == K_m:
                    self._control.manual_gear_shift = (
                        not self._control.manual_gear_shift
                    )
                elif self._control.manual_gear_shift and event.key == K_COMMA:
                    self._control.gear = max(-1, self._control.gear - 1)
                elif self._control.manual_gear_shift and event.key == K_PERIOD:
                    self._control.gear = self._control.gear + 1

        self._parse_vehicle_keys(pygame.key.get_pressed(), clock.get_time())
        self._control.reverse = self._control.gear < 0

        # Camera -> [decision engine] -> vehicle controls. The driver's control
        # is kept separately so a driving model never leaks into keyboard state.
        self._sent_control = self._control
        if self._decision_engine is not None:
            self._sent_control = self._decision_engine.apply(self._control)
        sent = self._sent_control

        # Automatic light flags
        if sent.brake:
            current_lights |= carla.VehicleLightState.Brake
        else:
            current_lights &= ~carla.VehicleLightState.Brake
        if sent.reverse:
            current_lights |= carla.VehicleLightState.Reverse
        else:
            current_lights &= ~carla.VehicleLightState.Reverse

        # Event-driven: lights changed → send immediately
        if self._lights != current_lights:
            can_network.send_current_lights_msg(current_lights)
            self._lights = current_lights

        # Periodic: send each message according to its DBC cycle time
        self._send_periodic_messages()

    @staticmethod
    def _is_quit_shortcut(key):
        return (key == K_ESCAPE) or (key == K_q and pygame.key.get_mods() & KMOD_CTRL)


def screen_size(default=(1920, 1080)):
    """Screen size via tkinter, or ``default`` when there is no display (headless runs)."""
    try:
        root = tk.Tk()
    except tk.TclError:
        return default
    size = (root.winfo_screenwidth(), root.winfo_screenheight())
    root.destroy()
    return size


def start_avtp_receiver(interface, log_dir, video_window, decision_engine,
                        cameras, video_stream=None):
    """Start the AVTP receiver feeding the decision engine; None if it fails."""
    from avtp_network.receiver import AvtpReceiver

    receiver = AvtpReceiver(
        interface=interface,
        output_dir=log_dir,
        video_window=video_window,
        on_ts_data=decision_engine.on_ts_data,
        cameras=cameras,
        video_stream=video_stream,
    )
    try:
        receiver.start()
    except OSError as exc:
        print(f"[AVTP] Could not open '{interface}': {exc}")
        print("[AVTP] Continuing WITHOUT the camera stream "
              "(was the environment started with --avtp, and is this run as root?)")
        return None
    return receiver


def keyboard_parser_loop(dbc_path="data/carla.dbc", vcan_channel=None,
                         avtp=False, avtp_interface="veth-r", log_dir=None,
                         video_window=True, camera_rig=None, video_stream=None,
                         model_name=None, model_config=None,
                         carla_host="127.0.0.1", carla_port=2000):
    print("Starting keyboard parser loop")
    pygame.init()
    pygame.font.init()

    width, height = screen_size()
    print(f"width: {width}, height: {height}")
    WIDTH = int(width * 0.45)
    HEIGHT = int(height * 0.33)
    screen = pygame.display.set_mode((WIDTH, HEIGHT))

    # Interface related
    # Colors
    WHITE = (255, 255, 255)
    BLACK = (0, 0, 0)
    GRAY = (200, 200, 200)
    GREEN = (100, 255, 100)
    DARK_GRAY = (50, 50, 50)

    key_definitions = [
        (pygame.K_q, "Q", "Reverse"),
        (pygame.K_w, "W", "Move Forward"),
        (pygame.K_i, "I", "Interior Light"),
        (pygame.K_o, "O", "Doors"),
        (pygame.K_y, "Y", "Model on/off"),
        (pygame.K_a, "A", "Move Left"),
        (pygame.K_s, "S", "Brake"),
        (pygame.K_d, "D", "Move Right"),
        (pygame.K_l, "L", "Light type"),
        (pygame.K_z, "Z", "Left Blinker"),
        (pygame.K_x, "X", "Right Blinker"),
        (pygame.K_m, "M", "Manual"),
        (pygame.K_COMMA, ",", "Gear Up"),
        (pygame.K_PERIOD, ".", "Gear Down"),
        (pygame.K_LSHIFT, "SHIFT", ""),
        (pygame.K_SPACE, "SPACE", "Hand Brake"),
        (pygame.K_ESCAPE, "ESC", "Exit"),
        (pygame.K_UP, "^", "Move Forward"),
        (pygame.K_DOWN, "v", "Brake"),
        (pygame.K_LEFT, "<", "Steer Left"),
        (pygame.K_RIGHT, ">", "Steer Right"),
    ]

    key_positions = {
        "Q": (1, 1),
        "W": (2, 1),
        "I": (8, 1),
        "O": (9, 1),
        "Y": (6, 1),
        "A": (1.5, 2),
        "S": (2.5, 2),
        "D": (3.5, 2),
        "L": (8.5, 2),
        "Z": (2, 3),
        "X": (3, 3),
        "M": (7, 3),
        ",": (8, 3),
        ".": (9, 3),
        "SHIFT": (0.5, 4),
        "SPACE": (4, 4),
        "ESC": (0, 0),
        "^": (12, 3),
        "<": (11, 4),
        "v": (12, 4),
        ">": (13, 4),
    }

    # Layout parameters — derived from the grid extents so keys always fill the window
    margin_x = 0.01
    margin_y = 0.02
    top_bar_frac = 0.18  # fraction of height reserved for the top info bar

    max_col = max(col for col, row in key_positions.values())  # rightmost column index
    max_row = max(row for col, row in key_positions.values())  # bottommost row index
    h_spacing_ratio = 0.15  # gap as a fraction of key width
    v_spacing_ratio = 0.15  # gap as a fraction of key height

    # Solve: available_width  = (max_col+1) * key_w + max_col * h_gap
    #                         = key_w * ((max_col+1) + max_col * h_spacing_ratio)
    key_width_frac = (1.0 - 2 * margin_x) / ((max_col + 1) + max_col * h_spacing_ratio)
    h_spacing = key_width_frac * h_spacing_ratio

    # Solve: available_height = (max_row+1) * key_h + max_row * v_gap
    key_height_frac = (1.0 - top_bar_frac - margin_y) / ((max_row + 1) + max_row * v_spacing_ratio)
    v_spacing = key_height_frac * v_spacing_ratio

    start_x_frac = margin_x
    start_y_frac = top_bar_frac

    # Derive font sizes from actual key pixel dimensions
    key_h_px = int(key_height_frac * HEIGHT)
    key_w_px = int(key_width_frac * WIDTH)
    font_size = max(10, int(min(key_h_px, key_w_px) * 0.55))
    font = pygame.font.SysFont("Arial Unicode MS", font_size)
    big_font_size = max(10, int(HEIGHT * top_bar_frac * 0.45))
    big_font = pygame.font.SysFont(None, big_font_size)

    keys = []
    for key_code, label, note in key_definitions:
        if label in key_positions:
            col, row = key_positions[label]
            x_frac = start_x_frac + col * (key_width_frac + h_spacing)
            y_frac = start_y_frac + row * (key_height_frac + v_spacing)
            w_frac = key_width_frac * 5 if label == "SPACE" else key_width_frac
            keys.append(
                (key_code, label, note, (x_frac, y_frac, w_frac, key_height_frac))
            )
        else:
            print(f"Warning: No position defined for key {label}")

    pressed_state = {key_code: False for key_code, *_ in keys}
    last_pressed_note = ""

    # Top note rectangle
    top_rect_w = WIDTH * 0.5
    top_rect_h = HEIGHT * (top_bar_frac * 0.7)
    top_rect_x = (WIDTH - top_rect_w) // 2
    top_rect_y = int(HEIGHT * (top_bar_frac * 0.1))

    def draw_static():
        """Background, note box and keys (again after the window is resized)."""
        screen.fill(BLACK)
        pygame.draw.rect(
            screen,
            DARK_GRAY,
            (top_rect_x, top_rect_y, top_rect_w, top_rect_h),
            border_radius=12,
        )
        note_text = last_pressed_note if last_pressed_note else "Press a key"
        note_surf = big_font.render(note_text, True, WHITE)
        note_rect = note_surf.get_rect(center=(WIDTH // 2, top_rect_y + top_rect_h // 2))
        screen.blit(note_surf, note_rect)

        for key_code, label, note, rect_frac in keys:
            x_frac, y_frac, w_frac, h_frac = rect_frac
            x = int(x_frac * WIDTH)
            y = int(y_frac * HEIGHT)
            w = int(w_frac * WIDTH)
            h = int(h_frac * HEIGHT)
            color = GREEN if pressed_state[key_code] else GRAY
            pygame.draw.rect(screen, color, (x, y, w, h), border_radius=8)
            label_surf = font.render(label, True, BLACK)
            label_rect = label_surf.get_rect(center=(x + w / 2, y + h / 2))
            screen.blit(label_surf, label_rect)

    draw_static()
    # Flush the initial drawing to screen before any potentially-blocking CAN init
    pygame.display.flip()

    can_net = can_network.CAN_Network(dbc_path=dbc_path, channel=vcan_channel)

    # Ego state (GNSS, compass, speed, IMU) sent on CAN by the CARLA client
    ego_listener = None
    try:
        ego_listener = CanStateListener(dbc_path, channel=vcan_channel or VCAN_CHANNEL).start()
    except (OSError, can.CanError) as exc:
        print(f"[CAN state] Could not listen on CAN: {exc}")
    decision_engine = None
    receiver = None
    cameras = []
    if avtp:
        from sensors.camera_rig import load_rig
        cameras = load_rig(camera_rig)

    driving_model = None
    if model_name:
        from autonomy.registry import create_model
        driving_model = create_model(model_name, model_config)
        print(f"[Decision engine] driving model '{driving_model.name}' loaded; press Y to engage it")

    navigator = None
    route_map = route_map_rect = None
    if driving_model is not None and driving_model.spec.needs_route:
        # The road map is the one thing fetched from the simulator (like the HD
        # map of a navigation unit); the car's position comes from GNSS on CAN.
        from autonomy.navigation.map_source import fetch_map
        from autonomy.navigation.navigator import Navigator
        map_info = fetch_map(carla_host, carla_port)
        navigator = Navigator(map_info)
        print(f"[Navigation] map {map_info.town} (geo-reference {map_info.lat_ref}, {map_info.lon_ref})")
        # Mini-map of the route on the right of the window (display only, the
        # simulator and the cameras never see it)
        from autonomy.navigation.route_map import RouteMap, road_points
        route_map = RouteMap(road_points(map_info.map), map_info.lat_ref, map_info.lon_ref)
        route_map_rect = pygame.Rect(WIDTH, 0, HEIGHT, HEIGHT)
        screen = pygame.display.set_mode((WIDTH + HEIGHT, HEIGHT))
        draw_static()
        pygame.display.flip()

    if avtp or driving_model is not None:
        # Decodes every camera's H.264 stream into frames and runs the driving
        # model (camera -> decision engine -> vehicle controls)
        decision_engine = DecisionEngine(
            cameras=[c.name for c in cameras],
            model=driving_model,
            ego_source=ego_listener.snapshot if ego_listener else None,
            route_source=navigator.route_info if navigator else None,
            on_engage=navigator.reset if navigator else None,
        )
    if avtp:
        receiver = start_avtp_receiver(avtp_interface, log_dir, video_window, decision_engine,
                                       cameras=cameras, video_stream=video_stream)

    def on_click(pos, button):
        """Route mini-map: left click chooses the goal, right click goes back to random goals."""
        if route_map is None or not route_map_rect.collidepoint(pos):
            return
        if button == 1:
            xy = route_map.to_world(pos[0] - route_map_rect.left, pos[1] - route_map_rect.top)
            if xy is not None:
                navigator.set_goal(xy)
        elif button == 3:
            navigator.clear_goal()

    controller = KeyboardSenderControl(can_net, decision_engine=decision_engine, on_click=on_click)
    scheduled = [f"{name}({int(iv[0] * 1000)}ms)" for name, iv in sorted(controller._msg_timers.items())]
    print(f"[CAN] DBC loaded: {dbc_path}")
    print(f"[CAN] Periodic messages scheduled: {' '.join(scheduled)}")
    clock = pygame.time.Clock()
    running = True

    status_font_px = max(14, int(HEIGHT * 0.05))
    # Free space left of the centred note box, above the keys
    status_area = pygame.Rect(0, 0, int(top_rect_x) - 4, int(HEIGHT * top_bar_frac) - 2)
    try:
        while running:
            clock.tick_busy_loop(60)
            if controller.parse_events(clock, can_net):
                running = False
                break

            # Redraw keys to reflect current pressed state
            for key_code, label, note, rect_frac in keys:
                x_frac, y_frac, w_frac, h_frac = rect_frac
                x = int(x_frac * WIDTH)
                y = int(y_frac * HEIGHT)
                w = int(w_frac * WIDTH)
                h = int(h_frac * HEIGHT)
                pressed_state[key_code] = pygame.key.get_pressed()[key_code]
                color = GREEN if pressed_state[key_code] else GRAY
                pygame.draw.rect(screen, color, (x, y, w, h), border_radius=8)
                label_surf = font.render(label, True, BLACK)
                label_rect = label_surf.get_rect(center=(x + w / 2, y + h / 2))
                screen.blit(label_surf, label_rect)

            status = [ego_status_line(ego_listener.snapshot() if ego_listener else None)]
            if decision_engine is not None and decision_engine.model is not None:
                status.append(model_status_line(decision_engine.model_status))
            if receiver is not None:
                status += avtp_status_lines(receiver.stats, receiver.is_running(),
                                            decision_engine.stats)
            draw_status(screen, status, status_area, status_font_px)
            if route_map is not None:
                ego = ego_listener.snapshot() if ego_listener else None
                if not decision_engine.engaged:
                    navigator.preview(ego)              # show the route to a newly clicked goal
                route_map.draw(screen, route_map_rect, route_input=navigator.route_input, ego=ego,
                               route_info=decision_engine.model_status["route"], goal=navigator.goal,
                               note="Goal reached: click a new goal" if navigator.arrived else None)

            pygame.display.flip()

    finally:
        # Runs on ESC, SIGTERM (sys.exit) and Ctrl-C: close socket, .ts file and ffplay
        if receiver is not None:
            receiver.stop()
        if decision_engine is not None:
            decision_engine.stop()
        if ego_listener is not None:
            ego_listener.stop()

    pygame.quit()
    sys.exit(0)


def ego_status_line(ego):
    """One-line summary of the ego state received over CAN."""
    if ego is None:
        return "ego: (no CAN state)"
    parts = []
    parts.append(f"{ego.speed * 3.6:.1f} km/h" if ego.speed is not None else "speed -")
    parts.append(f"hdg {ego.compass:.0f}\u00b0" if ego.compass is not None else "hdg -")
    parts.append(f"gps {ego.lat:.5f},{ego.lon:.5f}" if ego.lat is not None else "gps -")
    return "ego " + " | ".join(parts)


def model_status_line(st):
    """One-line summary of the driving model: state and last command."""
    line = f"model {st['model']}: {st['status']}"
    if st["engaged"]:
        cmd = st["command"]
        if st["waiting_for"]:
            line += f" | waiting for {st['waiting_for']}"
        elif cmd is not None:
            line += (f" | thr {cmd.throttle:.2f} str {cmd.steer:+.2f} brk {cmd.brake:.2f}"
                     f" | {st['step_ms']:.0f} ms")
    else:
        line += " (Y to engage)"
    route = st.get("route")
    if route is not None:
        names = {1: "LEFT", 2: "RIGHT", 3: "STRAIGHT", 4: "FOLLOW", 5: "LANE<", 6: "LANE>"}
        fwd, right = route.target_point
        line += (f" | {names.get(route.command, route.command)} target {fwd:.0f}m ahead {right:+.0f}m"
                 f" | goal {route.distance_to_goal:.0f} m")
    return line


def avtp_status_lines(stats, running, engine_stats=None):
    """Status lines of the AVTP receiver and the video decoders."""
    streams = stats.get("streams", {})
    lines = [
        f"AVTP rx: {stats['packets_received']} pkts, {stats['bytes_received'] / 1024:.0f} KB"
        + ("" if running else " (stopped)"),
        "loss " + (" | ".join(f"{name} {s['packets_lost']}" for name, s in streams.items())
                   if streams else str(stats["packets_lost"])),
    ]
    if engine_stats and engine_stats.get("cameras"):
        lines.append("decoded fps " + " | ".join(
            f"{name} {cam.get('fps', 0):.0f}" for name, cam in engine_stats["cameras"].items()))
    return lines


@functools.lru_cache(maxsize=8)
def _status_font(size):
    return pygame.font.SysFont(None, size)


def draw_status(screen, lines, area, max_font_px):
    """Draw ``lines`` inside ``area`` (top-left, left of the note box), shrinking the font to fit."""
    size = max(10, min(max_font_px, int((area.height - 4) / (len(lines) * 1.1))))
    font = _status_font(size)
    screen.fill((0, 0, 0), area)
    y = area.top + 4
    for line in lines:
        surf = font.render(line, True, (200, 200, 200))
        screen.blit(surf, (area.left + 8, y))
        y += surf.get_height() + 2


def print_key_bindings():
    bindings = [
        ("W / ↑",       "Throttle (hold)"),
        ("S / ↓",       "Brake (hold)"),
        ("A / ←",       "Steer left (hold)"),
        ("D / →",       "Steer right (hold)"),
        ("SPACE",        "Hand brake (hold)"),
        ("Q",            "Toggle reverse gear"),
        ("M",            "Toggle manual gear shift"),
        (", (comma)",    "Gear down  [manual mode]"),
        (". (period)",   "Gear up    [manual mode]"),
        ("O",            "Toggle door open/close"),
        ("L",            "Cycle lights: off → position → low beam → fog"),
        ("Shift + L",    "Toggle high beam"),
        ("Ctrl  + L",    "Toggle special light 1"),
        ("I",            "Toggle interior light"),
        ("Z",            "Toggle left blinker"),
        ("X",            "Toggle right blinker"),
        ("Y",            "Driving model on/off (--model); braking turns it off"),
        ("ESC / Ctrl+Q", "Quit"),
    ]
    col_w = max(len(k) for k, _ in bindings) + 2
    print()
    print("  CAN Sender — Key Bindings")
    print("  " + "─" * (col_w + 40))
    for key, desc in bindings:
        print(f"  {key:<{col_w}} {desc}")
    print("  " + "─" * (col_w + 40))
    print()


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Vehicle Controls Module")
    parser.add_argument(
        "--dbc",
        default="data/carla.dbc",
        help="Path to the DBC file (default: data/carla.dbc)",
    )
    parser.add_argument(
        "--vcan",
        default=VCAN_CHANNEL,
        help=f"Virtual CAN interface name (default: {VCAN_CHANNEL})",
    )
    parser.add_argument(
        "--avtp",
        action="store_true",
        help="Receive the AVTP camera stream and feed it to the decision engine",
    )
    parser.add_argument(
        "--avtp-interface",
        default="veth-r",
        help="Network interface the AVTP stream arrives on (default: veth-r)",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help="Folder to save each received stream as avtp_<camera>.ts (e.g. the run folder)",
    )
    parser.add_argument(
        "--camera-rig",
        default=None,
        help="Camera rig JSON mapping AVTP stream IDs to cameras (default: data/camera_rigs/hood.json)",
    )
    parser.add_argument(
        "--video-stream",
        default=None,
        help="Camera shown in the ffplay window (default: first camera of the rig)",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Driving model run by the decision engine; press Y to engage it "
             "(available: cruise)",
    )
    parser.add_argument(
        "--model-config",
        default=None,
        help="Model configuration: a JSON object or the path of a JSON file",
    )
    parser.add_argument(
        "--carla-host",
        default="127.0.0.1",
        help="CARLA server, used only to fetch the road map for models that need a route",
    )
    parser.add_argument(
        "--carla-port",
        type=int,
        default=2000,
        help="CARLA server port (default: 2000)",
    )
    parser.add_argument(
        "--no-video-window",
        action="store_true",
        help="Do not open the live ffplay window for the AVTP stream",
    )
    args = parser.parse_args()

    # Ensure SIGTERM (e.g. from environment_down.sh) also exits cleanly
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    print("Sending commands through CAN bus")
    print_key_bindings()
    try:
        keyboard_parser_loop(
            dbc_path=args.dbc,
            vcan_channel=args.vcan,
            avtp=args.avtp,
            avtp_interface=args.avtp_interface,
            log_dir=args.log_dir,
            video_window=not args.no_video_window,
            camera_rig=args.camera_rig,
            video_stream=args.video_stream,
            model_name=args.model,
            model_config=parse_config(args.model_config),
            carla_host=args.carla_host,
            carla_port=args.carla_port,
        )
    except (KeyboardInterrupt, SystemExit):
        print("\nCancelled by user. Bye!")
        pygame.quit()
        sys.exit(0)


if __name__ == "__main__":
    main()
