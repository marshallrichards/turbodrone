"""XR872 RC packet encoder and UDP transport."""

import logging
import socket

from protocols.base_protocol_adapter import BaseProtocolAdapter

logger = logging.getLogger(__name__)


class XR872RcProtocolAdapter(BaseProtocolAdapter):
    DEFAULT_CONTROL_PORT = 7080
    START_MARKER = 0x66
    END_MARKER = 0x99
    LENGTH = 0x14

    def __init__(self, drone_ip="192.168.28.1", control_port=7080):
        self.drone_ip = drone_ip
        self.control_port = control_port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("", control_port))
        self.debug_packets = False
        self.packet_counter = 0

    def build_control_packet(self, model):
        packet = bytearray(20)
        packet[0:2] = bytes((self.START_MARKER, self.LENGTH))
        # Stock OpticalFlowDroneProtocol sends signed percentage controls
        # centred on 128 and scaled to +/-128.
        packet[2] = self._axis(model.roll)
        packet[3] = self._axis(model.pitch)
        packet[4] = self._axis(model.throttle)
        packet[5] = self._axis(model.yaw)
        flags = 0
        if model.takeoff_flag or model.land_flag:
            flags |= 0x01
        if model.stop_flag:
            flags |= 0x02
        if model.calibration_flag:
            flags |= 0x04
        packet[6] = flags
        packet[7] = (0x01 if model.headless_flag else 0) | 0x02
        packet[10:14] = bytes((128, 128, 128, 128))
        for value in packet[2:18]:
            packet[18] ^= value
        packet[19] = self.END_MARKER
        model.takeoff_flag = model.land_flag = model.stop_flag = model.calibration_flag = False
        return bytes(packet)

    def send_control_packet(self, packet):
        try:
            self.sock.sendto(packet, (self.drone_ip, self.control_port))
        except OSError as exc:
            logger.debug("[xr872-rc] send failed: %s", exc)
            return
        if self.debug_packets:
            self.packet_counter += 1
            logger.debug("[xr872-rc] #%05d %s", self.packet_counter, packet.hex(" "))

    def stop(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def toggle_debug(self):
        self.debug_packets = not self.debug_packets
        return self.debug_packets

    @staticmethod
    def _axis(value):
        # Match the app: (control / 100 * 128) + 128, with axes in [0,255].
        return max(0, min(255, int(value)))
