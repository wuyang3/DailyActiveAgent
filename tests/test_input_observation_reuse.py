"""Input freshness integration with counted phone acquisition and real Evidence."""

from contextlib import contextmanager

import pytest
from test_observation_reuse import reusable_runtime as reusable_runtime
from test_runtime_learning import APP, ELEMENT, PAGE, POINT, request
from test_runtime_learning import make_runtime as make_runtime

from phone_agent.common.errors import AgentError
from phone_agent.common.models import AppOverride, CachedCoordinate, LocatorConditions, Observation, Origin
from phone_agent.device.cua_driver import CuaDriver
from phone_agent.perception.image_guards import build_image_guards
from phone_agent.runtime.observation import Scene


class Monitor:
    def __init__(self):
        self.state = {"epoch": "test", "seq": 0, "ready": True, "input_active": False}

    def snapshot(self):
        return dict(self.state)

    def begin_runtime_input(self, expected_stamp=None):
        if (
            self.state["input_active"]
            or expected_stamp is not None
            and expected_stamp != {"epoch": self.state["epoch"], "seq": self.state["seq"]}
        ):
            raise AgentError("E_STALE_OBSERVATION", "Input changed", possibly_delivered=False)
        self.state.update(seq=self.state["seq"] + 1, input_active=True)
        return object()

    def end_runtime_input(self, token):
        self.state.update(seq=self.state["seq"] + 1, input_active=False)

    def stop(self):
        self.state["ready"] = False


@pytest.mark.parametrize("variant", ["same", "copy", "changed"])
async def test_registered_observation_identity_avoids_expansion_only_for_same_object(
    reusable_runtime, monkeypatch, variant
):
    h, _ = reusable_runtime()
    h.runtime.input_monitor = Monitor()
    source = await h.runtime.observe(APP, page_id=PAGE)
    observation = source if variant == "same" else source.model_copy(deep=True)
    if variant == "changed":
        observation.diagnostics["changed"] = True
    expanded = []
    original = Observation.model_dump

    def counted(self, *args, **kwargs):
        expanded.append(self.observation_id)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Observation, "model_dump", counted)
    assert h.runtime.input_observation_valid(observation) is (variant != "changed")
    assert len(expanded) == (0 if variant == "same" else 2)
    h.runtime.input_monitor.state["seq"] += 2
    assert not h.runtime.input_observation_valid(observation)


@pytest.mark.parametrize("direct", [False, True])
async def test_same_input_explicit_origin_has_zero_freshness_acquisition(reusable_runtime, direct):
    h, frames = reusable_runtime()
    h.runtime.input_monitor = Monitor()
    obs = await h.runtime.observe(APP, page_id=PAGE)
    captures, tree_reads = len(frames.frames), len(frames.t0_reads)
    before_time = obs.captured_at
    result = await h.runtime.act(
        request(
            target={
                "app_id": APP,
                "page_id": PAGE,
                "element_id": ELEMENT,
                **({"coordinates": POINT} if direct else {}),
            },
            origin=Origin(observation_id=obs.observation_id, device_generation=obs.device_generation),
        )
    )
    assert result["status"] == "success", result
    assert len(frames.t0_reads) - tree_reads == 1
    assert len(frames.frames) - captures == 1  # actual post-input verification only
    record = h.runtime.session.actions[result["action_id"]]
    assert record["before"]["captured_at"] == before_time
    assert record["preflight"]["observation_id"] == record["before"]["observation_id"]
    assert record["before"]["diagnostics"]["input_stamp"]["seq"] == 0
    assert record["after"]["diagnostics"]["input_stamp"]["seq"] == 2
    assert result["observation_reuse"]["input_check"]["matched"] is True
    assert result["observation_reuse"]["submission"]["started"]["input_active"]


