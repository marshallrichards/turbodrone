import os
import logging
import socket
import queue
import threading
import time
from typing import Optional

from models.video_frame import VideoFrame
from protocols.base_video_protocol import BaseVideoProtocolAdapter
from utils.wifi_uav_ack_state import WifiUavAckState
from utils.wifi_uav_packets import (
    START_STREAM,
    build_native_ack_packet,
    build_tc_ack_packet,
    build_tc_ctlmsg_ack,
)
from utils.wifi_uav_jpeg import generate_jpeg_headers, EOI
from utils.wifi_uav_variants import get_wifi_uav_capabilities

logger = logging.getLogger(__name__)


class WifiUavVideoProtocolAdapter(BaseVideoProtocolAdapter):
    """
    Protocol adapter for the inexpensive "WiFi UAV" drones.

    Differences to the S2x family:
      • A single duplex UDP socket is used for tx/rx.
      • The drone stops streaming unless it receives two custom
        *frame-request* packets (REQUEST_A / REQUEST_B) for every JPEG.
      • Each UDP datagram has a 56-byte proprietary header that must be
        stripped; the JPEG SOI/APPx headers are completely absent and are
        generated on the client.
    """

    DEFAULT_DRONE_IP = "192.168.169.1"

    REQUEST_A_OFFSETS = (12, 13)          # two-byte LE frame counter
    REQUEST_B_OFFSETS = (12, 13, 88, 89, 107, 108)

    FRAME_TIMEOUT = 0.08          # 80 ms without a full frame → retry sooner
    MAX_RETRIES = 3              # allow one more retry for first-frame reliability
    WATCHDOG_SLEEP = 0.05          # 50 ms between watchdog checks
    INITIAL_STREAM_TIMEOUT = 8.0  # give warmup some time before forcing restart
    LINK_STALL_TIMEOUT = 4.0      # no packets for this long -> recreate adapter

    # ------------------------------------------------------------------ #
    # life-cycle helpers
    # ------------------------------------------------------------------ #
    def __init__(
        self,
        drone_ip: str = DEFAULT_DRONE_IP,
        control_port: int = 8800,
        video_port: int = 8800,
        jpeg_width: int = 640,
        jpeg_height: int = 360,
        components: int = 3,
        *,
        variant: str = "auto",
        debug: bool = False,
    ):
        super().__init__(drone_ip, control_port, video_port)

        self.variant = (variant or "auto").strip().lower()
        self.capabilities = get_wifi_uav_capabilities(self.variant)
        self.debug = debug or logger.isEnabledFor(logging.DEBUG)
        self._dbg = logger.debug if self.debug else (lambda *a, **k: None)
        self._sock_lock = threading.Lock()
        self._pkt_lock = threading.Lock()
        self._pkt_buffer: list[bytes] = []
        self._warmup_stop = threading.Event()
        self._warmup_thread: Optional[threading.Thread] = None
        self._rx_thread: Optional[threading.Thread] = None
        self._target_ports = self._resolve_target_ports(control_port)

        self._sock = self._create_duplex_socket()

        # Pre-built JPEG header (SOI + quant tables + SOF0 + …)
        self._jpeg_header = generate_jpeg_headers(jpeg_width, jpeg_height, components)

        # State for the current frame being assembled
        # If I send 0 it sends 1, starting with 1 is more reliable.
        self._current_fid: int = 1
        self._ack_state = WifiUavAckState()
        self._last_req_ts = time.time()
        self._last_rx_ts = time.time()
        self._stream_started = False
        self._tc_mode: Optional[bool] = None  # decided from camera status bytes 52/53 of the first fragment
        self._started_once = False
        self._logged_initial_timeout = False

        # Stats
        self.frames_ok = 0
        self.frames_dropped = 0
        self._dbg(f"[init] adapter ready (control:{control_port}  video:{video_port})")
        if self.capabilities.transport == "uav_dual_port":
            logger.info("[wifi-uav] UAV/FLOW variant selected; probing UDP ports %s", self._target_ports)

        # Watchdog for per-frame timeouts
        self._running = True
        self._watchdog = threading.Thread(
            target=self._watchdog_loop, daemon=True, name="FrameWatchdog"
        )
        self._watchdog.start()

        self._retry_cnt       = 0          # retries for *current* frame
        self._had_retry       = False      # did we already retry this frame?
        self.retry_attempts   = 0          # global counter
        self.retry_successes  = 0          # global counter

        self._dbg(f"Main UDP socket created, listening on *:{self._sock.getsockname()[1]}")

    # ------------------------------------------------------------------ #
    # disable keep-alive – one start command is enough for this drone
    # ------------------------------------------------------------------ #
    def start_keepalive(self, interval: float = 1.0) -> None:  # type: ignore[override]
        return

    def stop_keepalive(self) -> None:  # type: ignore[override]
        return

    # ------------------------------------------------------------------ #
    # Base-class hooks
    # ------------------------------------------------------------------ #
    def create_receiver_socket(self) -> socket.socket:
        return self._sock

    def send_start_command(self) -> None:
        for port in self._target_ports:
            self._safe_sendto(START_STREAM, port, "START_STREAM")
        self._dbg("[wifi-uav] START_STREAM sent to %s", self._target_ports)

    def handle_payload(self, payload: bytes) -> Optional[VideoFrame]:
        """
        Collect slices belonging to the requested frame.

        Native packet layout:
        byte 0        : 0x93
        byte 1        : message type; 0x01 means JPEG fragment
        bytes 2..3    : total packet length
        bytes 8..15   : image sequence
        bytes 32..35  : fragment index
        bytes 36..39  : fragment count
        bytes 56+     : JPEG payload
        """
        if len(payload) >= 8 and payload[0] == 0x93 and payload[1] == 0x04:
            if getattr(self, "_tc_mode", None):  # TC acks every drone control/status message
                seq = int.from_bytes(payload[4:8], "little")
                for port in self._target_ports:
                    self._safe_sendto(build_tc_ctlmsg_ack(seq), port, f"CTL_ACK seq={seq}")
            return None
        if getattr(self, "_tc_mode", None) is None and len(payload) >= 56 and payload[:2] == b"\x93\x01":
            self._set_tc_mode(not (payload[52] == 1 and payload[53] == 1), payload[52:54])

        parsed = self._parse_fragment_header(payload)
        if parsed is None:
            return None

        frame_id, frag_id, fragment_total, frame_body_len, quality, jpeg_payload = parsed
        self._stream_started = True
        self._last_rx_ts = time.time()
        self._retry_cnt = 0

        # resynchronise if the drone skipped ahead
        if frame_id != self._current_fid:
            self.frames_dropped += 1
            self._dbg(f"⚠ skip   expected {self._current_fid:04x} "
                      f"got {frame_id:04x}")
            self._current_fid = frame_id

        slot = self._ack_state.ingest_fragment(
            frame_id,
            frag_id,
            fragment_total,
            jpeg_payload,
            frame_body_len=frame_body_len,
            quality=quality,
        )
        self._dbg(f"← FID:{frame_id:04x} FRAG:{frag_id:04x}")

        if slot is None:
            received = len(self._ack_state._slot_for_seq(frame_id).received_fragments)
            if fragment_total > 0:
                missing = fragment_total - received
                self._dbg(
                    f"⚠ incomplete FID:{frame_id:04x} "
                    f"missing {missing} fragment(s); waiting for retry"
                )
            else:
                self._dbg(
                    f"⚠ incomplete FID:{frame_id:04x} "
                    f"received {received} fragment(s); waiting for tail"
                )
            return None

        # Only emit a frame once every fragment up to the announced tail exists.
        jpeg = self._jpeg_header + slot.ordered_payload() + EOI
        frame = VideoFrame(frame_id=frame_id, data=jpeg)

        self.frames_ok += 1
        if self.frames_ok == 1 and hasattr(getattr(self, "_rc_adapter", None), "request_hello"):
            self._rc_adapter.request_hello()  # native UAV.picData sends {100} on the first frame

        # ── was this frame finished thanks to a retry? ───────────
        if self._had_retry:
            self.retry_successes += 1
            self._dbg(f"✓ recovery! {frame_id:04x}  "
                      f"SUC:{self.retry_successes}  "
                      f"ATT:{self.retry_attempts}")
            self._had_retry = False
        # ──────────────────────────────────────────────────────────────

        self._dbg(f"✓ {frame_id:04x} ({slot.fragment_total} frags)  "
                  f"OK:{self.frames_ok}  DROP:{self.frames_dropped}")

        # prepare next iteration
        self._ack_state.mark_delivered(frame_id)
        self._send_frame_request(frame_id)            # ask for next
        self._current_fid = frame_id + 1
        self._last_rx_ts = self._last_req_ts = time.time()

        return frame

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _warmup_loop(self) -> None:
        """During warmup, periodically resend START_STREAM + frame request
        until the first frame is observed, then exit."""
        while getattr(self, "_first_frame", False) and not self._warmup_stop.is_set():
            try:
                self.send_start_command()
                # Ask for the previous frame id; the drone will respond with next
                self._send_frame_request(max(0, self._current_fid - 1))
            except Exception:
                pass
            self._warmup_stop.wait(0.2)
    def _set_tc_mode(self, tc: bool, status: bytes) -> None:
        # Same rule as GL handle_mcu_msg_frag(): camera status != 01 01 -> device type 10 (TC library).
        forced = os.getenv("WIFI_UAV_ACK", "").strip().lower()
        if forced in ("tc", "gl"):
            tc = forced == "tc"
        self._tc_mode = tc
        rc = getattr(self, "_rc_adapter", None)
        if rc is not None:
            rc._tc_mode = tc
        print(f"[wifi-uav] camera status bytes 52/53 = {status.hex(' ')} -> {'TC' if tc else 'GL'} ack format"
              + (f" (forced by WIFI_UAV_ACK={forced})" if forced in ('tc', 'gl') else ""), flush=True)

    def _send_frame_request(self, frame_id: int) -> None:
        command_seq = frame_id & 0xFFFFFFFF
        command_kw = {}
        # Short-command RC (RC FPV drones): carry the RC adapter's latest user
        # message and its own seq, like native build_send_ack(), not a neutral one.
        current = getattr(getattr(self, "_rc_adapter", None), "current_user_command", lambda: None)()
        if current is not None:
            command_seq, command_kw["command"] = current

        build = build_native_ack_packet
        if getattr(self, "_tc_mode", None):
            # TC firmware: 8-byte command field; native leaves seq 0 until a command exists.
            build = build_tc_ack_packet
            if current is None or len(current[1]) > 8:
                command_seq, command_kw = 0, {}
        rqst_a = build(command_seq, [], **command_kw)
        rqst_b = build(command_seq, self._build_ack_slots(frame_id), **command_kw)

        for port in self._target_ports:
            self._safe_sendto(rqst_a, port, f"REQ_A frame={frame_id}")
            self._safe_sendto(rqst_b, port, f"REQ_B frame={frame_id}")
        self._last_req_ts = time.time()
        self._dbg("→ REQ %04x to %s", frame_id, self._target_ports)

    def _safe_sendto(self, payload: bytes, port: int, label: str) -> bool:
        try:
            self._sock.sendto(payload, (self.drone_ip, port))
            return True
        except TimeoutError as exc:
            logger.warning("[wifi-uav] UDP send timeout for %s to %s:%s: %s", label, self.drone_ip, port, exc)
        except OSError as exc:
            logger.warning("[wifi-uav] UDP send failed for %s to %s:%s: %s", label, self.drone_ip, port, exc)
        return False

    def _build_ack_slots(self, seq: int) -> list[bytes]:
        return self._ack_state.build_ack_slots(seq)

    def _parse_fragment_header(self, payload: bytes) -> Optional[tuple[int, int, int, int, int, bytes]]:
        if len(payload) < 56 or payload[0] != 0x93 or payload[1] != 0x01:
            return None

        declared_len = int.from_bytes(payload[2:4], "little")
        native_layout = declared_len == len(payload)
        if native_layout:
            frame_id = int.from_bytes(payload[8:16], "little")
            frag_id = int.from_bytes(payload[32:36], "little")
            fragment_total = int.from_bytes(payload[36:40], "little")
            frame_body_len = int.from_bytes(payload[40:44], "little")
            quality = payload[48]
            if fragment_total > 0 and frag_id < fragment_total:
                return frame_id, frag_id, fragment_total, frame_body_len, quality, payload[56:]

        # Compatibility fallback for older captures/comments that only used
        # 16-bit counters and inferred the last fragment from packet length.
        frame_id = int.from_bytes(payload[16:18], "little")
        frag_id = int.from_bytes(payload[32:34], "little")
        # Legacy packets only reveal the total when the tail fragment arrives.
        fragment_total = frag_id + 1 if payload[2] != 0x38 else 0
        return frame_id, frag_id, fragment_total, 0, 0, payload[56:]

    def _resolve_target_ports(self, control_port: int) -> tuple[int, ...]:
        """
        The native UAVSDK starts the legacy backend on 8800 and the BL618
        backend on 8801. For the explicit UAV/FLOW variant, probe both just as
        nativeStart() does. The FLD/legacy path keeps the single-port behavior.
        """
        if self.capabilities.transport == "uav_dual_port":
            return (control_port, control_port + 1)
        return (control_port,)

    def _create_duplex_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", 0))          # let OS choose a free local port
        sock.settimeout(1.0)
        self._dbg(f"Main UDP socket created, listening on *:{sock.getsockname()[1]}")
        return sock

    def get_receiver_socket(self) -> socket.socket:
        """Returns the main socket for the receiver thread to use."""
        with self._sock_lock:
            return self._sock

    def set_rc_adapter(self, rc_adapter) -> None:
        """Provide the RC adapter with our shared UDP socket."""
        self._rc_adapter = rc_adapter
        if getattr(self, "_tc_mode", None) is not None:
            rc_adapter._tc_mode = self._tc_mode
        try:
            rc_adapter.set_socket(self._sock)
            self._dbg("[wifi-uav] RC adapter socket shared")
        except Exception:
            # If the RC adapter is not ready or doesn't support socket injection,
            # ignore and continue – the receiver loop will still function.
            pass

    # ------------------------------------------------------------------ #
    # Receiver thread API expected by VideoReceiverService
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        if hasattr(self, "_rx_thread") and self._rx_thread and self._rx_thread.is_alive():
            return
        # Small frame buffer; upstream will drop if slow
        self._frame_q: "queue.Queue[VideoFrame]" = queue.Queue(maxsize=2)
        self._last_rx_ts = time.time()
        with self._pkt_lock:
            self._pkt_buffer = []

        def _rx_loop() -> None:
            sock = self.get_receiver_socket()
            while self._running:
                try:
                    payload = self.recv_from_socket(sock)
                    if not payload:
                        continue
                    # Collect raw packet bytes for optional dumping
                    with self._pkt_lock:
                        self._pkt_buffer.append(payload)
                    # Try to assemble a frame
                    frame = self.handle_payload(payload)
                    if frame is not None:
                        try:
                            self._frame_q.put(frame, timeout=0.2)
                        except queue.Full:
                            # Drop frame if consumer is slow
                            pass
                except OSError:
                    # Socket likely closed during stop(); exit loop
                    break
                except Exception as e:
                    self._dbg(f"[wifi-uav] rx error: {e}")
                    continue

        self._rx_thread = threading.Thread(target=_rx_loop, daemon=True, name="WifiUavVideoRx")
        self._rx_thread.start()

        if not self._started_once:
            self._started_once = True
            # Kick off the stream only after the receiver is already draining
            # the UDP socket. K417 responds very quickly and can otherwise dump
            # the first frame burst before the RX loop is active.
            self.send_start_command()
            self._send_frame_request(0)
            self._first_frame = True
            self._warmup_thread = threading.Thread(
                target=self._warmup_loop,
                daemon=True,
                name="Warmup",
            )
            self._warmup_thread.start()

    def is_running(self) -> bool:
        rx_thread = getattr(self, "_rx_thread", None)
        if not (self._running and rx_thread and rx_thread.is_alive()):
            return False

        now = time.time()
        if self._stream_started:
            return (now - self._last_rx_ts) < self.LINK_STALL_TIMEOUT

        initial_alive = (now - self._last_rx_ts) < self.INITIAL_STREAM_TIMEOUT
        if not initial_alive and not self._logged_initial_timeout:
            self._logged_initial_timeout = True
            logger.warning(
                "[wifi-uav] No initial video packets received after %.1fs "
                "(variant=%s, target_ports=%s, local_port=%s)",
                self.INITIAL_STREAM_TIMEOUT,
                self.variant,
                self._target_ports,
                self._sock.getsockname()[1],
            )
        return initial_alive

    def get_frame(self, timeout: float = 1.0) -> Optional[VideoFrame]:
        try:
            frame = self._frame_q.get(timeout=timeout)
            # mark warmup complete on first delivered frame
            if getattr(self, "_first_frame", False):
                self._first_frame = False
            return frame
        except queue.Empty:
            return None

    def get_packets(self) -> list[bytes]:
        with self._pkt_lock:
            packets = self._pkt_buffer
            self._pkt_buffer = []
            return packets

    # ------------------------------------------------------------------ #
    # watchdog
    # ------------------------------------------------------------------ #
    def _watchdog_loop(self) -> None:
        """
        Runs in a daemon thread. If the current frame doesn't finish within
        FRAME_TIMEOUT seconds, resend the request for that frame.
        Link-level reconnection is handled by the VideoReceiverService.
        """
        self._dbg("Watchdog started for per-frame timeouts.")
        while self._running:
            time.sleep(self.WATCHDOG_SLEEP)
            now = time.time()

            if self._stream_started and now - self._last_rx_ts >= self.LINK_STALL_TIMEOUT:
                self._dbg("[wifi-uav] link stalled; forcing adapter restart")
                self._running = False
                self._first_frame = False
                self._warmup_stop.set()
                try:
                    self._sock.close()
                except OSError:
                    pass
                break

            if now - self._last_req_ts < self.FRAME_TIMEOUT:
                continue                    # still waiting → nothing to do

            # ----------------------------------------------------------
            # retry or drop?
            # ----------------------------------------------------------
            if self._retry_cnt < self.MAX_RETRIES:
                self._dbg(f"⚠ timeout FID {self._current_fid:04x} – retry "
                          f"({self._retry_cnt +1}/{self.MAX_RETRIES})")
                self._send_frame_request(max(0, self._current_fid - 1))
                self._retry_cnt += 1
                self.retry_attempts += 1
                self._had_retry = True
            else:
                self.frames_dropped += 1
                self._dbg(f"✗ drop   FID {self._current_fid:04x} "
                          f"(after {self._retry_cnt} retries)  "
                          f"OK:{self.frames_ok}  DROP:{self.frames_dropped}")
                self._ack_state.mark_dropped(self._current_fid)
                self._retry_cnt  = 0
                self._current_fid += 1
                self._send_frame_request(max(0, self._current_fid - 1))
                self._had_retry = False

    def stop(self) -> None:
        """Gracefully shut down the adapter and its threads."""
        self._dbg(f"Stopping protocol adapter instance...")
        self._running = False
        self._first_frame = False
        self._warmup_stop.set()
        for thread in (self._warmup_thread, self._watchdog, self._rx_thread):
            try:
                if thread and thread.is_alive():
                    thread.join(timeout=0.5)
            except Exception as e:
                self._dbg(f"Ignoring thread shutdown error: {e}")
        try:
            self._sock.close()
        except Exception as e:
            self._dbg(f"Ignoring socket shutdown error: {e}")

        self._dbg(
            f"[stats] ok:{self.frames_ok}  dropped:{self.frames_dropped}  "
            f"retry_att:{self.retry_attempts}  retry_suc:{self.retry_successes}"
        )

