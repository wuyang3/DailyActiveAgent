"""M2a integration over synthetic phone frames and real Runtime/YAML storage.

Only acquisition and desktop delivery are fake. Page recognition, locating,
postcondition verification, learning validation, session overlays and persistence
all execute their production implementations.
"""

from __future__ import annotations

import time
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from PIL import Image
from scene_fakes import FrameOCR, tree_snapshot

from phone_agent.common.errors import AgentError
from phone_agent.common.locator_merge import resolve
from phone_agent.common.models import (
    ActionRequest,
    CachedCoordinate,
    LearningUpdate,
    LocatorConditions,
    Observation,
    Origin,
    Rect,
    UiElement,
    UIFile,
)
from phone_agent.config import AppConfig
from phone_agent.device.cua_driver import WindowFrame
from phone_agent.device.observer import StateSnapshot
from phone_agent.knowledge import KnowledgeStore
from phone_agent.perception import Cascade
from phone_agent.perception.image_guards import build_image_guards
from phone_agent.runtime.pipeline import Runtime

APP = "learning_fixture"
DEVICE = "learning_device"
PAGE = "home"
ELEMENT = "search"
PACKAGE = "org.example.learning"
POINT = (200.0, 300.0)
PROMOTED = ["T4", "T0", "T1"]


def seed_ui(store, payload):
    """Preinstall a verified offline baseline in temporary YAML before session loading."""
    ui = UIFile.model_validate(payload)
    path = store.root / "Memory" / "apps" / ui.app_id / "ui.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(ui.model_dump(mode="json"), allow_unicode=True), encoding="utf-8")
    assert store.load_app_ui(ui.app_id) == ui


class FakeObserver:
    def __init__(self, evidence_dir: Path, source: str = "T0"):
        self.evidence_dir = evidence_dir
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self.source = source
        self.completed = False
        self.effect = True
        self.captures = 0
        self.tree_reads = []
        self.ocr = FrameOCR()

    def scene_elements(self):
        return [
            UiElement(
                text="测试首页", bounds=Rect(left=20, top=20, right=300, bottom=80), source=self.source
            ),
            UiElement(
                text="测试锚点", bounds=Rect(left=20, top=100, right=300, bottom=160), source=self.source
            ),
            UiElement(
                text="搜索",
                resource_id=f"{PACKAGE}:id/search",
                clickable=True,
                bounds=Rect(left=100, top=250, right=300, bottom=350),
                source=self.source,
            ),
            UiElement(
                text="搜索已完成" if self.completed and self.effect else "等待搜索",
                bounds=Rect(left=20, top=500, right=400, bottom=560),
                source=self.source,
            ),
        ]

    def read_tree(self, mode="normal"):
        self.tree_reads.append(mode)
        return tree_snapshot(
            self.scene_elements(), app_package=PACKAGE, mode=mode, evidence_dir=self.evidence_dir
        )

    def read_state(self, field):
        return StateSnapshot(PACKAGE, False if field == "keyboard_open" else None, time.time(), {})

    def capture_frame(self) -> Observation:
        self.captures += 1
        screenshot = str(self.evidence_dir / f"fixture_obs_{self.captures}.png")
        self.ocr.record(screenshot, self.scene_elements())
        if self.source == "T1":
            image = Image.new("RGB", (16, 16))
            image.putdata(
                [
                    ((x * 37) % 256, (y * 43) % 256, (x * 17 + y * 23) % 256)
                    for y in range(16)
                    for x in range(16)
                ]
            )
            image.resize((1080, 1920), Image.Resampling.NEAREST).save(screenshot)
        return Observation(
            observation_id=f"fixture_obs_{self.captures}",
            captured_at=time.time(),
            screen_width=1080,
            screen_height=1920,
            app_package=PACKAGE,
            keyboard_open=False,
            layout_signature="fixture-image",
            screenshot_ref=screenshot,
            image_hash="fixture-image",
            device_generation=1,
        )

    def reset_view(self):
        """Return to the exact layout where the learned element was observed."""
        self.completed = False


