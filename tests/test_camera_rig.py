import json
import os

import pytest

from sensors.camera_rig import DEFAULT_RIG, load_rig

RIGS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "camera_rigs")


def write_rig(tmp_path, cameras):
    path = tmp_path / "rig.json"
    path.write_text(json.dumps({"cameras": cameras}))
    return str(path)


def camera(**overrides):
    cam = {"name": "front", "stream_id": "0xAABBCCDDEEFF0011", "x": 0.8, "y": 0.0,
           "z": 1.6, "width": 800, "height": 450, "fov": 70, "fps": 20}
    cam.update(overrides)
    return cam


def test_default_rig_is_the_original_hood_camera():
    (cam,) = load_rig(None)
    assert DEFAULT_RIG.endswith(os.path.join("camera_rigs", "hood.json"))
    assert cam.name == "hood" and cam.mount == "hood"
    assert cam.stream_id == 0xAABBCCDDEEFF0001
    assert (cam.width, cam.height, cam.fov, cam.fps) == (960, 400, 90.0, 30.0)


def test_tcp_rig_matches_bench2drive_camera_poses():
    cams = {c.name: c for c in load_rig(os.path.join(RIGS_DIR, "tcp.json"))}
    assert set(cams) == {"front", "left", "right"}
    assert (cams["front"].x, cams["front"].y, cams["front"].z, cams["front"].yaw) == (0.80, 0.0, 1.60, 0.0)
    assert (cams["left"].x, cams["left"].y, cams["left"].yaw) == (0.27, -0.55, -55.0)
    assert (cams["right"].x, cams["right"].y, cams["right"].yaw) == (0.27, 0.55, 55.0)
    for c in cams.values():
        assert c.fov == 70 and (c.width, c.height) == (800, 450) and c.fps == 20
    assert len({c.stream_id for c in cams.values()}) == 3


def test_stream_id_hex_round_trip(tmp_path):
    (cam,) = load_rig(write_rig(tmp_path, [camera(stream_id="0x00000000000000FF")]))
    assert cam.stream_id == 255
    assert cam.stream_id_hex == "0x00000000000000FF"


@pytest.mark.parametrize("cameras, message", [
    ([], "non-empty"),
    ([camera(), camera(name="other")], "duplicate stream IDs"),
    ([camera(), camera(stream_id="0x1")], "duplicate camera names"),
    ([{k: v for k, v in camera().items() if k != "fps"}], "missing field"),
    ([camera(width=801)], "even"),
    ([camera(fps=0)], "fps"),
    ([camera(stream_id="nothex")], "invalid stream_id"),
    ([{k: v for k, v in camera().items() if k not in ("x", "y", "z")}], "mount"),
    ([camera(mount="hood")], "not both"),
    ([camera(mount="roof", x=None)], "unknown mount"),
])
def test_invalid_rigs_are_rejected(tmp_path, cameras, message):
    with pytest.raises(ValueError, match=message):
        load_rig(write_rig(tmp_path, cameras))
