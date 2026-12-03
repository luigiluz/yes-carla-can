import math
import time


class SpeedSensor(object):
    """
    Sends the parent vehicle's speed (m/s) on CAN as the SPEED message.

    CARLA has no speedometer sensor, so the speed is read from the actor's
    velocity whenever ``tick()`` is called (once per client loop iteration) and
    sent at most once per DBC cycle time of SPEED (default 50 ms).
    """

    DEFAULT_PERIOD = 0.05

    def __init__(self, parent_actor, can_net):
        self._parent = parent_actor
        self._can_net = can_net
        self.period = getattr(can_net, "cycle_times", {}).get("SPEED", self.DEFAULT_PERIOD)
        self.speed = 0.0
        self._last_sent = 0.0

    def tick(self, now=None):
        now = time.time() if now is None else now
        # 10% tolerance: a loop paced at exactly the cycle time (20 Hz in sync
        # mode) must not skip every other message because of timer jitter.
        if now - self._last_sent < 0.9 * self.period:
            return False
        v = self._parent.get_velocity()
        self.speed = math.sqrt(v.x ** 2 + v.y ** 2 + v.z ** 2)
        self._can_net.send_speed_msg(self.speed)
        self._last_sent = now
        return True
