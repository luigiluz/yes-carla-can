"""
can_state.py — Ego vehicle state read from the CAN bus
======================================================

The CARLA client sends the vehicle's sensor data on CAN (GNSS, IMU_COMPASS,
IMU_ACCEL, IMU_GYRO, SPEED). ``CanStateListener`` reads them on its own bus
handle, in a background thread, and keeps the latest ``EgoState`` for the
decision engine:

    CARLA client ──CAN (vcan0)──► CanStateListener ──snapshot()──► EgoState

Signals are decoded with the same DBC as the rest of the system, so the
values have the DBC's units: degrees for GNSS and compass, m/s for speed,
m/s² for acceleration and deg/s for the gyroscope.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, replace

import can

from can_network.dbc import load_and_validate
from can_network.network import CAN_INTERFACE, VCAN_CHANNEL

EGO_MESSAGES = ("GNSS", "IMU_COMPASS", "IMU_ACCEL", "IMU_GYRO", "SPEED")


@dataclass(frozen=True)
class EgoState:
    lat: float | None = None            # deg
    lon: float | None = None            # deg
    compass: float | None = None        # deg, 0 = north, clockwise (CARLA IMU convention)
    speed: float | None = None          # m/s
    accel: tuple | None = None          # (x, y, z) m/s²
    gyro: tuple | None = None           # (x, y, z) deg/s
    updated: dict = field(default_factory=dict)   # message name -> time.time() of last update

    def age(self, message: str, now: float | None = None) -> float | None:
        """Seconds since ``message`` was last received (None if never)."""
        t = self.updated.get(message)
        return None if t is None else (time.time() if now is None else now) - t

    @property
    def complete(self) -> bool:
        """True once GNSS, compass and speed have all been received."""
        return None not in (self.lat, self.lon, self.compass, self.speed)


class CanStateListener:
    """Keeps the latest EgoState from the CAN bus (own bus handle, own thread)."""

    def __init__(self, dbc_path: str = "data/carla.dbc", channel: str = VCAN_CHANNEL,
                 interface: str = CAN_INTERFACE, bus: can.BusABC | None = None):
        self.db, _ = load_and_validate(dbc_path)
        self._ids = {}
        for name in EGO_MESSAGES:
            try:
                self._ids[self.db.get_message_by_name(name).frame_id] = name
            except KeyError:
                print(f"[CAN state] DBC has no {name} message; it will stay empty")
        self._bus = bus
        self._channel, self._interface = channel, interface
        self._state = EgoState()
        self.messages_received = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ── Decoding (also used directly in tests) ───────────────────────────────

    def handle_frame(self, arbitration_id: int, data: bytes, timestamp: float | None = None) -> bool:
        """Update the state from one CAN frame; False if it is not an ego message."""
        name = self._ids.get(arbitration_id)
        if name is None:
            return False
        try:
            sig = self.db.decode_message(arbitration_id, data)
        except Exception:
            return False
        now = time.time() if timestamp is None else timestamp
        with self._lock:
            s = self._state
            if name == "GNSS":
                s = replace(s, lat=sig["GNSS_LAT_signal"], lon=sig["GNSS_LON_signal"])
            elif name == "IMU_COMPASS":
                s = replace(s, compass=sig["IMU_COMPASS_signal"])
            elif name == "SPEED":
                s = replace(s, speed=sig["SPEED_signal"])
            elif name == "IMU_ACCEL":
                s = replace(s, accel=(sig["IMU_ACCEL_X_signal"], sig["IMU_ACCEL_Y_signal"], sig["IMU_ACCEL_Z_signal"]))
            elif name == "IMU_GYRO":
                s = replace(s, gyro=(sig["IMU_GYRO_X_signal"], sig["IMU_GYRO_Y_signal"], sig["IMU_GYRO_Z_signal"]))
            self._state = replace(s, updated={**s.updated, name: now})
            self.messages_received += 1
        return True

    def snapshot(self) -> EgoState:
        with self._lock:
            return self._state

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self):
        if self._bus is None:
            self._bus = can.Bus(interface=self._interface, channel=self._channel)
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="can-state", daemon=True)
        self._thread.start()
        return self

    def _loop(self):
        while not self._stop.is_set():
            try:
                msg = self._bus.recv(timeout=0.2)
            except (can.CanError, OSError):
                if self._stop.is_set():
                    return
                time.sleep(0.2)
                continue
            if msg is not None and not msg.is_error_frame:
                self.handle_frame(msg.arbitration_id, bytes(msg.data))

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)
            self._thread = None
        if self._bus is not None:
            self._bus.shutdown()
            self._bus = None