class FakeDriver:
    def __init__(self, observer: FakeObserver):
        self.observer = observer
        self.calls: list[dict] = []
        self.window_captures: list[Path] = []

    def capture_window(self, path: Path) -> WindowFrame:
        self.window_captures.append(path)
        return WindowFrame(pid=1, window_id=1, width=540, height=960, screenshot_path=path, bounds={})

    def deliver(self, action_type: str, point: tuple, *, input_guard=None, **kwargs) -> dict:
        with input_guard() if input_guard else nullcontext():
            self.calls.append({"action_type": action_type, "point": point, **kwargs})
            self.observer.completed = True
        return {"status": "delivered"}


@dataclass
class Harness:
    runtime: Runtime
    store: KnowledgeStore
    observer: FakeObserver
    driver: FakeDriver


@pytest.fixture
def make_runtime(tmp_path):
    root = tmp_path / "knowledge"
    store = KnowledgeStore(root)
    payload = {
        "app_id": APP,
        "app_package": PACKAGE,
        "pages": [
            {
                "page_id": PAGE,
                "detection": {
                    "key_elements": [
                        {"strategy": "text", "value": "测试首页"},
                        {"strategy": "text", "value": "测试锚点"},
                    ],
                    "title_pattern": "测试首页",
                },
                "elements": [
                    {
                        "element_id": ELEMENT,
                        "locators": [
                            {"strategy": "resource_id", "value": f"{PACKAGE}:id/search"},
                            {"strategy": "text", "value": "搜索"},
                        ],
                    }
                ],
            }
        ],
    }
    config = AppConfig(
        knowledge_root=str(root),
        window={"borderless": True},
        runtime={"jitter_pixels": 0, "minimum_interval_ms": 0, "hold_min_ms": 60, "hold_max_ms": 60},
    )
    count = 0

    def make(source="T0"):
        nonlocal count
        count += 1
        if count == 1:
            payload["pages"][0]["verification"] = {"method": "page_policy", "params": {}}
            seed_ui(store, payload)
        reopened = KnowledgeStore(root)
        observer = FakeObserver(tmp_path / f"captures_{count}", source=source)
        driver = FakeDriver(observer)
        runtime = Runtime(
            config, reopened, observer, driver, DEVICE, cascade=Cascade(ocr_backend=observer.ocr)
        )
        return Harness(runtime, reopened, observer, driver)

    return make


@pytest.mark.asyncio
async def test_recording_gate_blocks_direct_runtime_skill_actions(make_runtime):
    harness = make_runtime()
    harness.runtime.session.recording_active = True
    result = await harness.runtime.act(
        {"action_type": "tap", "target": {"app_id": APP, "page_id": PAGE, "element_id": ELEMENT}}
    )
    assert result["error"] == "E_RECORDING_ACTIVE"
    assert harness.observer.captures == 0
    assert harness.driver.calls == []


def request(**changes) -> ActionRequest:
    return ActionRequest.model_validate(
        {
            "action_type": "tap",
            "target": {"app_id": APP, "page_id": PAGE, "element_id": ELEMENT},
            "expected_change": {"type": "text_present", "value": "搜索已完成", "timeout_ms": 0},
            **changes,
        }
    )


async def confirmed(harness: Harness, **changes) -> dict:
    result = await harness.runtime.act(request(**changes))
    assert result["status"] == "success", result
    assert result["verification"] == "confirmed", result
    assert "evidence_error" not in result, result
    assert result["observations"]["before"] and result["observations"]["after"]
    evidence = harness.store.root / "Evidence/sessions" / harness.runtime.session.session_id
    records = [yaml.safe_load(path.read_text()) for path in evidence.glob("observation_*.yaml")]
    assert any(record["result"]["action_id"] == result["action_id"] for record in records)
    return result


