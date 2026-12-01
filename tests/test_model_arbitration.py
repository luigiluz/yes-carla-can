"""Decision engine arbitration between the driver and a driving model."""
import time

import pytest

from autonomy.inputs.can_state import EgoState
from autonomy.interfaces import DriveCommand, DrivingModel, ModelSpec
from autonomy.registry import create_model, parse_config
from decision_engine import DecisionEngine

EGO = EgoState(lat=0.0, lon=0.0, compass=90.0, speed=2.0, updated={})


class Control:
    """Stand-in for carla.VehicleControl."""
    def __init__(self, throttle=0.0, steer=0.0, brake=0.0, hand_brake=False, reverse=False,
                 manual_gear_shift=False, gear=0):
        self.throttle, self.steer, self.brake = throttle, steer, brake
        self.hand_brake, self.reverse = hand_brake, reverse
        self.manual_gear_shift, self.gear = manual_gear_shift, gear


class FakeModel(DrivingModel):
    name = "fake"

    def __init__(self, command=DriveCommand(0.5, -0.25, 0.0), cameras=(), fail=False):
        self.spec = ModelSpec(cameras=tuple(cameras), rate_hz=100.0)
        self.command, self.fail, self.resets, self.steps = command, fail, 0, 0

    def reset(self):
        self.resets += 1

    def step(self, obs):
        self.steps += 1
        if self.fail:
            raise RuntimeError("boom")
        return self.command


def engine_with(model, ego=EGO, **kw):
    return DecisionEngine(decode_video=False, model=model, ego_source=lambda: ego, **kw)


def wait_for(cond, timeout=1.0):
    deadline = time.time() + timeout
    while not cond() and time.time() < deadline:
        time.sleep(0.005)
    return cond()


def test_without_model_driver_control_passes_through():
    engine = DecisionEngine(decode_video=False)
    driver = Control(throttle=0.3)
    assert engine.apply(driver) is driver
    assert engine.engage() is False


def test_model_off_by_default_then_drives_when_engaged():
    model = FakeModel()
    engine = engine_with(model)
    try:
        driver = Control(throttle=0.0, gear=1)
        assert engine.apply(driver) is driver                 # OFF until Y
        engine.toggle()
        assert wait_for(lambda: engine.model_status["command"] is not None)
        out = engine.apply(driver)
        assert (out.throttle, out.steer, out.brake) == (0.5, -0.25, 0.0)
        assert driver.throttle == 0.0                          # driver's control untouched
        assert model.resets == 1
    finally:
        engine.stop()


def test_driver_brake_or_hand_brake_disengages_the_model():
    for driver_input in (Control(brake=0.2), Control(hand_brake=True)):
        engine = engine_with(FakeModel())
        try:
            engine.engage()
            assert wait_for(lambda: engine.model_status["command"] is not None)
            out = engine.apply(driver_input)
            assert out is driver_input
            assert not engine.engaged
            assert "driver brake" in engine.model_status["status"]
            assert engine.apply(Control()).throttle == 0.0      # stays off without Y
        finally:
            engine.stop()


def test_stale_command_falls_back_to_driver():
    engine = engine_with(FakeModel())
    try:
        engine.engage()
        assert wait_for(lambda: engine.model_status["command"] is not None)
        engine._command_time -= 1.0                             # pretend the model stalled
        engine._stopped = True                                  # and stop it producing new ones
        time.sleep(0.05)
        driver = Control(throttle=0.1)
        assert engine.apply(driver) is driver
    finally:
        engine.stop()


def test_model_forces_forward_gear_but_keeps_driver_extras():
    engine = engine_with(FakeModel())
    try:
        engine.engage()
        assert wait_for(lambda: engine.model_status["command"] is not None)
        out = engine.apply(Control(reverse=True, gear=-1, manual_gear_shift=False))
        assert out.reverse is False and out.gear == 1
    finally:
        engine.stop()


def test_model_waits_for_ego_state():
    model = FakeModel()
    engine = engine_with(model, ego=EgoState())                 # nothing received on CAN yet
    try:
        engine.engage()
        assert wait_for(lambda: engine.model_status["waiting_for"] == "ego state on CAN")
        assert model.steps == 0
        assert engine.apply(Control(throttle=0.2)).throttle == 0.2
    finally:
        engine.stop()


def test_model_error_disengages_instead_of_crashing():
    engine = engine_with(FakeModel(fail=True))
    try:
        engine.engage()
        assert wait_for(lambda: not engine.engaged)
        assert "model error" in engine.model_status["status"]
    finally:
        engine.stop()


def test_model_cameras_must_exist_in_the_rig():
    with pytest.raises(ValueError, match="needs camera"):
        engine_with(FakeModel(cameras=("front", "left")), cameras=["hood"])


def test_cruise_model_holds_the_target_speed():
    from autonomy.interfaces import Observation
    model = create_model("cruise", parse_config('{"target_speed": 5}'))
    slow = model.step(Observation(cameras={}, ego=EgoState(speed=1.0)))
    fast = model.step(Observation(cameras={}, ego=EgoState(speed=9.0)))
    assert slow.throttle > 0 and slow.brake == 0 and slow.steer == 0
    assert fast.throttle == 0 and fast.brake > 0


def test_unknown_model_is_reported():
    with pytest.raises(ValueError, match="unknown model 'nope'.*cruise"):
        create_model("nope")


def test_arrival_disengages_and_engage_calls_on_engage():
    from autonomy.interfaces import RouteInfo
    model = FakeModel()
    model.spec = ModelSpec(cameras=(), rate_hz=100.0, needs_route=True)
    arrived = {"now": False}
    engages = []

    def route(ego):
        return RouteInfo(target_point=(10.0, 0.0), command=4, distance_to_goal=3.0, arrived=arrived["now"])

    engine = engine_with(model, route_source=route, on_engage=lambda: engages.append(1))
    try:
        engine.engage()
        assert engages == [1]
        assert wait_for(lambda: engine.model_status["command"] is not None)
        arrived["now"] = True
        assert wait_for(lambda: not engine.engaged)
        assert "goal reached" in engine.model_status["status"]
        driver = Control(throttle=0.0)
        assert engine.apply(driver) is driver                     # control back to the driver
        engine.engage()
        assert engages == [1, 1]
    finally:
        engine.stop()


def test_command_timeout_comes_from_the_model_spec():
    model = FakeModel()
    model.spec = ModelSpec(cameras=(), rate_hz=100.0, command_timeout=0.5)
    engine = engine_with(model)
    try:
        engine.engage()
        assert wait_for(lambda: engine.model_status["command"] is not None)
        engine.disengage("test")                  # stop new commands; set an old one by hand
        engine._engaged = True
        engine._command, engine._command_time = DriveCommand(0.4, 0.0, 0.0), time.time() - 0.3
        assert engine.apply(Control()).throttle == pytest.approx(0.4)    # 0.3 s old < 0.5 s
        model.spec = ModelSpec(cameras=(), rate_hz=100.0, command_timeout=0.2)
        assert engine.apply(Control()).throttle == 0.0                   # too old for 0.2 s
    finally:
        engine._engaged = False
        engine.stop()
