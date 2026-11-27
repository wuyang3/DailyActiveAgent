"""Observation reuse through real Runtime/locating/verification/Evidence, offline.

The shared integration fixture supplies synthetic acquisition and delivery. The
adapter below adds deterministic frame probes; it never opens a device or driver.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest
import yaml
from scene_fakes import tree_snapshot
from test_runtime_learning import APP, ELEMENT, PACKAGE, PAGE, POINT, request
from test_runtime_learning import make_runtime as make_runtime  # pytest fixture

from phone_agent.common.errors import AgentError
from phone_agent.common.models import (
    AppOverride,
    CachedCoordinate,
    LocatorConditions,
    Origin,
    Rect,
    UiElement,
)
from phone_agent.perception.fingerprints import layout_signature


class FrameAcquisition:
    """Independent synthetic frames/trees/OCR, grouped by resources actually used."""

    def __init__(self, observer):
        self.observer = observer
        self.original_capture = observer.capture_frame
        self.original_ocr = observer.ocr.recognize
        self.frames = []
        self.scenes = {}
        self.t0_reads = []
        self.updates = {}
        self.diagnostics = {}
        self.move_y = 0
        self.extra_target = False
        self.hide_anchors = False
        self.on_probe = None
        self.last_raw = None

    def _scene(self, raw):
        elements = list(self.observer.scene_elements())
        if self.hide_anchors:
            elements = [element for element in elements if element.text not in {"测试首页", "测试锚点"}]
        if self.move_y:
            elements = [
                element.model_copy(
                    update={
                        "bounds": element.bounds.model_copy(
                            update={
                                "top": element.bounds.top + self.move_y,
                                "bottom": element.bounds.bottom + self.move_y,
                            }
                        )
                    }
                )
                if element.resource_id == f"{PACKAGE}:id/search"
                else element
                for element in elements
            ]
        if self.extra_target:
            elements.append(UiElement(text="新按钮", bounds=Rect(left=400, top=600, right=600, bottom=700)))
        scene = raw.model_copy(
            update={
                "elements": elements,
                "layout_signature": layout_signature(elements),
                "scroll_signature": layout_signature(elements)
                if any(e.source == "T0" for e in elements)
                else None,
                **self.updates,
            }
        )
        digest = hashlib.sha256(
            json.dumps(
                scene.model_dump(
                    mode="json",
                    include={
                        "elements",
                        "screen_width",
                        "screen_height",
                        "orientation",
                        "app_package",
                        "keyboard_open",
                    },
                ),
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return scene.model_copy(
            update={"diagnostics": {"frame_sha256": digest, "frame_reusable": True, **self.diagnostics}}
        )

    def read_tree(self, mode="normal"):
        self.t0_reads.append(mode)
        return tree_snapshot(
            self._elements(), app_package=self.updates.get("app_package", PACKAGE), mode=mode
        )

    def _elements(self):
        # Semantic construction is a fixture state read, with no frame acquisition.
        from phone_agent.common.models import Observation

        template = Observation(
            observation_id="tree-template",
            captured_at=time.time(),
            screen_width=1080,
            screen_height=1920,
            app_package=PACKAGE,
            keyboard_open=False,
            layout_signature="",
        )
        return self._scene(template).elements

    def recognize(self, screenshot_ref):
        return self.original_ocr(screenshot_ref)

    def capture_frame(self):
        if self.on_probe:
            callback, self.on_probe = self.on_probe, None
            callback()
        raw = self.original_capture()
        scene = self._scene(raw)
        self.last_raw = raw
        self.scenes[self.observer.captures] = scene
        self.observer.ocr.record(scene.screenshot_ref, scene.elements)
        frame = scene.model_copy(
            update={
                "elements": [],
                "xml_ref": None,
                "page_id": None,
                "layout_signature": scene.image_hash,
                "scroll_signature": None,
                "diagnostics": {**scene.diagnostics, "capture_kind": "frame_probe"},
            }
        )
        self.frames.append(frame)
        return frame


@pytest.fixture
def reusable_runtime(make_runtime, monkeypatch):
    def make(source="T0"):
        harness = make_runtime(source)
        frames = FrameAcquisition(harness.observer)
        monkeypatch.setattr(harness.observer, "capture_frame", frames.capture_frame)
        monkeypatch.setattr(harness.observer, "read_tree", frames.read_tree)
        monkeypatch.setattr(harness.observer.ocr, "recognize", frames.recognize)
        return harness, frames

    return make


async def success(harness, **changes):
    result = await harness.runtime.act(request(**changes))
    assert result["status"] == "success", result
    assert result["verification"] == "confirmed", result
    assert "evidence_error" not in result, result
    return result


def archived(result):
    timing = yaml.safe_load(Path(result["timing_ref"]).read_text())
    return yaml.safe_load(Path(timing["observation_evidence_ref"]).read_text())


@pytest.mark.parametrize("source", ["T0", "T1"])
@pytest.mark.parametrize("action_type", ["tap", "long_press", "type_text"])
async def test_two_actions_reuse_semantics_with_fresh_frames(
    reusable_runtime, make_runtime, source, action_type
):
    baseline = make_runtime(source)
    await success(baseline)
    await success(baseline, action_type=action_type, text="离线输入" if action_type == "type_text" else None)
    assert baseline.observer.captures == 6
    h, frames = reusable_runtime(source)
    first = await success(h)
    first_after = h.runtime.session.observations[first["observations"]["after"]]
    second = await success(
        h, action_type=action_type, text="离线输入" if action_type == "type_text" else None
    )
    assert len(frames.frames) == h.observer.captures == 5
    assert frames.t0_reads == ["normal"] * 3
    assert len(h.driver.calls) == 2
    assert first["resolved"]["layer"] == second["resolved"]["layer"] == source
    assert second["observation_reuse"]["before_from"] == first_after.observation_id
    for result, original_id, probe in (
        (first, frames.frames[0].observation_id, frames.frames[1]),
        (second, first_after.observation_id, frames.frames[3]),
    ):
        record = archived(result)
        original = h.runtime.session.observations[original_id]
        before = record["before"]
        assert result["observation_reuse"]["preflight"] == {
            "from_observation_id": original_id,
            "method": "exact_rgb_sha256",
            "observation_id": probe.observation_id,
        }
        assert result["observation_refresh"] == {"from": original_id, "to": probe.observation_id}
        assert before["observation_id"] == result["observations"]["before"] == probe.observation_id
        assert before["captured_at"] == probe.captured_at and before["screenshot_ref"] == probe.screenshot_ref
        assert before["xml_ref"] == original.xml_ref
        assert before["elements"] == [element.model_dump(mode="json") for element in original.elements]
        assert before["diagnostics"]["semantic_reuse"] == {
            "from_observation_id": original_id,
            "method": "exact_rgb_sha256",
        }
        assert before["diagnostics"]["page_fingerprint"] == first_after.diagnostics["page_fingerprint"]
        assert before["diagnostics"]["t0_allowed"] is True
    assert h.runtime._last_verified_after[3].observation_id == second["observations"]["after"]


async def test_changed_probe_enriches_same_frame_and_delivers_once(reusable_runtime):
    h, frames = reusable_runtime()
    first = await success(h)
    cached = h.runtime.session.observations[first["observations"]["after"]]
    original = cached.model_dump(mode="json")
    frames.on_probe = lambda: setattr(frames, "move_y", 80)
    second = await success(h)
    assert len(frames.frames) == 5 and len(frames.t0_reads) == 4
    assert len(h.driver.calls) == 2
    assert second["resolved"]["coordinates"] == [POINT[0], POINT[1] + 80]
    assert h.driver.calls[-1]["point"] == pytest.approx((POINT[0] / 2, (POINT[1] + 80) / 2))
    refreshed = frames.frames[-2]
    assert second["observation_refresh"] == {
        "from": cached.observation_id,
        "to": refreshed.observation_id,
        "method": "t0_core_fields",
    }
    record = archived(second)
    assert record["before"]["observation_id"] == second["observations"]["before"] == refreshed.observation_id
    assert record["before"]["screenshot_ref"] == refreshed.screenshot_ref
    assert record["before"]["diagnostics"]["frame_probe_fallback"] == {
        "observation_id": refreshed.observation_id,
        "status": "changed",
    }
    assert "semantic_reuse" not in record["before"]["diagnostics"]
    assert cached.model_dump(mode="json") == original


@pytest.mark.parametrize(
    "field,value",
    [
        ("keyboard_open", True),
        ("app_package", "org.example.other"),
        ("screen_width", 720),
        ("screen_height", 1280),
    ],
)
async def test_probe_context_changes_reject_old_coordinates_without_delivery(reusable_runtime, field, value):
    h, frames = reusable_runtime()
    first = await success(h)
    after = h.runtime.session.observations[first["observations"]["after"]]

    def change_context():
        frames.updates[field] = value
        frames.diagnostics["frame_sha256"] = after.diagnostics["frame_sha256"]

    frames.on_probe = change_context
    result = await h.runtime.act(request())
    assert result["status"] == "stale" and result["error"] == "E_STALE_OBSERVATION", result
    assert field in result["details"]["changed"]
    assert len(h.driver.calls) == 1 and len(frames.frames) == 4
    assert frames.frames[-1].diagnostics["frame_sha256"] == after.diagnostics["frame_sha256"]
    assert getattr(frames.frames[-1], field) == value
    assert h.runtime._last_verified_after is None


@pytest.mark.parametrize("kind", ["origin", "coordinates", "T4", "unknown", "global"])
async def test_strict_sources_and_cache_reuse_preserve_conditions(reusable_runtime, kind):
    h, frames = reusable_runtime()
    frames.hide_anchors = kind == "unknown"
    first = await success(h)
    after = h.runtime.session.observations[first["observations"]["after"]]
    changes = {}
    if kind in {"origin", "coordinates"}:
        changes["origin"] = Origin(
            observation_id=after.observation_id, device_generation=after.device_generation
        )
        if kind == "coordinates":
            changes["target"] = {"app_id": APP, "page_id": PAGE, "element_id": ELEMENT, "coordinates": POINT}
    elif kind == "T4":
        coordinate = CachedCoordinate(
            x=POINT[0],
            y=POINT[1],
            verified_at="2026-11-01T00:00:00+08:00",
            conditions=LocatorConditions(
                page_id=PAGE,
                page_fingerprint=after.diagnostics["page_fingerprint"],
                screen_width=after.screen_width,
                screen_height=after.screen_height,
                orientation=after.orientation,
                keyboard_open=after.keyboard_open,
                scroll_position=after.scroll_signature,
                layout_signature=after.layout_signature,
            ),
        )
        h.runtime.session.effective_adjustments[APP] = AppOverride(
            locator_policy={PAGE: {ELEMENT: ["T4", "T0", "T1"]}},
            coordinate_overrides={PAGE: {ELEMENT: coordinate}},
        )
    elif kind == "global":
        changes = {
            "action_type": "press_key",
            "key": "android_home",
            "target": {"app_id": APP, "page_id": PAGE},
        }
    count = len(frames.frames)
    result = await success(h, **changes)
    assert len(h.driver.calls) == 2
    if kind in {"T4", "origin"}:
        assert len(frames.frames) - count == 2
        assert result["resolved"]["layer"] == ("T4" if kind == "T4" else "T0")
        assert result["resolved"]["coordinates"] == list(POINT)
        probe = frames.frames[-2]
        assert probe.diagnostics["frame_sha256"] == after.diagnostics["frame_sha256"]
        assert result["observation_reuse"] == {
            "before_from": after.observation_id,
            "preflight": {
                "from_observation_id": after.observation_id,
                "method": "exact_rgb_sha256",
                "observation_id": probe.observation_id,
            },
        }
        before = archived(result)["before"]
        assert before["observation_id"] == result["observations"]["before"] == probe.observation_id
        assert before["screenshot_ref"] == probe.screenshot_ref and before["xml_ref"] == after.xml_ref
        assert before["elements"] == [element.model_dump(mode="json") for element in after.elements]
        for field in ("page_id", "keyboard_open", "layout_signature", "scroll_signature"):
            assert before[field] == getattr(after, field)
    else:
        assert len(frames.frames) - count == 3
        assert "observation_reuse" not in result
    if kind == "unknown":
        assert archived(result)["before"]["page_id"] is None


@pytest.mark.parametrize(
    "invalid", [{"frame_reusable": False}, {"frame_sha256": None}, {"frame_sha256": "invalid"}]
)
@pytest.mark.parametrize("when", ["before", "probe"])
async def test_unusable_or_missing_digest_reacquires_semantics(reusable_runtime, invalid, when):
    h, frames = reusable_runtime()
    if when == "before":
        frames.diagnostics.update(invalid)
    await success(h)
    if when == "probe":
        frames.on_probe = lambda: frames.diagnostics.update(invalid)
    result = await success(h)
    assert len(frames.frames) == (6 if when == "before" else 5)
    if when == "before":
        assert "observation_reuse" not in result
    else:
        current = archived(result)["preflight"]
        assert current["diagnostics"]["resource_reads"]["T0"] == 1
        assert current["diagnostics"]["frame_probe_fallback"] == {
            "observation_id": frames.frames[-2].observation_id,
            "status": "changed",
        }
        assert "preflight" not in result.get("observation_reuse", {})
    assert len(h.driver.calls) == 2


@pytest.mark.parametrize(
    "error", [AgentError("E_DEVICE_READ", "fixture probe failed"), OSError("fixture probe failed")]
)
async def test_probe_read_error_reacquires_and_delivers_once(reusable_runtime, error):
    h, frames = reusable_runtime()
    await success(h)

    def fail_probe():
        raise error

    frames.on_probe = fail_probe
    result = await success(h)
    assert len(frames.frames) == 5 and len(h.driver.calls) == 2
    fallback = archived(result)["preflight"]
    assert fallback["diagnostics"]["resource_reads"]["T0"] == 1
    assert fallback["diagnostics"]["frame_probe_fallback"] == {"status": "error", "message": str(error)}
    assert fallback["observation_id"] == frames.frames[-2].observation_id
    assert "preflight" not in result.get("observation_reuse", {})


@pytest.mark.parametrize("guard", ["generation", "page_permission", "app_permission"])
async def test_generation_and_permission_changes_require_fresh_before(reusable_runtime, guard):
    permission_change = guard in {"page_permission", "app_permission"}
    h, frames = reusable_runtime("T1" if permission_change else "T0")
    await success(h)
    reads = len(frames.t0_reads)
    if guard == "generation":
        h.runtime.session.generation += 1
    elif guard == "page_permission":
        h.runtime.session.effective_adjustments[APP] = AppOverride(page_locator_policy={PAGE: ["T1", "T4"]})
    else:
        h.runtime.session.effective_adjustments[APP] = AppOverride(default_locator_policy=["T1", "T4"])
    result = await success(h)
    assert "before_from" not in result.get("observation_reuse", {})
    assert len(frames.frames) == 6
    assert result["observation_reuse"]["preflight"]["from_observation_id"] == frames.frames[-3].observation_id
    if permission_change:
        assert len(frames.t0_reads) == reads
        assert result["resolved"]["layer"] == "T1"
        assert archived(result)["before"]["diagnostics"]["t0_allowed"] is False


async def test_old_confirmed_source_reuses_after_actual_frame_check(reusable_runtime):
    h, frames = reusable_runtime()
    await success(h)
    app, trial, allowed, after = h.runtime._last_verified_after
    older = after.model_copy(update={"captured_at": time.time() - 3600})
    h.runtime._remember_observation(older)
    h.runtime._last_verified_after = (app, trial, allowed, older)
    result = await success(h)
    assert result["observation_reuse"]["before_from"] == older.observation_id
    assert len(frames.frames) == 5 and len(h.driver.calls) == 2


@pytest.mark.parametrize("operation", ["stop", "failure", "observe"])
async def test_stop_failure_and_explicit_observe_clear_reuse(reusable_runtime, monkeypatch, operation):
    h, frames = reusable_runtime()
    await success(h)
    assert h.runtime._last_verified_after is not None
    if operation == "stop":
        await h.runtime.stop()
        assert h.runtime._last_verified_after is None
        stopped = await h.runtime.act(request())
        assert stopped["status"] == "cancelled" and stopped["error"] == "E_TASK_STOPPED"
        assert len(frames.frames) == 3 and len(h.driver.calls) == 1
        return
    if operation == "failure":
        with monkeypatch.context() as patch:
            patch.setattr(h.driver, "deliver", lambda *args, **kwargs: {"status": "refused"})
            failed = await h.runtime.act(request())
        assert failed["error"] == "E_DRIVER_REFUSED", failed
    else:
        observed = await h.runtime.observe(APP, page_id=PAGE)
        assert observed.diagnostics["capture_kind"] == "tree"
    assert h.runtime._last_verified_after is None
    count = len(frames.frames)
    result = await success(h)
    assert len(frames.frames) - count == 3
    assert "before_from" not in result.get("observation_reuse", {})


@pytest.mark.parametrize("now_present", [True, False])
async def test_cached_target_miss_acquires_current_scene_before_success_or_handoff(
    reusable_runtime, now_present
):
    h, frames = reusable_runtime()
    await success(h)
    frames.extra_target = now_present
    target = {"app_id": APP, "page_id": PAGE, "text": "新按钮"}
    result = await h.runtime.act(request(target=target))
    assert "before_from" not in result.get("observation_reuse", {})
    if now_present:
        assert result["status"] == "success", result
        assert result["resolved"]["coordinates"] == [500.0, 650.0]
        assert h.driver.calls[-1]["point"] == (250.0, 325.0)
        assert len(frames.frames) == 6 and len(h.driver.calls) == 2
    else:
        assert result["status"] == "needs_agent_vision", result
        assert len(frames.frames) == 4 and len(h.driver.calls) == 1
        assert (
            result["origin"]["observation_id"]
            == result["observations"]["before"]
            == frames.frames[-1].observation_id
        )
        assert result["screenshot_ref"] == frames.frames[-1].screenshot_ref
        assert h.runtime._last_verified_after is None
        repeated = await h.runtime.act(request(target=target))
        assert repeated["error"] == "E_LOCATE_UNRESOLVED", repeated
        assert len(frames.frames) == 5 and len(h.driver.calls) == 1