def learning_update(harness: Harness, result: dict, **changes) -> LearningUpdate:
    before = Observation.model_validate(harness.runtime.session.actions[result["action_id"]]["before"])
    x, y = result["resolved"]["coordinates"]
    coordinate = CachedCoordinate(
        x=x,
        y=y,
        verified_at="2026-10-30T10:00:00+08:00",
        conditions=LocatorConditions(
            page_id=before.page_id,
            page_fingerprint=before.diagnostics["page_fingerprint"],
            screen_width=before.screen_width,
            screen_height=before.screen_height,
            orientation=before.orientation,
            scroll_position=before.scroll_signature,
            keyboard_open=before.keyboard_open,
            layout_signature=before.layout_signature,
            **(
                {
                    "guard": "image",
                    "image_guards": build_image_guards(before, harness.runtime._ui(APP).pages[0], (x, y)),
                }
                if before.scroll_signature is None
                else {}
            ),
        ),
    )
    return LearningUpdate.model_validate(
        {
            "action_id": result["action_id"],
            "app_id": APP,
            "page_id": PAGE,
            "element_id": ELEMENT,
            "coordinate": coordinate,
            "order": list(PROMOTED),
            **changes,
        }
    )


async def locate(harness: Harness):
    _, located, target = await harness.runtime.locate_element(request())
    ui = harness.runtime._ui(APP)
    effective = resolve(ui.pages[0], harness.runtime._override(APP), ELEMENT)
    assert target.app_id == APP and target.page_id == PAGE and target.element_id == ELEMENT
    return effective, located


@pytest.mark.asyncio
async def test_generic_page_change_cannot_authorize_coordinate_learning(make_runtime):
    harness = make_runtime()
    result = await confirmed(harness, expected_change={"type": "changed", "timeout_ms": 0})
    assert result["verification_scope"] == "observed_change"
    with pytest.raises(AgentError) as caught:
        await harness.runtime.apply_learning_update(learning_update(harness, result))
    assert caught.value.code == "E_UNVERIFIED_LEARNING"
    assert not harness.runtime.session.effective_adjustments
    assert not harness.runtime.session.persistence_dirty


def state(harness: Harness):
    return deepcopy(
        (
            harness.runtime.session.effective_adjustments,
            harness.runtime.session.persistence_dirty,
            harness.store.query_knowledge("device", DEVICE),
        )
    )


async def test_paste_only_cannot_supply_coordinate_learning_evidence(make_runtime):
    harness = make_runtime()
    payload = harness.store.load_app_ui(APP).model_dump(mode="json")
    payload["pages"][0]["elements"][0]["coordinate_learning"] = "fixed"
    seed_ui(harness.store, payload)
    baseline = state(harness)

    result = await confirmed(harness, action_type="type_text", text="中文", focus_first=False)

    assert "learning_update" not in result
    assert state(harness) == baseline
    assert harness.driver.window_captures == []
    assert harness.driver.calls[0]["point"] is None
    with pytest.raises(AgentError) as caught:
        await harness.runtime.apply_learning_update(learning_update(harness, result))
    assert caught.value.code == "E_UNVERIFIED_LEARNING"
    assert state(harness) == baseline


async def test_paste_only_keeps_existing_t4_applicability_and_phone_verification(make_runtime):
    harness = make_runtime()
    first = await confirmed(harness)
    await harness.runtime.apply_learning_update(learning_update(harness, first))
    harness.observer.reset_view()
    harness.driver.window_captures.clear()
    harness.driver.calls.clear()
    captures = harness.observer.captures

    result = await confirmed(harness, action_type="type_text", text="中文", focus_first=False)

    assert result["resolved"]["layer"] == "T4"
    assert harness.driver.window_captures == [] and len(harness.driver.calls) == 1
    assert harness.driver.calls[0]["point"] is harness.driver.calls[0]["expected_window_bounds"] is None
    assert harness.observer.captures - captures == 3


