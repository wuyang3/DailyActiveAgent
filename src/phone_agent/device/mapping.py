import math
import time

from phone_agent.common.errors import AgentError
from phone_agent.common.models import Rect
from phone_agent.config import WindowCalibration, WindowInsets


def _dimensions(*values: float) -> None:
    if any(
        not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v <= 0
        for v in values
    ):
        raise AgentError("E_MAPPING_UNAVAILABLE", "Positive finite frame dimensions are required")


def window_scale(canvas_width: int, canvas_height: int, bounds: dict) -> tuple[float, float]:
    """Convert logical decorations to current screenshot pixels; global x/y are irrelevant."""
    width, height = bounds.get("width"), bounds.get("height")
    _dimensions(canvas_width, canvas_height, width, height)
    sx, sy = canvas_width / width, canvas_height / height
    if abs(sx - sy) > max(sx, sy) * 0.02:
        raise AgentError("E_MAPPING_UNAVAILABLE", "Window bounds and screenshot have inconsistent DPI scales")
    return sx, sy


def calibrate_scrcpy_initial_geometry(
    canvas_width: int,
    canvas_height: int,
    device_width: int,
    device_height: int,
    bounds: dict,
    requested_height: int,
) -> WindowCalibration:
    """Calibrate only this program's fresh, aspect-preserving scrcpy startup.

    scrcpy computes the initial client width from the requested logical height.
    In the normal top-titlebar window model, excess outer height measures the
    titlebar. This requires no side/bottom decoration, no initial letterboxing,
    no intervening manual resize, and screenshots that include the outer frame.
    Geometry outside that model fails closed and needs an explicit content_rect.

    Source: Genymobile/scrcpy v3.3.3 app/src/screen.c,
    get_initial_optimal_size() and sc_screen_show_initial_window().
    """
    _dimensions(device_width, device_height, requested_height)
    _, sy = window_scale(canvas_width, canvas_height, bounds)
    expected_width = int(requested_height * device_width / device_height)
    if abs(bounds["width"] - expected_width) > 1:
        raise AgentError("E_MAPPING_UNAVAILABLE", "Initial scrcpy client width is not ready or was resized")
    # Integer initial client width can round by less than one logical point.
    top = bounds["height"] - requested_height
    if top < 0 or top >= requested_height:
        raise AgentError("E_MAPPING_UNAVAILABLE", "Initial window height cannot establish titlebar insets")
    content_height = canvas_height - top * sy
    if abs(canvas_width / content_height / (device_width / device_height) - 1) > 0.02:
        raise AgentError("E_MAPPING_UNAVAILABLE", "Initial client size is not aspect preserving")
    # Uniform scale is checked above; keep the observed logical sizes as evidence.
    return WindowCalibration(
        insets=WindowInsets(top=top),
        screenshot_width=canvas_width,
        screenshot_height=canvas_height,
        bounds_width=bounds["width"],
        bounds_height=bounds["height"],
        device_width=device_width,
        device_height=device_height,
        calibrated_at=time.time(),
    )


def content_rectangle(
    canvas_width: int,
    canvas_height: int,
    device_width: int,
    device_height: int,
    explicit: Rect | None = None,
    *,
    borderless: bool = False,
    calibration: WindowCalibration | None = None,
    bounds: dict | None = None,
) -> Rect:
    _dimensions(canvas_width, canvas_height, device_width, device_height)
    if explicit:
        if (
            explicit.left < 0
            or explicit.top < 0
            or explicit.right > canvas_width
            or explicit.bottom > canvas_height
        ):
            raise AgentError("E_MAPPING_UNAVAILABLE", "Content rectangle exceeds the window screenshot")
        rectangle = explicit
    elif borderless or calibration is not None:
        viewport = Rect(left=0, top=0, right=canvas_width, bottom=canvas_height)
        if not borderless:
            sx, sy = window_scale(canvas_width, canvas_height, bounds or {})
            inset = calibration.insets
            if (inset.left + inset.right) * sx >= canvas_width or (
                inset.top + inset.bottom
            ) * sy >= canvas_height:
                raise AgentError("E_MAPPING_UNAVAILABLE", "Measured decorations exceed the current window")
            viewport = Rect(
                left=inset.left * sx,
                top=inset.top * sy,
                right=canvas_width - inset.right * sx,
                bottom=canvas_height - inset.bottom * sy,
            )
        width, height = viewport.right - viewport.left, viewport.bottom - viewport.top
        scale = min(width / device_width, height / device_height)
        w, h = device_width * scale, device_height * scale
        rectangle = Rect(
            left=viewport.left + (width - w) / 2,
            top=viewport.top + (height - h) / 2,
            right=viewport.left + (width + w) / 2,
            bottom=viewport.top + (height + h) / 2,
        )
    else:
        raise AgentError(
            "E_MAPPING_UNAVAILABLE", "Attach an explicit content_rect or a calibrated/borderless mirror"
        )
    if not all(math.isfinite(v) for v in (rectangle.left, rectangle.top, rectangle.right, rectangle.bottom)):
        raise AgentError("E_MAPPING_UNAVAILABLE", "Content rectangle must be finite")
    if rectangle.right <= rectangle.left or rectangle.bottom <= rectangle.top:
        raise AgentError("E_MAPPING_UNAVAILABLE", "Empty content rectangle")
    actual_ratio = (rectangle.right - rectangle.left) / (rectangle.bottom - rectangle.top)
    if abs(actual_ratio / (device_width / device_height) - 1) > 0.02:
        raise AgentError("E_MAPPING_UNAVAILABLE", "Content aspect ratio differs from the device")
    return rectangle


def map_point(
    x: float, y: float, device_width: int, device_height: int, rectangle: Rect
) -> tuple[float, float]:
    _dimensions(device_width, device_height)
    if not (0 <= x < device_width and 0 <= y < device_height):
        raise AgentError("E_COORDINATES", "Device coordinates are outside the screen")
    return (
        rectangle.left + x / device_width * (rectangle.right - rectangle.left),
        rectangle.top + y / device_height * (rectangle.bottom - rectangle.top),
    )
