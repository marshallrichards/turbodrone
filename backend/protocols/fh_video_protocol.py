"""Portable FH login, preview and H.264 to JPEG video adapter."""

from __future__ import annotations

import logging
import os
import queue
import shutil
import socket
import struct
import subprocess
import threading

from models.video_frame import VideoFrame

logger = logging.getLogger(__name__)

HEADER_LEN = 0x51
FRAME_HEADER_SIZE = 0x2C
FRAME_MARKERS = {0xA0, 0xA1, 0xA2, 0xA4, 0xA5}


def _aes(key):
    try:
        from Crypto.Cipher import AES
    except ImportError as exc:
        raise RuntimeError("FH support requires pycryptodome; install backend requirements") from exc
    return AES.new(key[:16].ljust(16, b"\0"), AES.MODE_ECB)


def _seal(payload, key):
    padded_len = (len(payload) + 15) // 16 * 16
    encrypted = _aes(key).encrypt(payload.ljust(padded_len, b"\0"))
    return b"IT" + struct.pack("<II", len(encrypted) + 4, len(payload)) + encrypted


def _read_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError("FH socket closed during message")
        data.extend(chunk)
    return bytes(data)


def _recv_message(sock, key):
    prefix = _read_exact(sock, 6)
    if prefix[:2] != b"IT":
        raise ValueError("invalid FH message prefix")
    body_len = struct.unpack_from("<I", prefix, 2)[0]
    if body_len < 4 or body_len > 8 * 1024 * 1024:
        raise ValueError("invalid FH message length")
    envelope = prefix + _read_exact(sock, body_len)
    _, clear_len = struct.unpack_from("<II", envelope, 2)
    encrypted = envelope[10:]
    if len(encrypted) % 16 or clear_len > len(encrypted):
        raise ValueError("invalid FH encrypted payload")
    return _aes(key).decrypt(encrypted)[:clear_len]


def _fixed_ascii(value, size):
    encoded = value.encode("ascii")
    if len(encoded) >= size:
        raise ValueError(f"FH credential exceeds {size - 1} bytes")
    return encoded.ljust(size, b"\0")


def _command(opcode, username, password, param7, param8, payload=b""):
    packet = bytearray(HEADER_LEN + 1 + len(payload))
    packet[:5] = bytes((opcode & 255, HEADER_LEN, 0, param7 & 255, param8 & 255))
    packet[10:42] = _fixed_ascii(username, 32)
    packet[42:78] = _fixed_ascii(password, 36)
    struct.pack_into("<H", packet, 79, len(payload) + 1)
    packet[82:] = payload
    return bytes(packet)


def _check_reply(packet, param7, param8):
    if len(packet) < HEADER_LEN:
        raise ValueError("short FH reply")
    if packet[3] != param7 or packet[4] != ((param8 + 1) & 255):
        raise ValueError("FH reply does not match request")
    if packet[5]:
        raise RuntimeError(
            f"FH command {param7:#04x}/{param8:#04x} status 0x{packet[5]:02x}"
        )
    # The native client applies device-specific byte swapping after receive;
    # login replies can arrive without that converter, while device replies
    # use the converted form. Accept either representation and validate it
    # against the actual message size.
    lengths = (
        struct.unpack_from(">H", packet, 79)[0],
        struct.unpack_from("<H", packet, 79)[0],
    )
    if len(packet) <= HEADER_LEN + 1 and min(lengths) <= 1:
        return b""
    for length in lengths:
        if length >= 1 and HEADER_LEN + length <= len(packet):
            return packet[82:HEADER_LEN + length]
    raise ValueError(
        f"invalid FH reply payload length (BE={lengths[0]}, LE={lengths[1]}, "
        f"packet={len(packet)} bytes)"
    )


class _FhFrames:
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer.extend(data)
        frames = []
        while True:
            start = -1
            for pos in range(max(0, len(self.buffer) - 3)):
                if self.buffer[pos:pos + 3] == b"\0\0\1" and self.buffer[pos + 3] in FRAME_MARKERS:
                    start = pos
                    break
            if start < 0:
                del self.buffer[:-min(len(self.buffer), 3)]
                break
            if start:
                del self.buffer[:start]
            if len(self.buffer) < FRAME_HEADER_SIZE:
                break
            size = struct.unpack_from("<I", self.buffer, 16)[0]
            if size <= 0 or size > 8 * 1024 * 1024:
                del self.buffer[0]
                continue
            total = FRAME_HEADER_SIZE + size
            if len(self.buffer) < total:
                break
            frames.append(bytes(self.buffer[FRAME_HEADER_SIZE:total]))
            del self.buffer[:total]
        return frames


