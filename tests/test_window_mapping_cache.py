"""Mapping reuse must follow window, display and screenshot scale conditions."""

import base64
from copy import deepcopy
from io import BytesIO

import pytest
from PIL import Image

from phone_agent.common.errors import AgentError
from phone_agent.device.cua_driver import CuaDriver


@pytest.fixture
def geometry(monkeypatch, tmp_path):
    from phone_agent.device import display_geometry

    state = {
        "bounds": {"x": 16, "y": 32, "width": 322, "height": 748},
        "displays": ((1, 0, 0, 1440, 900, 1440, 900, 1440, 900, 0),),
        "config": {"max_image_dimension": 1568, "platform": "macos", "version": "0.6.8"},
        "canvas": (322, 748),
        "commands": [],
    }
    driver = CuaDriver(1, 2)

    def windows():
        return [{"pid": driver.pid, "window_id": driver.window_id, "bounds": dict(state["bounds"])}]

    def displays():
        if state.get("metadata_error"):
            raise AgentError("E_MAPPING_UNAVAILABLE", "Fixture display read unavailable")
        return state["displays"]

    def call(tool, arguments):
        state["commands"].append((tool, arguments))
        if tool == "get_config":
            return deepcopy(state["config"])
        if tool == "get_window_state":
            Image.new("RGB", state["canvas"]).save(arguments["screenshot_out_file"])
            if state.get("resize_during_capture"):
                state["bounds"]["width"] += 1
        return {}

    monkeypatch.setattr(driver, "list_windows", windows)
    monkeypatch.setattr(driver, "call", call)
    monkeypatch.setattr(display_geometry, "display_signature", displays)
    return driver, state, tmp_path


def captures(state):
    return sum(tool == "get_window_state" for tool, _ in state["commands"])


def test_unchanged_canvas_reuses_original_measurement_and_records_fresh_bounds(geometry):
    driver, state, path = geometry
    first = driver.mapping_window(path / "first.png", context=(1240, 2772))
    state["bounds"]["x"] = 100
    second = driver.mapping_window(path / "second.png", context=(1240, 2772))
    assert not first.reused and second.reused
    assert first.screenshot_path == second.screenshot_path
    assert second.bounds["x"] == 100 and first.bounds["x"] == 16
    assert not (path / "second.png").exists()
    driver.deliver("tap", (40, 120), expected_mapping_signature=second.mapping_signature)
    assert captures(state) == 1
    assert state["commands"][-1][0] == "click"


@pytest.mark.parametrize("change", ["size", "dpi", "limit", "context", "binding", "display_mode"])
def test_mapping_conditions_change_requires_new_capture(geometry, change):
    driver, state, path = geometry
    first = driver.mapping_window(path / "first.png", context=(1240, 2772))
    context = (1240, 2772)
    if change == "size":
        state["bounds"]["width"] = 400
        state["canvas"] = (400, 748)
    elif change == "dpi":
        state["displays"] = ((1, 0, 0, 1440, 900, 1440, 900, 2880, 1800, 0),)
        state["canvas"] = (644, 1496)
    elif change == "limit":
        state["config"]["max_image_dimension"] = 500
        state["canvas"] = (215, 500)
    elif change == "context":
        context = (1080, 2400)
    elif change == "binding":
        driver.window_id = 3
    else:
        state["displays"] = ((1, 0, 0, 1440, 900, 1440, 900, 1440, 900, 90),)
    second = driver.mapping_window(path / "second.png", context=context)
    assert not second.reused
    assert second.mapping_signature != first.mapping_signature
    assert captures(state) == 2


def test_crossing_displays_or_moving_while_straddling_requires_new_capture(geometry):
    driver, state, path = geometry
    state["displays"] += ((2, 1440, 0, 1920, 1080, 1920, 1080, 3840, 2160, 0),)
    frames = [driver.mapping_window(path / "first.png")]
    for i, x in enumerate((1300, 1310, 1500, 1600), 1):
        state["bounds"]["x"] = x
        frames.append(driver.mapping_window(path / f"{i}.png"))
    assert [frame.reused for frame in frames] == [False, False, False, False, True]
    assert captures(state) == 4


