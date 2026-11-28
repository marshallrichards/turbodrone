import unittest

from models.xr872_rc import XR872RcModel
from models.xr872_video_model import XR872VideoModel
from protocols.xr872_rc_protocol_adapter import XR872RcProtocolAdapter


class XR872ProtocolTests(unittest.TestCase):
    def _adapter(self):
        return XR872RcProtocolAdapter.__new__(XR872RcProtocolAdapter)

    def test_control_packet_shape_flags_checksum_and_clear(self):
        model = XR872RcModel()
        model.takeoff()
        model.emergency_stop()
        model.calibrate_gyro()
        packet = self._adapter().build_control_packet(model)

        self.assertEqual(len(packet), 20)
        self.assertEqual(packet[:2], bytes((0x66, 0x14)))
        self.assertEqual(packet[2:6], bytes((128, 128, 128, 128)))
        self.assertEqual(packet[6], 0x07)
        self.assertEqual(packet[7], 0x02)
        checksum = 0
        for value in packet[2:18]:
            checksum ^= value
        self.assertEqual(packet[18], checksum)
        self.assertEqual(packet[19], 0x99)
        self.assertFalse(model.takeoff_flag or model.stop_flag or model.calibration_flag)

    def test_reassembles_sequenced_jpeg(self):
        model = XR872VideoModel()
        # The camera's non-final datagrams are exactly 1472 bytes.
        jpeg = b"\xff\xd8" + b"x" * 1466 + b"tail\xff\xd9"
        first = bytes((7, 0, 1, 50)) + jpeg[:1468]
        last = bytes((7, 1, 2, 50)) + jpeg[1468:]

        self.assertIsNone(model.ingest_packet(first))
        frame = model.ingest_packet(last)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.data, jpeg)

    def test_drops_missing_packet_and_resets_on_next_frame(self):
        model = XR872VideoModel()
        self.assertIsNone(model.ingest_packet(bytes((1, 0, 1, 0)) + b"x" * 1468))
        self.assertIsNone(model.ingest_packet(bytes((1, 1, 3, 0)) + b"tail"))
        jpeg = b"\xff\xd8ok\xff\xd9"
        frame = model.ingest_packet(bytes((2, 1, 1, 0)) + jpeg)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.data, jpeg)


if __name__ == "__main__":
    unittest.main()
