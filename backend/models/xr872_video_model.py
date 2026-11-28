"""Reassembly of XR872's sequenced JPEG UDP datagrams."""

from models.video_frame import VideoFrame


class XR872VideoModel:
    MAX_FRAME_SIZE = 300_000

    def __init__(self):
        self._frame_id = None
        self._last_packet = 0
        self._buffer = bytearray()

    def ingest_packet(self, packet):
        if len(packet) < 4:
            return None
        frame_id, is_last, packet_no = packet[0], packet[1] == 1, packet[2]
        if len(packet) != 1472 and not is_last:
            return None
        if packet_no == 1:
            self._frame_id = frame_id
            self._last_packet = 1
            self._buffer.clear()
        elif (self._frame_id != frame_id or packet_no != ((self._last_packet + 1) & 0xFF)):
            return None
        self._last_packet = packet_no
        self._buffer.extend(packet[4:])
        if len(self._buffer) > self.MAX_FRAME_SIZE:
            self.reset()
            return None
        if not is_last:
            return None
        data = bytes(self._buffer)
        fid = self._frame_id
        self.reset()
        if len(data) < 4 or data[:2] != b"\xff\xd8" or data[-2:] != b"\xff\xd9":
            return None
        return VideoFrame(fid, data, "jpeg")

    def reset(self):
        self._frame_id = None
        self._last_packet = 0
        self._buffer.clear()
