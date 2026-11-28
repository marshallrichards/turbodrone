"""FH optical-flow control packets and portable FH serial transport."""

import logging
import socket
import struct

from protocols.base_protocol_adapter import BaseProtocolAdapter

logger = logging.getLogger(__name__)


class FhRcProtocolAdapter(BaseProtocolAdapter):
    SERIAL_PORT_BASE = 0x227E
    SERIAL_CONFIG_PARAM7 = 0x02
    SERIAL_CONFIG_PARAM8 = 0x07
    SERIAL_START = 0x0F
    SERIAL_WRITE = 0x07
    SERIAL_STOP = 0x11

    def __init__(self, serial_sender=None, serial_port=1):
        self.serial_sender = serial_sender
        self.serial_port = int(serial_port)
        self._udp_sock = None
        self._video_protocol = None
        self._remote_port = None
        self.debug_packets = False
        self.packet_counter = 0

    def start_transport(self, video_protocol):
        """Open the FH serial-over-UDP channel through the authenticated session."""
        if self.serial_sender is not None or self._udp_sock is not None:
            return

        udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # The native Dev83 and Dev62 clients bind around 0x227e and 0x21ac.
            # Use the matching block where available, and report our port to FH.
            port_base = 0x21AC if video_protocol.device_type == 8 else self.SERIAL_PORT_BASE
            for local_port in range(port_base, port_base + 128):
                try:
                    udp_sock.bind(("", local_port))
                    break
                except OSError:
                    continue
            else:
                udp_sock.bind(("", 0))

            local_port = udp_sock.getsockname()[1]
            # FHRxTxCommunicator configures FHNP_SerialPort_t before opening
            # serial. Native SetDevConfig(type=12) serializes it as a 20-byte
            # command payload (baud, data bits, stop bits, parity, flow ctrl).
            serial_config = bytearray(20)
            struct.pack_into("<I", serial_config, 0, 115200)
            serial_config[4] = 8
            serial_config[8] = 1
            video_protocol.exchange_control_command(
                self.SERIAL_CONFIG_PARAM7,
                self.SERIAL_CONFIG_PARAM8,
                bytes(serial_config),
            )

            request = struct.pack("<IHH", self.serial_port, local_port, 1)
            response = video_protocol.exchange_control_command(
                0x0E, self.SERIAL_START, request
            )
            if len(response) != 2:
                raise RuntimeError(
                    f"FH serial start returned {len(response)} bytes; expected a UDP port"
                )
            remote_port = struct.unpack("<H", response)[0]
            if remote_port == 0:
                raise RuntimeError("FH serial start returned UDP port 0")
        except Exception:
            udp_sock.close()
            raise

        self._udp_sock = udp_sock
        self._remote_port = remote_port
        self._video_protocol = video_protocol
        self.serial_sender = self._send_udp
        logger.info(
            "[fh-rc] serial UDP transport ready (local port %s, drone port %s)",
            local_port, remote_port,
        )

    def _send_udp(self, packet):
        if self._udp_sock is None or self._remote_port is None:
            raise RuntimeError("FH serial UDP transport is not connected")
        self._udp_sock.sendto(packet, (self._video_protocol.drone_ip, self._remote_port))

    def stop_transport(self, video_protocol):
        if self._udp_sock is None:
            return
        local_port = self._udp_sock.getsockname()[1]
        payload = struct.pack("<IHH", self.serial_port, local_port, 1)
        try:
            video_protocol.exchange_control_command(
                0x0E, self.SERIAL_STOP, payload
            )
        finally:
            self._udp_sock.close()
            self._udp_sock = None
            self._remote_port = None
            self._video_protocol = None
            self.serial_sender = None

    def build_control_packet(self, model):
        packet = bytearray(20)
        packet[0:2] = b"\x66\x14"
        for index, axis in zip((2, 3, 4, 5),
                               (model.roll, model.pitch, model.throttle, model.yaw)):
            packet[index] = max(0, min(255, int((axis / 100.0) * 128 + 128)))
        flags = 0x01 if model.takeoff_flag or model.land_flag else 0
        flags |= 0x02 if model.stop_flag else 0
        flags |= 0x04 if model.calibration_flag else 0
        packet[6] = flags
        packet[7] = (1 if model.headless_flag else 0) | 0x02
        packet[10:14] = bytes((128, 128, 128, 128))
        for value in packet[2:18]:
            packet[18] ^= value
        packet[19] = 0x99
        model.takeoff_flag = model.land_flag = model.stop_flag = model.calibration_flag = False
        return bytes(packet)

    def send_control_packet(self, packet):
        if self.serial_sender is None:
            raise RuntimeError("FH serial transport has not been started")
        self.serial_sender(packet)
        if self.debug_packets:
            self.packet_counter += 1
            logger.debug("[fh-rc] #%05d %s", self.packet_counter, packet.hex(" "))

    def toggle_debug(self):
        self.debug_packets = not self.debug_packets
        return self.debug_packets
