"""TCP adapter pieces that need no checkpoint (the full model is compared with the
original agent by tools/verify/compare_tcp_reference.sh)."""
import os

import numpy as np
import pytest

from autonomy.models.tcp import command_one_hot, limit_control, preprocess_cameras


def solid(rgb, h=450, w=800):
    img = np.zeros((h, w, 3), np.uint8)
    img[:] = rgb
    return img


def test_stitched_image_is_left_front_right_at_900x256():
    out = preprocess_cameras(solid((255, 0, 0)), solid((0, 255, 0)), solid((0, 0, 255)))
    assert out.shape == (256, 900, 3) and out.dtype == np.uint8
    # crops: left 1400 px | front 1200 px | right 1400 px of a 4000 px wide strip
    left, front, right = out[:, :300], out[:, 330:560], out[:, 600:]
    assert left.mean(axis=(0, 1)).argmax() == 0
    assert front.mean(axis=(0, 1)).argmax() == 1
    assert right.mean(axis=(0, 1)).argmax() == 2
    boundary = 1400 / 4000 * 900          # ~315 px
    assert out[:, int(boundary) - 5].mean(axis=0).argmax() == 0
    assert out[:, int(boundary) + 5].mean(axis=0).argmax() == 1


def test_full_resolution_frames_are_not_resized():
    full = preprocess_cameras(solid((90, 90, 90), 900, 1600), solid((90, 90, 90), 900, 1600),
                              solid((90, 90, 90), 900, 1600))
    assert full.shape == (256, 900, 3)
    assert abs(full.mean() - 90) <= 3         # JPEG quality 20 shifts flat colours slightly


@pytest.mark.parametrize("command, index", [(1, 0), (2, 1), (3, 2), (4, 3), (5, 4), (6, 5), (-1, 3)])
def test_command_one_hot(command, index):
    one_hot = command_one_hot(command)
    assert sum(one_hot) == 1 and one_hot[index] == 1


@pytest.mark.parametrize("steer, throttle, brake, speed, expected", [
    (0.0, 0.7, 0.0, 0.5, (0.0, 0.5, 0.0)),     # slow: throttle up to 0.5
    (0.0, 0.7, 0.0, 2.0, (0.0, 0.05, 0.0)),    # above 1.5 m/s: creep
    (0.3, 0.7, 0.0, 1.2, (0.3, 0.05, 0.0)),    # turning: limit already above 1.0 m/s
    (0.0, 0.4, 0.2, 0.5, (0.0, 0.0, 1.0)),     # any brake -> full brake, which cuts the throttle
    (0.0, 0.4, 0.0, 0.5, (0.0, 0.4, 0.0)),     # no brake: throttle kept
])
def test_limits_match_the_bench2drive_agent(steer, throttle, brake, speed, expected):
    assert limit_control(steer, throttle, brake, speed) == pytest.approx(expected)


def test_missing_code_or_checkpoint_explains_what_to_download(tmp_path):
    from autonomy.models.tcp import TCPModel
    with pytest.raises(FileNotFoundError, match="git clone -b tcp/admlp"):
        TCPModel(code_dir=str(tmp_path), ckpt=str(tmp_path / "x.ckpt"), device="cpu")


# ── tuning / profiles ────────────────────────────────────────────────────────

from autonomy.models.tcp import DEFAULT_TUNING, PROFILES_DIR, load_tuning, merge_brake  # noqa: E402


def _b2d_limits(steer, throttle, brake, speed):
    """The agent's code, verbatim logic (team_code/tcp_b2d_agent.py run_step)."""
    speed_threshold = 1.0 if abs(steer) > 0.07 else 1.5
    throttle = float(np.clip(throttle, 0.0, 0.05 if speed > speed_threshold else 0.5))
    if brake > 0:
        brake = 1.0
    if brake > 0.5:
        throttle = 0.0
    return steer, throttle, brake


def test_default_tuning_is_the_bench2drive_agent():
    rng = np.random.default_rng(0)
    for _ in range(500):
        args = (rng.uniform(-1, 1), rng.uniform(0, 1), rng.choice([0.0, 0.0, 0.3, 1.0]), rng.uniform(0, 6))
        assert limit_control(*args) == pytest.approx(_b2d_limits(*args))
    assert load_tuning(None) == ("b2d", DEFAULT_TUNING)
    assert load_tuning("b2d") == ("b2d", DEFAULT_TUNING)          # the file lists every key


@pytest.mark.parametrize("name", sorted(f[:-5] for f in os.listdir(PROFILES_DIR) if f.endswith(".json")))
def test_every_profile_loads(name):
    profile, tuning = load_tuning(name)
    assert profile == name and set(tuning) == set(DEFAULT_TUNING)


def test_profiles_change_speed_and_braking():
    _, fast = load_tuning("faster")
    assert limit_control(0.0, 0.6, 0.0, 3.0, fast)[1] == pytest.approx(0.6)   # b2d: 0.05 at 3 m/s
    assert limit_control(0.0, 0.6, 0.0, 6.0, fast)[1] == pytest.approx(0.05)  # holds ~5 m/s
    assert merge_brake(1.0, 0.0, "max") == 1.0
    assert merge_brake(1.0, 0.0, "both") == 0.0 and merge_brake(1.0, 1.0, "both") == 1.0
    assert merge_brake(1.0, 0.0, "traj") == 0.0 and merge_brake(1.0, 0.0, "ctrl") == 1.0
    _, soft = load_tuning({"binary_brake": False})
    assert limit_control(0.0, 0.3, 0.2, 1.0, soft) == pytest.approx((0.0, 0.3, 0.2))


def test_bad_tuning_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="unknown TCP tuning"):
        load_tuning({"slowspeed": 3})
    with pytest.raises(ValueError, match="brake_merge"):
        load_tuning({"brake_merge": "any"})
    with pytest.raises(FileNotFoundError, match="profiles"):
        load_tuning("no-such-profile")
    f = tmp_path / "mine.json"
    f.write_text('{"slow_speed": 3.0}')
    assert load_tuning(str(f)) == ("mine", {**DEFAULT_TUNING, "slow_speed": 3.0})
