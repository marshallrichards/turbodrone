"""Control state and optical-flow packet encoding for FH serial drones."""

from control.strategies import IncrementalStrategy
from models.base_rc import BaseRCModel
from models.control_profile import ControlProfile
from models.stick_range import StickRange


class FhRcModel(BaseRCModel):
    STICK_RANGE = StickRange(-100, 0, 100)
    PRESETS = {
        "normal": ControlProfile("normal", 2.0, 4.0, 0.45, 0.02),
        "precise": ControlProfile("precise", 1.2, 5.0, 0.30, 0.01),
        "aggressive": ControlProfile("aggressive", 3.5, 3.0, 1.0, 0.08),
    }

    def __init__(self, profile="normal"):
        super().__init__(stick_range=self.STICK_RANGE, profile=profile)
        self.strategy = IncrementalStrategy()
        self.takeoff_flag = False
        self.land_flag = False
        self.stop_flag = False
        self.calibration_flag = False
        self.headless_flag = False
        self.last_throttle_dir = self.last_yaw_dir = 0
        self.last_pitch_dir = self.last_roll_dir = 0

    def update(self, dt, axes):
        self.strategy.update(self, dt, axes)

    def takeoff(self):
        self.takeoff_flag = True

    def land(self):
        self.land_flag = True

    def emergency_stop(self):
        self.stop_flag = True

    def calibrate_gyro(self):
        self.calibration_flag = True

    def get_control_state(self):
        return {"throttle": self.throttle, "yaw": self.yaw, "pitch": self.pitch,
                "roll": self.roll, "speed_index": 1}

    def set_strategy(self, strategy):
        self.strategy = strategy
