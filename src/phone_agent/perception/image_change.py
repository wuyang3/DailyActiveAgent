"""Compare archived phone frames for generic exploration change evidence."""

from __future__ import annotations

import hashlib

from PIL import Image

from phone_agent.common.models import Observation


def frame_digest(observation: Observation) -> str | None:
    if not observation.screenshot_ref:
        return None
    digest = observation.diagnostics.get("frame_sha256")
    if isinstance(digest, str) and digest:
        return digest
    try:
        with Image.open(observation.screenshot_ref) as frame:
            if frame.size != (observation.screen_width, observation.screen_height):
                return None
            return hashlib.sha256(frame.convert("RGB").tobytes()).hexdigest()
    except (OSError, ValueError):
        return None


def verify_image_change(before: Observation, after: Observation, app_package: str) -> str:
    """Confirm only changed pixels; the caller must retain observed_change scope."""
    if not app_package or before.app_package != app_package or after.app_package != app_package:
        return "unverifiable"
    fields = ("screen_width", "screen_height", "orientation", "device_generation")
    if any(getattr(before, field) != getattr(after, field) for field in fields):
        return "unverifiable"
    if after.observation_id == before.observation_id or after.captured_at <= before.captured_at:
        return "unverifiable"
    old, new = frame_digest(before), frame_digest(after)
    if old is None or new is None:
        return "unverifiable"
    return "confirmed" if old != new else "suspected_noop"
