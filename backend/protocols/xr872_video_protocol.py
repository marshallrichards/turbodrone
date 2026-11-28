"""XR872 UDP JPEG video transport."""

import logging
import queue
import socket
import threading

from models.video_frame import VideoFrame
from models.xr872_video_model import XR872VideoModel

logger = logging.getLogger(__name__)


class XR872VideoProtocolAdapter:
    DEFAULT_VIDEO_PORT = 7070
    DEFAULT_CONTROL_PORT = 7080
    VIDEO_START = bytes.fromhex("cc 5a 01 82 02 36 b7")
    VIDEO_STOP = bytes.fromhex("cc 5a 01 82 02 37 b6")

    def __init__(self, drone_ip="192.168.28.1", control_port=7080,
                 video_port=7070, debug=False):
        self.drone_ip = drone_ip
        self.control_port = control_port
        self.video_port = video_port
        self.debug = debug
        self.model = XR872VideoModel()
        self._running = threading.Event()
        self._rx_thread = None
        self._frame_q = queue.Queue(maxsize=2)
        self._pkt_lock = threading.Lock()
        self._pkt_buffer = []
        self._sock = None

    def start(self):
        if self._rx_thread and self._rx_thread.is_alive():
            return
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        self._sock.bind(("", self.video_port))
        self._sock.settimeout(1.0)
        self._running.set()
        self._send_command(self.VIDEO_START)
        self._rx_thread = threading.Thread(target=self._receive, daemon=True, name="XR872VideoRx")
        self._rx_thread.start()

    def _send_command(self, command):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(command, (self.drone_ip, self.control_port))

    def _receive(self):
        while self._running.is_set():
            try:
                packet, _ = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(packet) < 4:
                continue
            with self._pkt_lock:
                self._pkt_buffer.append(packet)
            frame = self.model.ingest_packet(packet)
            if frame is not None:
                if self._frame_q.full():
                    try:
                        self._frame_q.get_nowait()
                    except queue.Empty:
                        pass
                self._frame_q.put_nowait(frame)

    def is_running(self):
        return self._running.is_set() and self._rx_thread is not None and self._rx_thread.is_alive()

    def get_frame(self, timeout=1.0):
        try:
            return self._frame_q.get(timeout=timeout)
        except queue.Empty:
            return None

    def get_packets(self):
        with self._pkt_lock:
            packets, self._pkt_buffer = self._pkt_buffer, []
        return packets

    def stop(self):
        self._running.clear()
        try:
            self._send_command(self.VIDEO_STOP)
        except OSError as exc:
            logger.debug("[xr872-video] stop command failed: %s", exc)
        if self._sock:
            self._sock.close()
        if self._rx_thread and self._rx_thread.is_alive():
            self._rx_thread.join(timeout=1.5)
        self._sock = None
