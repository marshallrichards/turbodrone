import struct
import unittest

from models.fh_rc import FhRcModel
from protocols.fh_rc_protocol_adapter import FhRcProtocolAdapter
from protocols.fh_video_protocol import _FhFrames, _command


class FhProtocolTests(unittest.TestCase):
    def test_optical_flow_control_packet_encoding(self):
        model = FhRcModel()
        model.takeoff()
        model.emergency_stop()
        packet = FhRcProtocolAdapter().build_control_packet(model)

        self.assertEqual(len(packet), 20)
        self.assertEqual(packet[:2], b"\x66\x14")
        self.assertEqual(packet[2:6], bytes((128, 128, 128, 128)))
        self.assertEqual(packet[6], 0x03)
        self.assertEqual(packet[7], 0x02)
        checksum = 0
        for value in packet[2:18]:
            checksum ^= value
        self.assertEqual(packet[18], checksum)
        self.assertEqual(packet[19], 0x99)

    def test_fh_command_and_frame_parser(self):
        cmd = _command(9, "user", "pass", 4, 1, b"data")
        self.assertEqual(len(cmd), 86)
        self.assertEqual(cmd[:5], bytes((0x83, 0x51, 0, 4, 1)))
        self.assertEqual(struct.unpack_from(">H", cmd, 79)[0], 5)

        encoded = b"\0\0\1\xa0" + bytes(12) + struct.pack("<I", 5) + bytes(24) + b"h264!"
        parser = _FhFrames()
        self.assertEqual(parser.feed(encoded[:20]), [])
        self.assertEqual(parser.feed(encoded[20:]), [b"h264!"])


if __name__ == "__main__":
    unittest.main()