async def test_paste_only_failed_exact_text_verification_hands_back_without_replay(make_runtime, monkeypatch):
    harness = make_runtime()
    elements = harness.observer.scene_elements

    def retained_text():
        return [
            e.model_copy(update={"text": "旧文字中文"})
            if harness.observer.completed and e.resource_id == f"{PACKAGE}:id/search"
            else e
            for e in elements()
        ]

    monkeypatch.setattr(harness.observer, "scene_elements", retained_text)
    result = await harness.runtime.act(
        request(
            action_type="type_text",
            text="中文",
            focus_first=False,
            clear_first=False,
            expected_change={
                "type": "text_equals",
                "value": "中文",
                "timeout_ms": 0,
                "target": {"app_id": APP, "page_id": PAGE, "element_id": ELEMENT, "text": "中文"},
            },
        )
    )

    assert result["status"] == "needs_agent_action", result
    assert result["verification"] != "confirmed"
    assert harness.runtime.session.control_state == "agent_active"
    assert harness.observer.captures == 3
    assert harness.driver.window_captures == [] and len(harness.driver.calls) == 1
    following = await harness.runtime.act(request())
    assert following["status"] == "success" and len(harness.driver.calls) == 2


@pytest.mark.parametrize("source", ["T0", "T1"])
async def test_confirmed_action_learning_next_action_and_new_runtime_use_real_yaml(make_runtime, source):
    harness = make_runtime(source)
    runtime = harness.runtime
    baseline = runtime.session.device_config.model_dump()
    first = await confirmed(harness)
    assert first["resolved"]["layer"] == source
    assert first["resolved"]["coordinates"] == list(POINT)
    assert harness.driver.calls[0]["point"] == (100.0, 150.0)
    assert not runtime.session.effective_adjustments
    assert harness.store.load_device(DEVICE).overrides == {}

    update = learning_update(harness, first)
    learned = await runtime.apply_learning_update(update)
    assert learned["persisted"] is True
    assert runtime.session.persistence_dirty == {}
    assert APP in runtime.session.effective_adjustments
    assert runtime.session.device_config.model_dump() == baseline
    path = harness.store.root / "Memory/devices" / f"{DEVICE}.yaml"
    disk = yaml.safe_load(path.read_text())
    assert disk["overrides"][APP]["locator_policy"][PAGE][ELEMENT] == PROMOTED
    assert disk["overrides"][APP]["coordinate_overrides"][PAGE][ELEMENT] == update.coordinate.model_dump(
        mode="json"
    )

    harness.observer.reset_view()
    effective, next_location = await locate(harness)
    assert effective.order == PROMOTED and effective.coordinate_fallback == update.coordinate
    assert next_location["layer"] == "T4" and next_location["tiers_tried"] == ["T4"]
    second = await confirmed(harness)
    assert second["resolved"]["layer"] == "T4"
    assert APP in runtime.session.effective_adjustments
    assert runtime.session.device_config.model_dump() == baseline
    assert len(harness.driver.calls) == 2

    reopened = make_runtime(source)
    assert reopened.runtime.session.effective_adjustments == {}
    effective, location = await locate(reopened)
    assert effective.order == PROMOTED and effective.coordinate_fallback == update.coordinate
    assert location["layer"] == "T4"
    assert (await confirmed(reopened))["resolved"]["layer"] == "T4"