async def test_same_input_observe_initial_reuses_resources_without_capture(reusable_runtime):
    h, frames = reusable_runtime()
    h.runtime.input_monitor = Monitor()
    initial = await h.runtime.observe(APP, page_id=PAGE)
    count = len(frames.frames), len(frames.t0_reads)
    result = await h.runtime.observe(APP, page_id=PAGE, initial=initial)
    assert (len(frames.frames), len(frames.t0_reads)) == count
    assert result.captured_at == initial.captured_at
    assert result.diagnostics["input_stamp"] == initial.diagnostics["input_stamp"]


async def test_unknown_page_coordinates_reuse_the_registered_frame_only_with_input_proof(reusable_runtime):
    h, frames = reusable_runtime()
    frames.hide_anchors = True
    h.runtime.input_monitor = Monitor()
    source = await h.runtime.observe(APP)
    assert source.page_id is None and source.screenshot_ref
    req = request(
        target={"app_id": APP, "coordinates": POINT},
        origin=Origin(
            observation_id=source.observation_id,
            device_generation=source.device_generation,
        ),
    )
    cache = (APP, None, source.diagnostics["t0_allowed"], source)
    before_count = len(frames.frames), len(frames.t0_reads)
    assert h.runtime._reusable_before(req, cache) is source
    scene = Scene(h.runtime, APP, initial=source)
    before, located, _ = await h.runtime._locate_scene(req, scene, h.runtime._ui(APP))
    assert located["layer"] == "agent"
    assert (await h.runtime._preflight_observe(req, before, located)).observation_id == source.observation_id
    assert (len(frames.frames), len(frames.t0_reads)) == before_count
    h.runtime.input_monitor.state["seq"] += 2
    assert h.runtime._reusable_before(req, cache) is None


async def test_find_reuses_valid_scene_and_retains_actual_origin(reusable_runtime):
    h, frames = reusable_runtime()
    h.runtime.input_monitor = Monitor()
    initial = await h.runtime.observe(APP, page_id=PAGE)
    count = len(frames.frames), len(frames.t0_reads)
    result, located, _ = await h.runtime.locate_element(request())
    assert located["status"] == "located"
    assert result.observation_id == initial.observation_id
    assert result.captured_at == initial.captured_at
    assert (len(frames.frames), len(frames.t0_reads)) == count
    assert h.runtime.input_observation_valid(result)


async def test_failed_ocr_is_retried_on_reused_frame_when_order_reaches_t1(reusable_runtime):
    h, frames = reusable_runtime()
    h.runtime.input_monitor = Monitor()
    calls = []

    class OCR:
        min_confidence = 0.5

        def recognize(self, path):
            calls.append(path)
            if len(calls) == 1:
                raise OSError("temporary OCR failure")
            return [element.model_copy(update={"source": "T1"}) for element in frames.scenes[1].elements]

    h.runtime.cascade.ocr_backend = OCR()
    source = await h.runtime.observe(APP, page_id=PAGE, force_ocr=True)
    assert source.diagnostics["T1"]
    count = len(frames.frames), len(frames.t0_reads)
    h.runtime.session.effective_adjustments[APP] = AppOverride(locator_policy={PAGE: {ELEMENT: ["T1", "T4"]}})
    result, located, _ = await h.runtime.locate_element(request())
    assert located["layer"] == "T1"
    assert len(calls) == 2
    assert (len(frames.frames), len(frames.t0_reads)) == count
    assert not result.diagnostics.get("T1")