@pytest.mark.parametrize("change", ["size", "dpi", "limit", "cross_display", "unavailable"])
def test_changed_geometry_after_mapping_is_rejected_before_delivery(geometry, change):
    driver, state, path = geometry
    frame = driver.mapping_window(path / "first.png")
    if change == "size":
        state["bounds"]["height"] += 1
    elif change == "dpi":
        state["displays"] = ((1, 0, 0, 1440, 900, 1440, 900, 2880, 1800, 0),)
    elif change == "limit":
        state["config"]["max_image_dimension"] = 1000
    elif change == "cross_display":
        state["bounds"]["x"] = 2000
    else:
        state["metadata_error"] = True
    with pytest.raises(AgentError) as caught:
        driver.deliver("tap", (40, 120), expected_mapping_signature=frame.mapping_signature)
    assert caught.value.details["possibly_delivered"] is False
    assert not any(tool == "click" for tool, _ in state["commands"])
    assert driver._mapping_cache is None


def test_unavailable_metadata_uses_fresh_screenshots_without_cache(geometry):
    driver, state, path = geometry
    state["metadata_error"] = True
    first = driver.mapping_window(path / "first.png")
    second = driver.mapping_window(path / "second.png")
    assert first.mapping_signature is second.mapping_signature is None
    assert not first.reused and not second.reused
    assert captures(state) == 2


def test_capture_race_never_installs_mapping_cache(geometry):
    driver, state, path = geometry
    state["resize_during_capture"] = True
    with pytest.raises(AgentError) as caught:
        driver.mapping_window(path / "first.png")
    assert caught.value.code == "E_STALE_WINDOW"
    assert caught.value.details["possibly_delivered"] is False
    assert driver._mapping_cache is None


def test_explicit_diagnostic_capture_remains_fresh(geometry):
    driver, state, path = geometry
    driver.mapping_window(path / "mapped.png")
    first = driver.capture_window(path / "diagnostic-1.png")
    second = driver.capture_window(path / "diagnostic-2.png")
    assert first.mapping_signature is second.mapping_signature is None
    assert captures(state) == 3


def test_recapture_same_path_uses_returned_new_image_and_preserves_old_frame(geometry, monkeypatch):
    driver, state, root = geometry
    path = root / "mapping.png"
    original = driver.mapping_window(path)
    old_bytes = path.read_bytes()
    state["bounds"].update(width=644, height=1496)
    image = BytesIO()
    Image.new("RGB", (644, 1496)).save(image, format="PNG")
    call = driver.call

    def returned_image(tool, arguments):
        if tool == "get_window_state":
            state["commands"].append((tool, arguments))
            return {
                "content": [
                    {
                        "type": "image",
                        "mimeType": "image/png",
                        "data": base64.b64encode(image.getvalue()).decode(),
                    }
                ]
            }
        return call(tool, arguments)

    monkeypatch.setattr(driver, "call", returned_image)
    fresh = driver.mapping_window(path)
    assert (fresh.width, fresh.height) == (644, 1496)
    assert fresh.screenshot_path != original.screenshot_path
    assert path.read_bytes() == old_bytes
    with Image.open(fresh.screenshot_path) as saved:
        assert saved.size == (644, 1496)
    assert captures(state) == 2
    assert driver.mapping_window(path).reused is True
    assert captures(state) == 2


def test_recapture_cannot_accept_existing_file_when_driver_returns_no_new_image(geometry, monkeypatch):
    driver, _, root = geometry
    path = root / "mapping.png"
    Image.new("RGB", (322, 748)).save(path)
    monkeypatch.setattr(driver, "call", lambda *args: {})
    with pytest.raises(AgentError) as caught:
        driver.capture_window(path)
    assert caught.value.code == "E_MAPPING_UNAVAILABLE"
    with Image.open(path) as old:
        assert old.size == (322, 748)
