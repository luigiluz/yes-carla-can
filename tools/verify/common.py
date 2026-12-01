"""Shared helpers for the tools/verify/check_*.py scripts (run via run_isolated.sh)."""
from __future__ import annotations

import argparse
import json
import os
import socket
import threading
import time
from collections import defaultdict

import carla

from avtp_network.avtp import AVTP_ETHERTYPE

FIXED_DELTA = 0.05   # 20 Hz, the rate TCP was trained at


def base_parser(description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=2000)
    parser.add_argument("--out", required=True, help="folder for evidence files")
    return parser


def connect(host: str, port: int, attempts: int = 6) -> carla.Client:
    last = None
    for _ in range(attempts):
        try:
            client = carla.Client(host, port)
            client.set_timeout(20.0)
            client.get_world()
            return client
        except RuntimeError as exc:
            last = exc
            time.sleep(2)
    raise RuntimeError(f"could not connect to CARLA at {host}:{port}: {last}")


class SyncWorld:
    """Context manager: synchronous mode at FIXED_DELTA, ego vehicle, cleanup."""

    def __init__(self, client: carla.Client, blueprint: str = "vehicle.lincoln.mkz_2020"):
        self.client = client
        self.world = client.get_world()
        self._blueprint = blueprint
        self._original = None
        self.ego = None
        self.actors = []

    def __enter__(self):
        self._original = self.world.get_settings()
        settings = self.world.get_settings()
        settings.synchronous_mode = True
        settings.fixed_delta_seconds = FIXED_DELTA
        settings.no_rendering_mode = False
        self.world.apply_settings(settings)
        library = self.world.get_blueprint_library()
        bp = library.find(self._blueprint) if library.filter(self._blueprint) else library.filter("vehicle.*")[0]
        bp.set_attribute("role_name", "hero")
        for spawn in self.world.get_map().get_spawn_points():
            self.ego = self.world.try_spawn_actor(bp, spawn)
            if self.ego is not None:
                break
        if self.ego is None:
            raise RuntimeError("could not spawn the ego vehicle")
        self.tick(5)
        return self

    def tick(self, n: int = 1):
        for _ in range(n):
            self.world.tick()

    def __exit__(self, *exc):
        for actor in self.actors + ([self.ego] if self.ego else []):
            try:
                actor.destroy()
            except RuntimeError:
                pass
        if self._original is not None:
            self.world.apply_settings(self._original)
        return False


class AvtpSniffer:
    """Counts AVTP packets per stream ID on an interface and checks sequence gaps."""

    def __init__(self, interface: str):
        self.interface = interface
        self.packets = defaultdict(int)
        self.gaps = defaultdict(int)
        self._last_seq = {}
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(AVTP_ETHERTYPE))
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16 * 1024 * 1024)
        self._sock.bind((interface, 0))
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def _loop(self):
        while not self._stop.is_set():
            try:
                pkt = self._sock.recv(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            if len(pkt) < 26:
                continue
            stream_id = int.from_bytes(pkt[18:26], "big")
            seq = pkt[16]
            last = self._last_seq.get(stream_id)
            if last is not None and seq != (last + 1) & 0xFF:
                self.gaps[stream_id] += (seq - last - 1) & 0xFF
            self._last_seq[stream_id] = seq
            self.packets[stream_id] += 1

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()


class Report:
    """Collects PASS/FAIL lines and writes result.json."""

    def __init__(self, out_dir: str, name: str):
        self.out_dir = out_dir
        self.name = name
        self.results = []
        self.data = {}

    def check(self, ok: bool, label: str, detail: str = ""):
        self.results.append({"ok": bool(ok), "check": label, "detail": detail})
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))

    @property
    def passed(self) -> bool:
        return all(r["ok"] for r in self.results) and bool(self.results)

    def finish(self) -> int:
        with open(os.path.join(self.out_dir, "result.json"), "w") as f:
            json.dump({"check": self.name, "passed": self.passed,
                       "results": self.results, "data": self.data}, f, indent=2)
        total = len(self.results)
        failed = sum(not r["ok"] for r in self.results)
        print(f"\n{self.name}: {'PASSED' if self.passed else 'FAILED'} "
              f"({total - failed}/{total} checks)")
        return 0 if self.passed else 1


def straight_road_start(carla_map, length: float = 150.0, step: float = 5.0):
    """
    A spawn transform with at least ``length`` metres of junction-free road
    straight ahead (heading change < 3 degrees), for deterministic driving checks.
    """
    best = None
    for spawn in carla_map.get_spawn_points():
        wp = carla_map.get_waypoint(spawn.location)
        if wp is None or wp.is_junction:
            continue
        yaw0, travelled, ok = wp.transform.rotation.yaw, 0.0, True
        while travelled < length:
            nxt = wp.next(step)
            if not nxt:
                ok = False
                break
            wp = nxt[0]
            travelled += step
            if wp.is_junction or abs((wp.transform.rotation.yaw - yaw0 + 180) % 360 - 180) > 3.0:
                ok = False
                break
        if ok:
            return spawn
        best = best or spawn
    return best


def place_hero(world, hero, length: float = 150.0):
    """Move ``hero`` to the start of a long straight road and stop it."""
    import carla as _carla
    spawn = straight_road_start(world.get_map(), length)
    spawn.location.z += 0.5
    hero.set_target_velocity(_carla.Vector3D(0, 0, 0))
    hero.set_transform(spawn)
    time.sleep(1.5)        # let the client tick a few frames so the car settles
    return spawn