@pytest.mark.parametrize("order", [["T0", "T1", "T4"], ["T1", "T4"], ["T4", "T0", "T1"], ["T4", "T1"]])
async def test_reuse_preserves_element_policy_order_and_t4_conditions(reusable_runtime, order):
    h, frames = reusable_runtime("T1")
    h.runtime.input_monitor = Monitor()
    initial = await h.runtime.observe(APP, page_id=PAGE)
    coordinate = CachedCoordinate(
        x=POINT[0],
        y=POINT[1],
        verified_at="2026-11-13T00:00:00+08:00",
        conditions=LocatorConditions(
            page_id=PAGE,
            page_fingerprint=initial.diagnostics["page_fingerprint"],
            screen_width=initial.screen_width,
            screen_height=initial.screen_height,
            orientation=initial.orientation,
            keyboard_open=initial.keyboard_open,
            scroll_position=initial.scroll_signature,
            layout_signature=initial.layout_signature,
            guard="image",
            image_guards=build_image_guards(initial, h.runtime._ui(APP).pages[0], POINT),
        ),
    )
    h.runtime.session.effective_adjustments[APP] = AppOverride(
        locator_policy={PAGE: {ELEMENT: order}},
        coordinate_overrides={PAGE: {ELEMENT: coordinate}},
    )
    count = len(frames.frames), len(frames.t0_reads)
    result, located, _ = await h.runtime.locate_element(request())
    assert located["layer"] == ("T4" if order[0] == "T4" else "T1")
    assert (len(frames.frames), len(frames.t0_reads)) == count
    assert result.diagnostics["input_stamp"] == initial.diagnostics["input_stamp"]


async def test_input_during_capture_cannot_stamp_old_resources(reusable_runtime, monkeypatch):
    h, _ = reusable_runtime()
    monitor = h.runtime.input_monitor = Monitor()
    original = h.observer.capture_frame

    def capture(**kwargs):
        result = original(**kwargs)
        monitor.state["seq"] += 2
        return result

    monkeypatch.setattr(h.observer, "capture_frame", capture)
    result = await h.runtime.observe(APP, page_id=PAGE)
    assert result.diagnostics["input_stamp"] is None


async def test_policy_comparison_baseline_can_use_another_frame_of_the_same_input(
    reusable_runtime, monkeypatch
):
    h, _ = reusable_runtime("T1")
    h.runtime.input_monitor = Monitor()
    original = h.observer.capture_frame

    def capture(**kwargs):
        result = original(**kwargs)
        return result.model_copy(update={"image_hash": f"actual-frame-{h.observer.captures}"})

    monkeypatch.setattr(h.observer, "capture_frame", capture)
    await h.runtime.observe(APP, page_id=PAGE)
    h.observer.source = "T0"
    result = await h.runtime.act(
        request(
            action_type="press_key",
            key="android_back",
            target={"app_id": APP, "page_id": PAGE},
            expected_change={"type": "changed", "timeout_ms": 0},
        )
    )
    assert result["status"] == "success", result
    record = h.runtime.session.actions[result["action_id"]]
    baseline = record["verification_baselines"]["T0"]
    assert record["before"]["image_hash"] != baseline["image_hash"]
    assert (
        record["before"]["diagnostics"]["input_stamp"]
        == record["verification_before"]["diagnostics"]["input_stamp"]
    )
    assert record["verification_before"]["diagnostics"]["origin_eligible"] is False


async def test_input_after_preflight_refuses_before_driver(reusable_runtime, monkeypatch):
    h, _ = reusable_runtime()
    monitor = h.runtime.input_monitor = Monitor()
    original = h.runtime._revalidate

    def revalidate(*args, **kwargs):
        result = original(*args, **kwargs)
        monitor.state["seq"] += 2
        return result

    monkeypatch.setattr(h.runtime, "_revalidate", revalidate)
    result = await h.runtime.act(request())
    assert result["error"] == "E_STALE_OBSERVATION", result
    assert not h.driver.calls


async def test_input_between_fast_preflight_and_check_cannot_drop_required_stamp(
    reusable_runtime, monkeypatch
):
    h, _ = reusable_runtime()
    monitor = h.runtime.input_monitor = Monitor()
    original = h.runtime._preflight_observe

    async def preflight(*args):
        result = await original(*args)
        monitor.state["seq"] += 2
        return result

    monkeypatch.setattr(h.runtime, "_preflight_observe", preflight)
    result = await h.runtime.act(request())
    assert result["error"] == "E_STALE_OBSERVATION", result
    assert not h.driver.calls


