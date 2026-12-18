import unittest

from models.wifi_uav_rc import WifiUavRcModel
from protocols.wifi_uav_rc_protocol_adapter import WifiUavRcProtocolAdapter
from utils.wifi_uav_variants import get_wifi_uav_capabilities, map_wifi_uav_variant_from_ssid


class WifiUavRcProtocolTests(unittest.TestCase):
    def _adapter(self, variant="fld"):
        adapter = WifiUavRcProtocolAdapter.__new__(WifiUavRcProtocolAdapter)
        adapter._ctr1 = 0
        adapter._ctr2 = 1
        adapter._ctr3 = 2
        adapter.capabilities = get_wifi_uav_capabilities(variant)
        return adapter

    def test_camera_tilt_is_packed_into_extended_command_bits(self):
        model = WifiUavRcModel()
        model.set_camera_tilt_state(1)
        adapter = self._adapter()

        packet = adapter.build_control_packet(model)

        self.assertEqual(packet[24] & 0xC0, 0x40)
        self.assertEqual(packet[36], packet[20] ^ packet[21] ^ packet[22] ^ packet[23] ^ packet[24] ^ packet[25])
        self.assertEqual(model.camera_tilt_state, 0)

    def test_camera_tilt_up_uses_second_ptz_state(self):
        model = WifiUavRcModel()
        model.set_camera_tilt_state(2)
        adapter = self._adapter()

        packet = adapter.build_control_packet(model)

        self.assertEqual(packet[24] & 0xC0, 0x80)

    def test_fld_high_speed_uses_k417_axis_order(self):
        model = WifiUavRcModel()
        model.set_speed_index(2)
        model.yaw = 10
        model.pitch = 255
        model.throttle = 255
        model.roll = 240
        adapter = self._adapter()

        packet = adapter.build_control_packet(model)

        self.assertEqual(packet[20:24], bytes([240, 255, 255, 10]))

    def test_uav_high_speed_uses_app_axis_order(self):
        model = WifiUavRcModel()
        model.set_speed_index(2)
        model.yaw = 10
        model.pitch = 255
        model.throttle = 255
        model.roll = 240
        adapter = self._adapter("uav")

        packet = adapter.build_control_packet(model)

        self.assertEqual(packet[20:24], bytes([10, 255, 255, 240]))

    def test_low_speed_scales_yaw_pitch_roll_but_not_throttle(self):
        model = WifiUavRcModel()
        model.set_speed_index(0)
        model.yaw = 255
        model.pitch = 255
        model.throttle = 255
        model.roll = 255
        adapter = self._adapter()

        packet = adapter.build_control_packet(model)

        self.assertEqual(packet[20:24], bytes([166, 166, 255, 166]))

    def test_short_command_matches_rc_fpv_layout_and_holds_takeoff(self):
        adapter = self._adapter()
        adapter._short_cmd = True
        adapter._short_hold_until = {}
        adapter.request_hello()
        hello = adapter.build_control_packet(WifiUavRcModel())
        self.assertEqual(hello[:2], b"\xef\x02")
        self.assertEqual(hello[8], 0)                      # no fake frame-ack entries
        self.assertEqual(hello[12:19], bytes([1, 0, 0, 0, 1, 0, 0x64]))
        model = WifiUavRcModel()
        model.takeoff_flag = True

        first = adapter.build_control_packet(model)
        second = adapter.build_control_packet(model)  # flag already cleared on the model

        self.assertEqual(first[12:18], bytes([2, 0, 0, 0, 8, 0]))  # one seq counter, len 8
        cmd = first[18:26]
        self.assertEqual((cmd[0], cmd[7]), (0x66, 0x99))
        self.assertEqual(cmd[6], cmd[1] ^ cmd[2] ^ cmd[3] ^ cmd[4] ^ cmd[5])
        self.assertEqual(cmd[5] & 0x01, 0x01)
        self.assertEqual(second[23] & 0x01, 0x01)
        self.assertEqual(first[82:87], bytes([0x32, 0x4B, 0x14, 0x2D, 0]))
        self.assertEqual(adapter.current_user_command(), (3, second[18:26]))

    def test_short_command_holds_gyro_calibration_for_two_seconds(self):
        from unittest import mock
        import protocols.wifi_uav_rc_protocol_adapter as mod

        adapter = self._adapter()
        adapter._short_cmd = True
        adapter._short_hold_until = {}
        model = WifiUavRcModel()
        model.calibrate_gyro()
        flags = lambda pkt: pkt[23]
        with mock.patch.object(mod.time, "monotonic", return_value=100.0):
            self.assertEqual(flags(adapter.build_control_packet(model)) & 0x80, 0x80)
        with mock.patch.object(mod.time, "monotonic", return_value=101.5):  # past the 1 s takeoff hold
            self.assertEqual(flags(adapter.build_control_packet(model)) & 0x80, 0x80)
        with mock.patch.object(mod.time, "monotonic", return_value=102.1):
            self.assertEqual(flags(adapter.build_control_packet(model)) & 0x80, 0)

    def test_short_command_applies_trim_and_reads_it_safely(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"WIFI_UAV_TRIM_ROLL": "-6", "WIFI_UAV_TRIM_PITCH": "99"}):
            self.assertEqual(WifiUavRcProtocolAdapter._read_trim("WIFI_UAV_TRIM_ROLL"), -6)
            self.assertEqual(WifiUavRcProtocolAdapter._read_trim("WIFI_UAV_TRIM_PITCH"), 40)
        with mock.patch.dict(os.environ, {"WIFI_UAV_TRIM_ROLL": "left"}):
            self.assertEqual(WifiUavRcProtocolAdapter._read_trim("WIFI_UAV_TRIM_ROLL"), 0)

        adapter = self._adapter()
        adapter._short_cmd = True
        adapter._short_hold_until = {}
        adapter._trim_roll, adapter._trim_pitch = -6, 5
        cmd = adapter.build_control_packet(WifiUavRcModel())[18:26]
        self.assertEqual((cmd[1], cmd[2]), (128 - 6, 128 + 5))
        self.assertEqual(cmd[6], cmd[1] ^ cmd[2] ^ cmd[3] ^ cmd[4] ^ cmd[5])

    def test_set_trim_clamps_and_changes_live_command(self):
        adapter = self._adapter()
        adapter._short_cmd = True
        adapter._short_hold_until = {}
        self.assertEqual(adapter.set_trim(-3, 99), {"roll": -3, "pitch": 40})
        cmd = adapter.build_control_packet(WifiUavRcModel())[18:26]
        self.assertEqual((cmd[1], cmd[2]), (125, 168))

    def test_video_acks_carry_rc_short_command_and_seq(self):
        from protocols.wifi_uav_video_protocol import WifiUavVideoProtocolAdapter

        rc = self._adapter()
        rc._short_cmd = True
        rc._short_hold_until = {}
        rc.build_control_packet(WifiUavRcModel())
        video = WifiUavVideoProtocolAdapter.__new__(WifiUavVideoProtocolAdapter)
        video._rc_adapter = rc
        video._target_ports = (8800,)
        video._build_ack_slots = lambda fid: []
        video._dbg = lambda *args, **kwargs: None
        sent = []
        video._safe_sendto = lambda payload, port, label: sent.append(payload)

        video._send_frame_request(500)

        seq, cmd = rc.current_user_command()
        for pkt in sent:
            self.assertEqual(int.from_bytes(pkt[12:16], "little"), seq)
            self.assertEqual(pkt[18:26], cmd)

    def test_tc_ack_packet_matches_libuav_tc_layout(self):
        from utils.wifi_uav_packets import build_ack_slot, build_tc_ack_packet, build_tc_ctlmsg_ack

        slot = build_ack_slot(9, 1, b"\xff\xff\xff\xff")
        cmd = bytes([0x66, 0x80, 0x80, 0x80, 0x80, 0x01, 0x01, 0x99])
        pkt = build_tc_ack_packet(7, [slot], cmd)
        self.assertEqual(pkt[:2], b"\xef\x02")
        self.assertEqual(int.from_bytes(pkt[2:4], "little"), len(pkt))
        self.assertEqual(pkt[4:9], bytes([2, 2, 0, 1, 1]))
        self.assertEqual(int.from_bytes(pkt[12:16], "little"), 7)
        self.assertEqual(pkt[16:24], cmd)                       # no length prefix
        self.assertEqual(pkt[24:32], bytes([0x32, 0x4B, 0x14, 0x2D, 0, 0, 0, 0]))
        self.assertEqual(pkt[32:], slot)
        self.assertEqual(len(build_tc_ack_packet(0, [])), 32)
        self.assertEqual(build_tc_ctlmsg_ack(5), bytes([0xEF, 0x08, 0x08, 0x00, 5, 0, 0, 0]))

    def test_video_switches_to_tc_from_camera_status_and_acks_ctlmsg(self):
        from protocols.wifi_uav_video_protocol import WifiUavVideoProtocolAdapter

        rc = self._adapter()
        rc._short_cmd = True
        rc._short_hold_until = {}
        video = WifiUavVideoProtocolAdapter.__new__(WifiUavVideoProtocolAdapter)
        video._rc_adapter = rc
        video._target_ports = (8800,)
        video._build_ack_slots = lambda fid: []
        video._dbg = lambda *args, **kwargs: None
        sent = []
        video._safe_sendto = lambda payload, port, label: sent.append(payload)
        video._parse_fragment_header = lambda payload: None

        frag = bytearray(56)
        frag[0:2] = b"\x93\x01"
        frag[52:54] = b"\x01\x00"
        video.handle_payload(bytes(frag))
        self.assertTrue(video._tc_mode)
        self.assertTrue(rc._tc_mode)

        rc_pkt = rc.build_control_packet(WifiUavRcModel())
        self.assertEqual(len(rc_pkt), 32)
        self.assertEqual(rc_pkt[16], 0x66)

        video._send_frame_request(3)
        seq, cmd = rc.current_user_command()
        self.assertEqual(int.from_bytes(sent[-1][12:16], "little"), seq)
        self.assertEqual(sent[-1][16:24], cmd)

        ctl = b"\x93\x04\x10\x00" + (42).to_bytes(4, "little") + bytes(8)
        video.handle_payload(ctl)
        self.assertEqual(sent[-1], bytes([0xEF, 0x08, 0x08, 0x00, 42, 0, 0, 0]))

    def test_gl_camera_status_keeps_gl_format(self):
        from protocols.wifi_uav_video_protocol import WifiUavVideoProtocolAdapter

        video = WifiUavVideoProtocolAdapter.__new__(WifiUavVideoProtocolAdapter)
        video._parse_fragment_header = lambda payload: None
        frag = bytearray(56)
        frag[0:2] = b"\x93\x01"
        frag[52:54] = b"\x01\x01"
        video.handle_payload(bytes(frag))
        self.assertFalse(video._tc_mode)

    def test_flow_ssids_use_legacy_compatible_default_variant(self):
        self.assertEqual(map_wifi_uav_variant_from_ssid("FLOW_123456"), "fld")
        self.assertEqual(map_wifi_uav_variant_from_ssid("FlOW_123456"), "fld")


if __name__ == "__main__":
    unittest.main()
