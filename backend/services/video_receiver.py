from __future__ import annotations

import queue
import socket
import threading
import time
import os
import logging

import cv2
import numpy as np

from utils.dropping_queue import DroppingQueue
from models.video_frame import VideoFrame

logger = logging.getLogger(__name__)

_ROTATION_CODES = {
    "none": None,
    "clockwise": cv2.ROTATE_90_CLOCKWISE,
    "half": cv2.ROTATE_180,
    "counterclockwise": cv2.ROTATE_90_COUNTERCLOCKWISE,
}
_FLIP_CODES = {"none": None, "horizontal": 1, "vertical": 0}


def _video_transform_code(value: str, setting: str, codes: dict[str, int | None]) -> int | None:
    normalized = value.strip().lower()
    if normalized in codes:
        return codes[normalized]
    logger.warning("Invalid %s=%r. Expected %s. Using none.", setting, value, ", ".join(codes))
    return None


class VideoReceiverService:
    """
    Creates and manages a protocol adapter, destroying and recreating
    it from scratch if the connection is lost, per the user's experiment.
    """

    def __init__(
        self,
        protocol_adapter_class,
        protocol_adapter_args,
        frame_queue=None,
        max_queue_size=100,
        dump_frames=False,
        dump_packets=False,
        dump_dir=None,
        rc_adapter=None,
        *,
        video_rotation: str = "none",
        video_flip: str = "none",
    ):
        self.protocol_adapter_class = protocol_adapter_class
        self.protocol_adapter_args = protocol_adapter_args
        self.frame_queue = frame_queue or DroppingQueue(maxsize=max_queue_size)
        self.dump_frames = dump_frames
        self.dump_packets = dump_packets
        self.rc_adapter = rc_adapter
        self._rotation_code = _video_transform_code(video_rotation, "VIDEO_ROTATION", _ROTATION_CODES)
        self._flip_code = _video_transform_code(video_flip, "VIDEO_FLIP", _FLIP_CODES)

        self.protocol = None # Will be managed in the receiver loop

        if dump_frames or dump_packets:
            self.dump_dir = dump_dir or f"dumps_{int(time.time())}"
            os.makedirs(self.dump_dir, exist_ok=True)
        if self.dump_packets:
            ts = int(time.time() * 1000)
            self._pktlog = open(
                os.path.join(self.dump_dir, f"packets_{ts}.bin"), "wb"
            )

        self._running = threading.Event()
        self._receiver_thread = None

    # ────────── lifecycle ────────── #
    def start(self) -> None:
        if self._receiver_thread and self._receiver_thread.is_alive():
            return

        self._running.set()
        self._receiver_thread = threading.Thread(
            target=self._receiver_loop, name="VideoReceiver", daemon=True
        )
        self._receiver_thread.start()

    def stop(self) -> None:
        self._running.clear()
        if self.protocol:
            self.protocol.stop()

        if self._receiver_thread and self._receiver_thread.is_alive():
            self._receiver_thread.join(timeout=1.0)
        
        if self.dump_packets and self._pktlog:
            self._pktlog.close()

    # ────────── stream access ────────── #
    def get_frame_queue(self) -> queue.Queue:
        return self.frame_queue
    
    # ────────── receiver loop ────────── #
    def _receiver_loop(self) -> None:
        """
        Manages the lifecycle of the video protocol adapter. If the connection
        is lost, it will be destroyed and a new one will be created.
        """
        while self._running.is_set():
            try:
                # 1. Create a new protocol instance
                self.protocol = self.protocol_adapter_class(
                    **self.protocol_adapter_args
                )
                
                if self.rc_adapter and hasattr(self.protocol, "set_rc_adapter"):
                    self.protocol.set_rc_adapter(self.rc_adapter)

                # 2. Start the protocol's receiver loop
                self.protocol.start()

                # 3. Frame processing loop
                frame_idx = 0
                while self._running.is_set() and self.protocol.is_running():
                    try:
                        frame = self.protocol.get_frame(timeout=1.0)
                        if frame:
                            output_frame = self._transform_frame(frame)
                            if output_frame is not None:
                                self.frame_queue.put(output_frame)

                            if self.dump_frames:
                                frame_idx += 1
                                self._dump_frame(frame, frame_idx)
                        
                        # Packets are dumped inside the protocol adapter
                        if self.dump_packets:
                            packets = self.protocol.get_packets()
                            for p in packets:
                                self._pktlog.write(p)
                                self._pktlog.flush()

                    except queue.Empty:
                        continue # Normal, just means no frame was ready
                    except Exception as e:
                        logger.warning("[VideoReceiverService] Error processing frame: %s", e)
                        break

            except socket.error as e:
                logger.warning("[VideoReceiverService] Socket error: %s. Reconnecting...", e)
            except Exception as e:
                logger.exception("[VideoReceiverService] Unexpected error: %s", e)
                # Optionally, decide if you want to stop the whole loop on certain errors
                # self.stop()
                # break

            finally:
                # Cleanup before the next iteration
                if self.protocol:
                    self.protocol.stop()
                    self.protocol = None

            # Wait before attempting to reconnect
            if self._running.is_set():
                logger.debug("[VideoReceiverService] Waiting 5 seconds before reconnecting...")
                time.sleep(5)

        logger.debug("[VideoReceiverService] Receiver loop has stopped.")

    def _transform_frame(self, frame: VideoFrame) -> VideoFrame | None:
        if self._rotation_code is None and self._flip_code is None:
            return frame
        if not isinstance(frame, VideoFrame) or frame.format not in ("jpeg", "jpg"):
            return frame

        try:
            image = cv2.imdecode(np.frombuffer(frame.data, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                logger.debug("Dropping invalid JPEG frame %s", frame.frame_id)
                return None
            if self._rotation_code is not None:
                image = cv2.rotate(image, self._rotation_code)
            if self._flip_code is not None:
                image = cv2.flip(image, self._flip_code)
            ok, jpeg = cv2.imencode(".jpg", image)
        except cv2.error as error:
            logger.debug("Could not transform JPEG frame %s: %s", frame.frame_id, error)
            return None
        if not ok:
            logger.debug("Could not encode transformed JPEG frame %s", frame.frame_id)
            return None

        transformed = VideoFrame(frame.frame_id, jpeg.tobytes(), frame.format, frame.timestamp)
        transformed.height, transformed.width = image.shape[:2]
        return transformed

    # ────────── frame dumping ────────── #
    def _dump_frame(self, frame: "VideoFrame | bytes | bytearray | memoryview", frame_idx: int) -> None:
        """
        Saves a frame to the file system in the dump directory.

        Note: the receiver loop deals in `VideoFrame` objects; we persist the
        underlying encoded bytes (`VideoFrame.data`), not the object itself.
        """
        if isinstance(frame, VideoFrame):
            frame_bytes = frame.data
            ext = "jpg" if getattr(frame, "format", None) in (None, "jpeg", "jpg") else str(frame.format)
        else:
            frame_bytes = frame
            ext = "jpg"

        if not isinstance(frame_bytes, (bytes, bytearray, memoryview)):
            raise TypeError(f"Expected frame bytes, got {type(frame_bytes).__name__}")

        filename = os.path.join(self.dump_dir, f"frame_{frame_idx:04d}.{ext}")
        try:
            with open(filename, "wb") as f:
                f.write(frame_bytes)
        except Exception as e:
            logger.warning("[VideoReceiverService] Error dumping frame: %s", e)