async def test_save_failure_keeps_overlay_and_dirty_until_complete_retry_succeeds(make_runtime, monkeypatch):
    harness = make_runtime()
    runtime = harness.runtime
    first = await confirmed(harness)
    update = learning_update(harness, first)
    baseline = runtime.session.device_config.model_dump()

    def disk_failure(*args, **kwargs):
        raise OSError("fixture: device YAML storage is unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(harness.store, "write_learning", disk_failure)
        failed = await runtime.apply_learning_update(update)
    assert failed["status"] == "session_applied" and failed["persisted"] is False
    assert "storage is unavailable" in failed["error"]
    assert runtime.session.persistence_dirty[update.action_id] == update.model_dump(mode="json")
    assert runtime.get_task_state()["dirty_updates"] == [update.action_id]
    assert harness.store.load_device(DEVICE).overrides == {}
    assert runtime.session.device_config.model_dump() == baseline

    harness.observer.reset_view()
    effective, location = await locate(harness)
    assert effective.order == PROMOTED and location["layer"] == "T4"
    assert (await confirmed(harness))["resolved"]["layer"] == "T4"
    assert update.action_id in runtime.session.persistence_dirty
    assert APP in runtime.session.effective_adjustments
    fresh = make_runtime()
    assert (await locate(fresh))[1]["layer"] == "T0"

    retried = await runtime.apply_learning_update(update)
    assert retried["persisted"] is True
    assert runtime.session.persistence_dirty == {}
    assert APP in runtime.session.effective_adjustments
    assert runtime.session.device_config.model_dump() == baseline
    assert (await locate(make_runtime()))[1]["layer"] == "T4"


async def test_stale_update_changes_next_location_and_is_reloaded(make_runtime):
    harness = make_runtime()
    result = await confirmed(harness)
    await harness.runtime.apply_learning_update(learning_update(harness, result))
    stale = LearningUpdate(
        action_id=result["action_id"],
        app_id=APP,
        page_id=PAGE,
        element_id=ELEMENT,
        stale=True,
        order=["T0", "T1", "T4"],
    )
    assert (await harness.runtime.apply_learning_update(stale))["persisted"] is True
    assert harness.store.load_device(DEVICE).overrides[APP].coordinate_overrides[PAGE][ELEMENT].stale
    harness.observer.reset_view()
    for candidate in (harness, make_runtime()):
        effective, located = await locate(candidate)
        assert effective.coordinate_fallback is None
        assert located["layer"] == "T0"


@pytest.mark.parametrize("case", ["unknown_action", "other_session", "unconfirmed", "implicit_postcondition"])
async def test_learning_rejects_missing_or_insufficient_action_evidence(make_runtime, case):
    harness = make_runtime()
    if case == "unconfirmed":
        harness.observer.effect = False
        result = await harness.runtime.act(request())
        assert result["status"] == "needs_agent_action" and result["verification"] != "confirmed"
    else:
        result = await confirmed(
            harness, **({"expected_change": None} if case == "implicit_postcondition" else {})
        )
    update = learning_update(harness, result)
    if case == "unknown_action":
        update = update.model_copy(update={"action_id": "act_never_executed"})
    elif case == "other_session":
        harness = make_runtime()
    before = state(harness)
    with pytest.raises(AgentError) as caught:
        await harness.runtime.apply_learning_update(update)
    assert caught.value.code == "E_UNVERIFIED_LEARNING"
    assert state(harness) == before


@pytest.mark.parametrize(
    "field,value", [("app_id", "another_app"), ("page_id", "another_page"), ("element_id", "another_element")]
)
async def test_learning_rejects_wrong_target_tuple_without_mutating_state(make_runtime, field, value):
    harness = make_runtime()
    result = await confirmed(harness)
    update = learning_update(harness, result, **{field: value})
    before = state(harness)
    with pytest.raises(AgentError) as caught:
        await harness.runtime.apply_learning_update(update)
    assert caught.value.code == "E_UNVERIFIED_LEARNING"
    assert state(harness) == before


async def test_confirmed_agent_coordinates_are_rejected_even_at_same_structural_point(make_runtime):
    harness = make_runtime()
    observation = await harness.runtime.observe(APP)
    result = await confirmed(
        harness,
        target={
            "app_id": APP,
            "page_id": PAGE,
            "element_id": ELEMENT,
            "coordinates": POINT,
        },
        origin=Origin(
            observation_id=observation.observation_id, device_generation=observation.device_generation
        ),
    )
    assert result["resolved"]["layer"] == "agent"
    assert result["resolved"]["coordinates"] == list(POINT)
    update = learning_update(harness, result)
    before = state(harness)
    with pytest.raises(AgentError) as caught:
        await harness.runtime.apply_learning_update(update)
    assert caught.value.code == "E_UNVERIFIED_LEARNING"
    assert state(harness) == before


async def test_learning_coordinate_must_equal_structural_action_location(make_runtime):
    harness = make_runtime()
    result = await confirmed(harness)
    update = learning_update(harness, result)
    coordinate = update.coordinate.model_copy(update={"x": update.coordinate.x + 1})
    before = state(harness)
    with pytest.raises(AgentError) as caught:
        await harness.runtime.apply_learning_update(update.model_copy(update={"coordinate": coordinate}))
    assert caught.value.code == "E_UNVERIFIED_LEARNING"
    assert state(harness) == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("page_id", "another_page"),
        ("page_fingerprint", "another_fingerprint"),
        ("screen_width", 720),
        ("screen_height", 1280),
        ("orientation", "landscape"),
        ("scroll_position", "scrolled"),
        ("keyboard_open", True),
        ("layout_signature", "another_layout"),
    ],
)
async def test_learning_conditions_must_match_verified_observation(make_runtime, field, value):
    harness = make_runtime()
    result = await confirmed(harness)
    update = learning_update(harness, result)
    conditions = update.coordinate.conditions.model_copy(update={field: value})
    coordinate = update.coordinate.model_copy(update={"conditions": conditions})
    before = state(harness)
    with pytest.raises(AgentError) as caught:
        await harness.runtime.apply_learning_update(update.model_copy(update={"coordinate": coordinate}))
    assert caught.value.code == "E_UNVERIFIED_LEARNING"
    assert state(harness) == before