class FhVideoProtocolAdapter:
    DEFAULT_IP = "172.19.10.1"
    DEFAULT_PORT = 8866

    def __init__(self, drone_ip=DEFAULT_IP, control_port=DEFAULT_PORT, video_port=0,
                 username="guanxukeji", password="gxrdw60", aes_key="guanxukj@fh8620.",
                 encoder_id=2, device_type=9, transport_mode=0, timeout=5.0,
                 stream_timeout=15.0, ffmpeg="ffmpeg", debug=False):
        self.drone_ip = drone_ip
        self.control_port = int(control_port)
        self.video_port = video_port
        self.username = username
        self.password = password
        self.key = aes_key.encode("ascii")
        self.encoder_id = int(encoder_id)
        self.device_type = int(device_type)
        self.transport_mode = int(transport_mode)
        self.timeout = float(timeout)
        self.stream_timeout = float(stream_timeout)
        self.ffmpeg = ffmpeg
        self.debug = debug
        self._running = threading.Event()
        self._frame_q = queue.Queue(maxsize=2)
        self._pkt_lock = threading.Lock()
        self._pkt_buffer = []
        self._control_sock = None
        self._control_lock = threading.Lock()
        self._rc_adapter = None
        self._stream_sock = None
        self._decoder = None
        self._rx_thread = None
        self._jpeg_thread = None
        self._decoder_lock = threading.Lock()
        self._frame_id = 0

    def start(self):
        executable = shutil.which(self.ffmpeg)
        if not executable:
            raise RuntimeError("ffmpeg is required to decode FH H.264 for TurboDrone")
        self._control_sock = socket.create_connection((self.drone_ip, self.control_port), self.timeout)
        self._control_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self._control_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._control_sock.settimeout(self.timeout)
        self._control_sock.sendall(_seal(_command(0xFF, self.username, self.password, 1, 1), self.key))
        _check_reply(_recv_message(self._control_sock, self.key), 1, 1)

        if self._rc_adapter is not None and os.getenv("FH_ENABLE_RC", "false").lower() in ("1", "true", "yes", "on"):
            try:
                self._rc_adapter.start_transport(self)
            except Exception as exc:
                logger.warning("[fh-rc] serial transport failed to start: %s", exc)

        self._stream_sock = socket.create_connection((self.drone_ip, self.control_port), self.timeout)
        self._stream_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self._stream_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        payload = bytearray(11)
        payload[0] = self.encoder_id & 255
        payload[1] = 1
        struct.pack_into("<H", payload, 2, self.transport_mode & 0xFFFF)
        struct.pack_into("<I", payload, 6, self._stream_sock.fileno() & 0xFFFFFFFF)
        payload[10] = 1
        self._stream_sock.settimeout(self.timeout)
        self._stream_sock.sendall(_seal(_command(self.device_type, self.username, self.password, 4, 1, bytes(payload)), self.key))
        _check_reply(_recv_message(self._stream_sock, self.key), 4, 1)
        self._stream_sock.settimeout(self.stream_timeout)

        self._decoder = subprocess.Popen(
            [executable, "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer",
             "-flags", "low_delay", "-f", "h264", "-i", "pipe:0", "-an", "-q:v", "5",
             "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
        self._running.set()
        self._jpeg_thread = threading.Thread(target=self._read_jpegs, daemon=True, name="FHJpegReader")
        self._rx_thread = threading.Thread(target=self._receive, daemon=True, name="FHStreamReader")
        self._jpeg_thread.start()
        self._rx_thread.start()

    def _receive(self):
        parser = _FhFrames()
        try:
            while self._running.is_set():
                chunk = self._stream_sock.recv(64 * 1024)
                if not chunk:
                    break
                with self._pkt_lock:
                    self._pkt_buffer.append(chunk)
                for encoded in parser.feed(chunk):
                    if self._decoder is None or self._decoder.stdin is None:
                        break
                    with self._decoder_lock:
                        self._decoder.stdin.write(encoded)
        except (OSError, ConnectionError, BrokenPipeError) as exc:
            if self._running.is_set():
                logger.warning("[fh-video] stream ended: %s", exc)
        finally:
            self._running.clear()

    def _read_jpegs(self):
        pending = bytearray()
        stream = self._decoder.stdout
        while self._running.is_set() and stream is not None:
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            pending.extend(chunk)
            while True:
                start = pending.find(b"\xff\xd8")
                if start < 0:
                    pending[:] = pending[-1:]
                    break
                end = pending.find(b"\xff\xd9", start + 2)
                if end < 0:
                    if start:
                        del pending[:start]
                    break
                jpeg = bytes(pending[start:end + 2])
                del pending[:end + 2]
                self._frame_id += 1
                frame = VideoFrame(self._frame_id, jpeg, "jpeg")
                if self._frame_q.full():
                    try:
                        self._frame_q.get_nowait()
                    except queue.Empty:
                        pass
                self._frame_q.put_nowait(frame)

    def is_running(self):
        return self._running.is_set() and self._rx_thread is not None and self._rx_thread.is_alive()

    def set_rc_adapter(self, rc_adapter):
        self._rc_adapter = rc_adapter

    def exchange_control_command(self, param7, param8, payload=b""):
        """Send a request over the authenticated FH command socket and read its reply."""
        if self._control_sock is None:
            raise RuntimeError("FH control channel is not connected")
        request = _command(self.device_type, self.username, self.password,
                           param7, param8, payload)
        with self._control_lock:
            self._control_sock.sendall(_seal(request, self.key))
            reply = _recv_message(self._control_sock, self.key)
        return _check_reply(reply, param7, param8)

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
        if self._control_sock:
            try:
                self._control_sock.settimeout(1.0)
            except OSError:
                pass
            if self._rc_adapter is not None:
                try:
                    self._rc_adapter.stop_transport(self)
                except (OSError, ValueError, RuntimeError, ConnectionError):
                    pass
            try:
                payload = struct.pack("<I", self._stream_sock.fileno() & 0xFFFFFFFF) if self._stream_sock else b""
                request = _command(self.device_type, self.username, self.password, 4, 3, payload)
                with self._control_lock:
                    self._control_sock.sendall(_seal(request, self.key))
                    _check_reply(_recv_message(self._control_sock, self.key), 4, 3)
            except (OSError, ValueError, RuntimeError, ConnectionError):
                pass
        for sock in (self._stream_sock, self._control_sock):
            if sock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
        self._stream_sock = self._control_sock = None
        if self._decoder:
            if self._decoder.stdin:
                try:
                    self._decoder.stdin.close()
                except OSError:
                    pass
            try:
                self._decoder.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._decoder.terminate()
                try:
                    self._decoder.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self._decoder.kill()
            self._decoder = None
        for thread in (self._rx_thread, self._jpeg_thread):
            if thread and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=1)
