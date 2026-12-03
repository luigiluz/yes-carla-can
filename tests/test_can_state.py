"""Ego state over CAN: client senders (real DBC) -> CanStateListener."""
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import can
import pytest

from autonomy.inputs.can_state import CanStateListener
from can_network.dbc import ACTUATION_SENDERS, SENSOR_MESSAGES
from can_network.network import CAN_Network
from sensors.speed import SpeedSensor

DBC = "data/carla.dbc"


@pytest.fixture
def sent():
    """CAN_Network on the real DBC whose bus records every frame sent."""
    frames = []
    with patch("can_network.network.can.ThreadSafeBus") as bus_cls:
        bus_cls.return_value.send.side_effect = frames.append
        net = CAN_Network(dbc_path=DBC)
    return net, frames


def feed(listener, frames):
    for f in frames:
        listener.handle_frame(f.arbitration_id, bytes(f.data))


def test_ego_values_round_trip_through_the_dbc(sent):
    net, frames = sent
    net.send_gnss_msg(48.8584123, 2.2944987)
    net.send_imu_compass_msg(271.37)
    net.send_speed_msg(13.89)
    net.send_imu_accel_msg(0.5, -1.25, 9.81)
    net.send_imu_gyro_msg(1.5, -2.0, 12.25)

    listener = CanStateListener(DBC, bus=MagicMock())
    feed(listener, frames)
    s = listener.snapshot()
    assert s.lat == pytest.approx(48.8584123, abs=1e-7)
    assert s.lon == pytest.approx(2.2944987, abs=1e-7)
    assert s.compass == pytest.approx(271.37, abs=0.01)
    assert s.speed == pytest.approx(13.89, abs=0.01)
    assert s.accel == pytest.approx((0.5, -1.25, 9.81), abs=0.01)
    assert s.gyro == pytest.approx((1.5, -2.0, 12.25), abs=0.01)
    assert s.complete
    assert set(s.updated) == {"GNSS", "IMU_COMPASS", "SPEED", "IMU_ACCEL", "IMU_GYRO"}


def test_speed_is_clamped_to_the_dbc_range(sent):
    net, frames = sent
    net.send_speed_msg(-3.0)
    net.send_speed_msg(1000.0)
    listener = CanStateListener(DBC, bus=MagicMock())
    listener.handle_frame(frames[0].arbitration_id, bytes(frames[0].data))
    assert listener.snapshot().speed == 0.0
    listener.handle_frame(frames[1].arbitration_id, bytes(frames[1].data))
    assert listener.snapshot().speed == pytest.approx(655.35)


def test_non_ego_frames_are_ignored(sent):
    net, frames = sent
    net.send_throttle_msg(SimpleNamespace(throttle=0.5))
    listener = CanStateListener(DBC, bus=MagicMock())
    feed(listener, frames)
    assert listener.messages_received == 0 and not listener.snapshot().complete


def test_state_age():
    listener = CanStateListener(DBC, bus=MagicMock())
    frame_id = listener.db.get_message_by_name("SPEED").frame_id
    listener.handle_frame(frame_id, bytes([0x10, 0x00]), timestamp=100.0)
    assert listener.snapshot().age("SPEED", now=100.5) == pytest.approx(0.5)
    assert listener.snapshot().age("GNSS") is None


def test_listener_thread_reads_a_bus():
    channel = f"test-{time.time()}"
    tx = can.Bus(interface="virtual", channel=channel)
    rx = can.Bus(interface="virtual", channel=channel)
    listener = CanStateListener(DBC, bus=rx).start()
    try:
        msg = listener.db.get_message_by_name("SPEED")
        tx.send(can.Message(arbitration_id=msg.frame_id, data=msg.encode({"SPEED_signal": 7.5}),
                            is_extended_id=False))
        deadline = time.time() + 2
        while listener.snapshot().speed is None and time.time() < deadline:
            time.sleep(0.01)
        assert listener.snapshot().speed == pytest.approx(7.5)
    finally:
        listener.stop()
        tx.shutdown()


def test_speed_sensor_sends_at_the_dbc_cycle_time():
    vehicle = MagicMock()
    vehicle.get_velocity.return_value = SimpleNamespace(x=3.0, y=4.0, z=0.0)
    net = MagicMock(cycle_times={"SPEED": 0.05})
    sensor = SpeedSensor(vehicle, net)
    sent_at = [t for t in (0.0, 0.01, 0.04, 0.05, 0.07, 0.10, 0.12) if sensor.tick(now=1000.0 + t)]
    assert sent_at == [0.0, 0.05, 0.10]
    net.send_speed_msg.assert_called_with(5.0)


def test_dbc_declares_speed_with_a_50ms_cycle():
    from can_network.dbc import load_and_validate
    db, cycle_times = load_and_validate(DBC)
    assert db.get_message_by_name("SPEED").frame_id == 1557
    assert cycle_times["SPEED"] == pytest.approx(0.05)


def test_vehicle_controls_only_schedules_actuation_messages():
    assert "THROTTLE" in ACTUATION_SENDERS and "STEER" in ACTUATION_SENDERS
    assert not set(ACTUATION_SENDERS) & set(SENSOR_MESSAGES)