async def test_order_only_success_cannot_discard_a_previously_unsaved_coordinate(make_runtime, monkeypatch):
    """Regression: repeated updates for one action must preserve unsaved fields."""
    harness = make_runtime()
    result = await confirmed(harness)
    update = learning_update(harness, result)

    def disk_failure(*args, **kwargs):
        raise OSError("fixture: first coordinate save failed")

    with monkeypatch.context() as patch:
        patch.setattr(harness.store, "write_learning", disk_failure)
        assert (await harness.runtime.apply_learning_update(update))["persisted"] is False
    assert update.action_id in harness.runtime.session.persistence_dirty
    order_only = LearningUpdate(
        action_id=result["action_id"],
        app_id=APP,
        page_id=PAGE,
        element_id=ELEMENT,
        order=["T4", "T1", "T0"],
    )
    await harness.runtime.apply_learning_update(order_only)
    harness.observer.reset_view()
    assert (await locate(harness))[1]["layer"] == "T4"
    persisted = (
        harness.store.load_device(DEVICE).overrides[APP].coordinate_overrides.get(PAGE, {}).get(ELEMENT)
    )
    # Either save the complete effective coordinate or keep that field pending.
    # A successful order-only write cannot acknowledge the earlier failed save.
    assert persisted == update.coordinate or any(
        pending.get("coordinate") == update.coordinate.model_dump(mode="json")
        for pending in harness.runtime.session.persistence_dirty.values()
    ), "Unpersisted coordinate was removed from dirty state by a later order-only update"


async def test_unconfirmed_postcondition_is_never_replayed_and_allows_new_actions(make_runtime):
    harness = make_runtime()
    harness.observer.effect = False
    result = await harness.runtime.act(request())
    assert result["status"] == "needs_agent_action"
    assert len(harness.driver.calls) == 1
    harness.observer.effect = True
    second = await harness.runtime.act(request())
    assert second["status"] == "success"
    assert len(harness.driver.calls) == 2


