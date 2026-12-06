"""Resolve and apply orientation settings to decoded video frames."""

from __future__ import annotations

import logging

import cv2
import numpy as np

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


def resolve_video_transform(rotation: str, flip: str) -> tuple[int | None, int | None]:
    return (
        _video_transform_code(rotation, "VIDEO_ROTATION", _ROTATION_CODES),
        _video_transform_code(flip, "VIDEO_FLIP", _FLIP_CODES),
    )


def orient_frame(
    frame: np.ndarray, rotation_code: int | None, flip_code: int | None
) -> np.ndarray:
    """Rotate first so flip axes refer to the displayed orientation."""
    if rotation_code is not None:
        frame = cv2.rotate(frame, rotation_code)
    if flip_code is not None:
        frame = cv2.flip(frame, flip_code)
    return frame