async def test_input_after_new_preflight_also_retains_acquired_stamp(reusable_runtime, monkeypatch):
    h, _ = reusable_runtime()
    monitor = h.runtime.input_monitor = Monitor()
    original = h.runtime._preflight_observe

    async def preflight(req, before, located):
        monitor.state["seq"] += 2  # force actual fallback acquisition
        result = await original(req, before, located)
        assert result is not before
        assert result.diagnostics["input_stamp"]["seq"] == 2
        monitor.state["seq"] += 2
        return result

    monkeypatch.setattr(h.runtime, "_preflight_observe", preflight)
    result = await h.runtime.act(request())
    assert result["error"] == "E_STALE_OBSERVATION", result
    assert not h.driver.calls


async def test_delayed_source_uses_its_exact_stamp_across_constructor_race(reusable_runtime, monkeypatch):
    h, _ = reusable_runtime()
    monitor = h.runtime.input_monitor = Monitor()
    source = await h.runtime.observe(APP, page_id=PAGE)
    original = h.runtime.input_observation_valid

    def validate(*args, **kwargs):
        result = original(*args, **kwargs)
        monitor.state["seq"] += 2
        return result

    monkeypatch.setattr(h.runtime, "input_observation_valid", validate)
    scene = Scene(h.runtime, APP, page_id=PAGE, initial=source)
    result = await scene.observation()
    assert result.captured_at == source.captured_at
    assert result.diagnostics["input_stamp"] is None


async def test_input_check_records_the_same_snapshot_it_checked(reusable_runtime, monkeypatch):
    h, _ = reusable_runtime()
    h.runtime.input_monitor = Monitor()
    source = await h.runtime.observe(APP, page_id=PAGE)
    calls = []

    def snapshot():
        calls.append(True)
        return {"epoch": "test", "seq": len(calls) - 1, "ready": True, "input_active": False}

    monkeypatch.setattr(h.runtime, "input_snapshot", snapshot)
    check = h.runtime.input_reuse_check(source)
    assert len(calls) == 1
    assert check["matched"]
    assert check["current"]["seq"] == check["input_stamp"]["seq"]


@pytest.mark.parametrize("kind", ["active", "unready", "epoch", "generation", "back_only", "forged"])
async def test_proof_requires_registered_idle_ready_same_epoch(reusable_runtime, kind):
    h, _ = reusable_runtime()
    monitor = h.runtime.input_monitor = Monitor()
    obs = await h.runtime.observe(APP, page_id=PAGE)
    assert h.runtime.input_observation_valid(obs)
    if kind == "active":
        monitor.state["input_active"] = True
    elif kind == "unready":
        monitor.state["ready"] = False
    elif kind == "epoch":
        monitor.state["epoch"] = "restart"
    elif kind == "generation":
        h.runtime.session.generation += 1
    elif kind == "back_only":
        obs = obs.model_copy(update={"diagnostics": {**obs.diagnostics, "origin_eligible": False}})
        h.runtime._remember_observation(obs)
    else:
        obs = obs.model_copy(update={"screen_width": obs.screen_width + 1})
    assert not h.runtime.input_observation_valid(obs)


@pytest.mark.parametrize("text", [False, True])
def test_driver_guard_after_window_checks_covers_entire_input(monkeypatch, text):
    driver = CuaDriver(1, 2)
    driver._prepared_text = "文本"
    events = []

    def windows():
        events.append("windows")
        return [{"pid": 1, "window_id": 2, "bounds": {"width": 320, "height": 720}}]

    monkeypatch.setattr(driver, "list_windows", windows)
    monkeypatch.setattr(driver, "call", lambda tool, args: events.append(tool) or {})

    @contextmanager
    def guard():
        events.append("start")
        try:
            yield
        finally:
            events.append("end")

    driver.deliver(
        "type_text" if text else "tap", (50, 100), text="文本", clear_first=True, input_guard=guard
    )
    assert events == [
        "windows",
        "start",
        *(["click", "hotkey", "press_key", "hotkey"] if text else ["click"]),
        "end",
    ]