async def test_same_page_relayout_refreshes_structural_target_before_dispatch(make_runtime, monkeypatch):
    harness = make_runtime()
    read_tree = harness.observer.read_tree

    def moving(mode="normal"):
        tree = read_tree(mode=mode)
        if len(harness.observer.tree_reads) >= 2:
            current = list(tree.elements)
            old = current[2]
            current[2] = old.model_copy(
                update={
                    "bounds": old.bounds.model_copy(
                        update={"top": old.bounds.top + 50, "bottom": old.bounds.bottom + 50}
                    )
                }
            )
            return tree_snapshot(current, app_package=PACKAGE, mode=mode)
        return tree

    monkeypatch.setattr(harness.observer, "read_tree", moving)
    result = await harness.runtime.act(request())
    assert result["status"] == "success", result
    assert result["observation_refresh"]["to"] == result["observations"]["before"]
    assert harness.driver.calls[0]["point"] == pytest.approx((POINT[0] / 2, (POINT[1] + 50) / 2))


@pytest.mark.parametrize("action_type", ["tap", "type_text", "press_key"])
async def test_stop_while_observing_blocks_late_dispatch(make_runtime, monkeypatch, action_type):
    import asyncio
    import threading

    harness = make_runtime()
    entered, released = threading.Event(), threading.Event()
    capture = harness.observer.capture_frame

    def slow_capture():
        entered.set()
        assert released.wait(timeout=3)
        return capture()

    monkeypatch.setattr(harness.observer, "capture_frame", slow_capture)
    options = {"text": "中文", "focus_first": False} if action_type == "type_text" else {}
    if action_type == "press_key":
        options["key"] = "return"
    task = asyncio.create_task(harness.runtime.act(request(action_type=action_type, **options)))
    assert await asyncio.to_thread(entered.wait, 2)
    await harness.runtime.stop()
    released.set()
    result = await task
    assert result["status"] == "cancelled"
    assert harness.driver.calls == []
    assert harness.driver.window_captures == []
    assert harness.runtime.get_task_state()["control_state"] == "needs_takeover"


@pytest.mark.parametrize(
    "field,value",
    [
        ("scroll_signature", "synthetic_scrolled"),
        ("keyboard_open", True),
        ("layout_signature", "synthetic_relayout"),
    ],
)
async def test_explicit_old_origin_rejects_same_page_changes_without_delivery(
    make_runtime, monkeypatch, field, value
):
    harness = make_runtime()
    original = await harness.runtime.observe(APP)
    if field == "keyboard_open":
        capture = harness.observer.capture_frame
        monkeypatch.setattr(
            harness.observer, "capture_frame", lambda: capture().model_copy(update={field: value})
        )
    else:
        elements = harness.observer.scene_elements

        def changed_elements():
            current = elements()
            current.append(
                UiElement(text="新增现场节点", bounds=Rect(left=20, top=700, right=300, bottom=750))
            )
            return current

        monkeypatch.setattr(harness.observer, "scene_elements", changed_elements)
    result = await harness.runtime.act(
        request(
            target={"app_id": APP, "page_id": PAGE, "element_id": ELEMENT, "coordinates": POINT},
            origin=Origin(
                observation_id=original.observation_id,
                device_generation=original.device_generation,
                action_type="tap",
            ),
        )
    )

    assert result["status"] == "stale"
    assert result["error"] == "E_STALE_OBSERVATION"
    assert result["details"]["changed"] == (
        [field] if field == "keyboard_open" else ["scroll_signature", "layout_signature"]
    )
    current = harness.runtime.session.observations[result["observations"]["before"]]
    assert current.page_id == original.page_id == PAGE
    assert current.device_generation == original.device_generation
    assert harness.observer.captures == 2
    assert harness.driver.window_captures == []
    assert harness.driver.calls == []
