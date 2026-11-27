"""Offline OCR hint contracts with real parsing, matching and Runtime snapshots.

Compiled Vision output is a reduced explicit fixture: a combined search header
and its true substring box are different records. Native process calls and phone
acquisition are mocked; no Swift helper, desktop driver or device is invoked.
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest
from PIL import Image
from scene_fakes import tree_snapshot

from phone_agent.common.errors import AgentError
from phone_agent.common.models import (
    EffectiveLocators,
    Locator,
    NormalizedRegion,
    Observation,
    Rect,
    Target,
    UiElement,
)
from phone_agent.config import AppConfig
from phone_agent.knowledge import KnowledgeStore
from phone_agent.perception import ocr
from phone_agent.perception.cascade import Cascade
from phone_agent.runtime.observation import Scene
from phone_agent.runtime.pipeline import Runtime

APP = "ocr_hint_fixture"
PACKAGE = "org.example.ocr_hint_fixture"


def record(text, bounds=(193, 337, 1162, 384), *, confidence=0.8):
    return {"text": text, "bounds": list(bounds), "confidence": confidence}


@pytest.fixture
def native_output(tmp_path, monkeypatch):
    """Keep actual Python argument building and result filtering, replacing I/O."""
    image = tmp_path / "截图 with spaces.png"
    image.write_bytes(b"mocked OCR process consumes inline JSON")
    executable = tmp_path / "compiled vision helper"
    state = SimpleNamespace(
        image=image,
        executable=executable,
        calls=[],
        records=[record("推荐商品 搜索")],
        returncode=0,
        stderr="",
    )

    def run(command, **options):
        state.calls.append((list(command), options))
        assert command[:2] == [str(executable), str(image.resolve())]
        payload = {
            "coordinate_space": "image_px_top_left",
            "image_width": 1240,
            "image_height": 2772,
            "observations": state.records,
        }
        return SimpleNamespace(
            returncode=state.returncode, stdout=json.dumps(payload, ensure_ascii=False), stderr=state.stderr
        )

    monkeypatch.setattr(ocr.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(ocr, "_vision_executable", lambda *args: executable)
    monkeypatch.setattr(ocr.subprocess, "run", run)
    return state


def test_hints_are_one_literal_unicode_json_argument_to_compiled_helper(native_output):
    backend = ocr.MacVisionOCRBackend(enabled=True, timeout_seconds=7)
    hints = ["搜索", '含"引号"', "$(literal)", "反斜杠\\与换行\n保留"]
    original = list(hints)

    backend.recognize_with_hints(str(native_output.image), hints)

    command, options = native_output.calls[0]
    assert len(command) == 3
    assert json.loads(command[2]) == sorted(hints)
    assert "搜索" in command[2]
    assert "\\u641c" not in command[2]
    assert hints == original
    assert options["encoding"] == "utf-8"
    assert options["timeout"] == 7
    assert not options.get("shell", False)
    assert not options["check"]


def test_duplicate_hints_are_deduplicated_before_sorted_256_token_cap(native_output):
    backend = ocr.MacVisionOCRBackend(enabled=True)
    hints = [f"label-{index:03d}" for index in reversed(range(300))] + ["label-000"] * 300
    backend.recognize_with_hints(str(native_output.image), hints)
    supplied = json.loads(native_output.calls[0][0][2])
    assert supplied == [f"label-{index:03d}" for index in range(256)]
    assert "label-255" in supplied
    assert "label-256" not in supplied


def test_hint_length_limit_counts_unicode_characters_and_preserves_literal_whitespace(native_output):
    backend = ocr.MacVisionOCRBackend(enabled=True)
    hints = ["", "搜" * 128, "搜" * 129, " 搜索 ", "搜索"]
    backend.recognize_with_hints(str(native_output.image), hints)
    supplied = json.loads(native_output.calls[0][0][2])
    assert set(supplied) == {"搜" * 128, " 搜索 ", "搜索"}
    assert " 搜索 " in supplied


@pytest.mark.parametrize("hints", [[], [""], ["超" * 129, ""]])
def test_empty_or_filtered_hints_preserve_legacy_two_argument_helper_call(native_output, hints):
    backend = ocr.MacVisionOCRBackend(enabled=True)
    backend.recognize_with_hints(str(native_output.image), hints)
    assert len(native_output.calls[0][0]) == 2
    assert not hasattr(backend, "_token_hints")


def test_hinted_calls_and_candidate_review_never_leak_hints_or_lower_default_threshold(native_output):
    native_output.records += [record("¥7.99/", (663, 1770, 854, 1822), confidence=0.3)]
    backend = ocr.MacVisionOCRBackend(enabled=True)
    original = dict(vars(backend))

    first = backend.recognize_with_hints(str(native_output.image), ["搜索"])
    review = backend.read_candidates(str(native_output.image))
    second = backend.recognize_with_hints(str(native_output.image), ["结算"])
    ordinary = backend.recognize(str(native_output.image))

    assert first == second == ordinary
    assert all(value.confidence >= 0.5 for value in ordinary)
    assert any(value.text == "¥7.99/" and value.confidence == 0.3 for value in review)
    assert [len(command) for command, _ in native_output.calls] == [3, 2, 3, 2]
    assert json.loads(native_output.calls[0][0][2]) == ["搜索"]
    assert json.loads(native_output.calls[2][0][2]) == ["结算"]
    assert vars(backend) == original
    assert backend.min_confidence == 0.5


@pytest.mark.parametrize("threshold", [0.3, 0.5, 0.8])
@pytest.mark.parametrize("cpu_only", [True, False])
def test_hints_copy_backend_and_retain_configured_threshold_and_options(monkeypatch, threshold, cpu_only):
    backend = ocr.MacVisionOCRBackend(
        enabled=True,
        timeout_seconds=13,
        min_confidence=threshold,
        cpu_only=cpu_only,
    )
    original = dict(vars(backend))
    readers = []

    def recognize(reader, image):
        readers.append(reader)
        assert image == "fixture.png"
        assert reader is not backend
        assert vars(reader) == {**original, "_token_hints": ["搜索"]}
        return []

    monkeypatch.setattr(ocr.MacVisionOCRBackend, "recognize", recognize)
    assert backend.recognize_with_hints("fixture.png", ["搜索", "搜索"]) == []
    assert len(readers) == 1
    assert vars(backend) == original


def test_cpu_profile_preserves_literal_hints_and_candidate_copy(native_output):
    backend = ocr.MacVisionOCRBackend(enabled=True, cpu_only=False)
    original = dict(vars(backend))
    backend.recognize_with_hints(str(native_output.image), ["搜索", "搜索"])
    backend.read_candidates(str(native_output.image))
    for index, (command, _) in enumerate(native_output.calls):
        assert len(command) == 4
        assert json.loads(command[2]) == (["搜索"] if index == 0 else [])
        assert json.loads(command[3]) == {"cpu_only": False}
    assert vars(backend) == original


def test_concurrent_hinted_reads_have_independent_hint_lists(monkeypatch):
    backend = ocr.MacVisionOCRBackend(enabled=True)
    rendezvous = Barrier(2)

    def recognize(reader, image):
        rendezvous.wait(timeout=5)
        return image, reader._token_hints, reader.min_confidence, reader is backend

    monkeypatch.setattr(ocr.MacVisionOCRBackend, "recognize", recognize)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(backend.recognize_with_hints, "first.png", ["搜索"])
        second = executor.submit(backend.recognize_with_hints, "second.png", ["结算"])
        assert first.result(timeout=5) == ("first.png", ["搜索"], 0.5, False)
        assert second.result(timeout=5) == ("second.png", ["结算"], 0.5, False)
    assert not hasattr(backend, "_token_hints")


def test_helper_failure_does_not_persist_hints_into_next_ordinary_call(native_output):
    backend = ocr.MacVisionOCRBackend(enabled=True)
    original = dict(vars(backend))
    native_output.returncode = 1
    native_output.stderr = '{"error":"E_OCR_FAILED","message":"offline fixture failure"}'
    with pytest.raises(AgentError) as caught:
        backend.recognize_with_hints(str(native_output.image), ["搜索"])
    assert caught.value.code == "E_OCR_FAILED"
    assert vars(backend) == original
    native_output.returncode = 0
    backend.recognize(str(native_output.image))
    assert [len(command) for command, _ in native_output.calls] == [3, 2]


def test_disabled_hinted_backend_performs_no_platform_or_process_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Disabled hinted OCR attempted I/O")

    monkeypatch.setattr(ocr.platform, "system", forbidden)
    monkeypatch.setattr(ocr.subprocess, "run", forbidden)
    backend = ocr.MacVisionOCRBackend()
    assert backend.recognize_with_hints("missing.png", ["搜索"]) == []
    assert vars(backend)["min_confidence"] == 0.5
    assert not hasattr(backend, "_token_hints")


@pytest.mark.parametrize("confidence", [0.3, 0.5, 0.8])
def test_substring_box_retains_parent_confidence_and_actual_geometry(native_output, confidence):
    native_output.records = [
        record("鲜里脊肉 搜索", confidence=confidence),
        record("搜索", (1057, 337, 1162, 384), confidence=confidence),
        record("搜索", (1060, 2500, 1220, 2580)),
    ]
    backend = ocr.MacVisionOCRBackend(enabled=True)
    elements = backend.recognize_with_hints(str(native_output.image), ["搜索"])
    header_tokens = [value for value in elements if value.text == "搜索" and value.bounds.top < 500]
    if confidence < 0.5:
        assert header_tokens == []
        assert len(elements) == 1
        return
    assert len(header_tokens) == 1
    assert header_tokens[0].confidence == confidence
    assert header_tokens[0].bounds == Rect(left=1057, top=337, right=1162, bottom=384)
    whole_line = next(value for value in elements if value.text == "鲜里脊肉 搜索")
    assert whole_line.bounds == Rect(left=193, top=337, right=1162, bottom=384)
    obs = Observation(
        observation_id="hinted_substring_frame",
        captured_at=1,
        screen_width=1240,
        screen_height=2772,
        page_id="search_input",
        layout_signature="fixture-header",
        elements=elements,
    )
    target = Target(
        app_id=APP,
        page_id="search_input",
        element_id="search",
        region={"left": 0.8, "top": 0.105, "right": 1, "bottom": 0.155},
        relative_offset=(-4, 0),
    )
    result = Cascade().locate(
        target, EffectiveLocators(structural=[Locator(strategy="ocr", value="搜索")], order=["T1"]), obs
    )
    assert result["status"] == "located"
    assert result["coordinates"] == [689.5, 360.5]
    assert result["anchor_element"]["bounds"] == header_tokens[0].bounds.model_dump()
    assert result["anchor_element"]["confidence"] == confidence
    assert result["element"] is None


def ui_payload():
    return {
        "app_id": APP,
        "app_package": PACKAGE,
        "pages": [
            {
                "page_id": "search_input",
                "detection": {
                    "key_elements": [
                        {"strategy": "ocr", "value": "搜商品"},
                        {"strategy": "text", "value": "热门搜索"},
                        {"strategy": "resource_id", "value": PACKAGE + ":id/header"},
                    ]
                },
                "elements": [
                    {
                        "element_id": "submit_search",
                        "locators": [
                            {"strategy": "ocr", "value": "搜索"},
                            {"strategy": "text", "value": "取消"},
                            {"strategy": "content_desc", "value": "仅描述定位"},
                        ],
                    }
                ],
            },
            {
                "page_id": "cart_list",
                "detection": {
                    "key_elements": [
                        {"strategy": "text", "value": "购物车"},
                        {"strategy": "ocr", "value": "管理"},
                    ]
                },
                "elements": [{"element_id": "checkout", "locators": [{"strategy": "text", "value": "结算"}]}],
            },
        ],
    }


def recognized_elements():
    return [
        UiElement(text="搜商品", source="T1", bounds=Rect(left=20, top=100, right=300, bottom=140)),
        UiElement(text="热门搜索", source="T1", bounds=Rect(left=20, top=600, right=300, bottom=640)),
        UiElement(text="搜索", source="T1", bounds=Rect(left=1057, top=337, right=1162, bottom=384)),
    ]


class LegacyOCR:
    """Adapter deliberately exposes the original recognize(image) contract only."""

    def __init__(self):
        self.calls = []
        self.elements = recognized_elements()

    def recognize(self, image):
        self.calls.append(("legacy", image))
        return list(self.elements)


class HintedOCR(LegacyOCR):
    def __init__(self):
        super().__init__()
        self.error = None

    def recognize_with_hints(self, image, hints):
        self.calls.append(("hinted", image, deepcopy(hints)))
        if self.error:
            raise self.error
        return list(self.elements)


@pytest.fixture
def runtime_factory(tmp_path):
    store = KnowledgeStore(tmp_path / "knowledge")
    store.write_knowledge("ui", APP, ui_payload())

    def make(backend, *, initial_elements=()):
        captures = []

        def capture_frame():
            obs = Observation(
                observation_id=f"hinted_runtime_{len(captures)}",
                captured_at=time.time(),
                screen_width=1240,
                screen_height=2772,
                app_package=PACKAGE,
                screenshot_ref=str(tmp_path / "saved-frame.png"),
                layout_signature="capture-layout",
                elements=[],
                diagnostics={"T0": "fixture tree unavailable"},
                keyboard_open=False,
            )
            captures.append((False, obs))
            return obs

        class ForbiddenDriver:
            def __getattr__(self, name):
                pytest.fail(f"Read-only observation accessed driver.{name}")

        runtime = Runtime(
            AppConfig(knowledge_root=str(store.root)),
            store,
            SimpleNamespace(
                capture_frame=capture_frame,
                read_tree=lambda mode="normal": tree_snapshot(
                    initial_elements,
                    app_package=PACKAGE,
                    mode=mode,
                    diagnostics={"T0": "fixture tree unavailable"} if not initial_elements else {},
                ),
                evidence_dir=tmp_path,
            ),
            ForbiddenDriver(),
            "hint_device",
            cascade=Cascade(backend),
        )
        return SimpleNamespace(runtime=runtime, store=store, backend=backend, captures=captures)

    return make


async def test_runtime_passes_all_text_ocr_locator_hints_from_ui_snapshot(runtime_factory):
    backend = HintedOCR()
    harness = runtime_factory(backend)
    result = await harness.runtime.observe(APP, page_id="search_input")
    assert result.page_id == "search_input"
    assert len(backend.calls) == 1
    kind, image, hints = backend.calls[0]
    assert kind == "hinted"
    assert image == harness.captures[0][1].screenshot_ref
    assert set(hints) == {"搜商品", "热门搜索", "搜索", "取消", "购物车", "管理", "结算"}
    assert PACKAGE + ":id/header" not in hints
    assert "仅描述定位" not in hints
    assert result.diagnostics["T0"] == "fixture tree unavailable"
    assert result.diagnostics["layout_source"] == "T1"
    assert result.diagnostics["page_fingerprint"]
    assert harness.runtime.session.observations[result.observation_id] == result


async def test_runtime_legacy_adapter_remains_usable_without_optional_method(runtime_factory):
    backend = LegacyOCR()
    harness = runtime_factory(backend)
    result = await harness.runtime.observe(APP, page_id="search_input")
    assert result.page_id == "search_input"
    assert backend.calls == [("legacy", harness.captures[0][1].screenshot_ref)]
    assert result.elements == backend.elements
    assert result.diagnostics["layout_source"] == "T1"


async def test_runtime_without_app_context_uses_legacy_call_even_on_hinted_adapter(runtime_factory):
    backend = HintedOCR()
    harness = runtime_factory(backend)
    result = await harness.runtime.observe()
    assert backend.calls == [("legacy", harness.captures[0][1].screenshot_ref)]
    assert result.page_id is None
    assert result.elements == backend.elements
    assert harness.runtime.session.ui_cache == {}


async def test_runtime_uses_session_ui_snapshot_after_disk_changes_then_new_session_gets_new_hints(
    runtime_factory,
):
    backend = HintedOCR()
    harness = runtime_factory(backend)
    await harness.runtime.observe(APP)
    original_hints = list(backend.calls[0][2])
    changed = ui_payload()
    changed["pages"][0]["elements"][0]["locators"].append({"strategy": "ocr", "value": "新增标签"})
    current = harness.store.query_knowledge("ui", APP)
    harness.store.write_knowledge("ui", APP, changed, expected_hash=current["content_hash"])

    await harness.runtime.observe(APP)

    assert backend.calls[1][2] == original_hints
    assert "新增标签" not in backend.calls[1][2]
    reloaded = runtime_factory(HintedOCR())
    await reloaded.runtime.observe(APP)
    assert "新增标签" in reloaded.backend.calls[0][2]


async def test_pending_ui_hints_are_visible_only_to_explicit_trial_observation(runtime_factory):
    backend = HintedOCR()
    harness = runtime_factory(backend)
    temporary = ui_payload()
    temporary["pages"][0]["elements"].append(
        {"element_id": "trial_label", "locators": [{"strategy": "ocr", "value": "候选独有标签"}]}
    )
    harness.store.create_pending(
        {
            "pending_id": "hint_pending",
            "skill_id": "hint_skill",
            "source": "demo",
            "targets": [
                {"target_id": "hint_target", "target_type": "ui", "app_id": APP, "payload": temporary}
            ],
        }
    )
    trial = harness.runtime.trials.start("hint_skill", "hint_pending")
    harness.runtime.session.trial_overlays[trial["trial_id"]] = trial["overlay"]
    baseline = harness.store.load_app_ui(APP).model_dump(mode="json")

    await harness.runtime.observe(APP, trial["trial_id"])
    await harness.runtime.observe(APP)

    assert "候选独有标签" in backend.calls[0][2]
    assert "候选独有标签" not in backend.calls[1][2]
    assert harness.store.load_app_ui(APP).model_dump(mode="json") == baseline


@pytest.mark.parametrize("force_ocr", [False, True])
async def test_runtime_preserves_native_fields_and_supplements_explicit_ocr(runtime_factory, force_ocr):
    backend = HintedOCR()
    native = [value.model_copy(update={"source": "T0"}) for value in recognized_elements()]
    native[0] = native[0].model_copy(update={"resource_id": PACKAGE + ":id/header"})
    harness = runtime_factory(backend, initial_elements=native)
    result = await harness.runtime.observe(APP, force_ocr=force_ocr)
    assert result.page_id == "search_input"
    if force_ocr:
        assert len(backend.calls) == 1
        assert backend.calls[0][0] == "hinted"
        assert [value for value in result.elements if value.source == "T0"] == native
        assert [value for value in result.elements if value.source == "T1"]
        assert result.diagnostics["layout_signatures"]["T0"]
        assert result.diagnostics["layout_signatures"]["T1"]
    else:
        assert backend.calls == []
        assert result.elements == native
        assert all(value.source == "T0" for value in result.elements)


@pytest.mark.parametrize(
    "error",
    [
        AgentError("E_OCR_FAILED", "fixture helper failed"),
        OSError("fixture image disappeared"),
        ValueError("fixture invalid OCR payload"),
    ],
)
async def test_hint_failure_retains_unknown_page_and_stopped_state_without_hidden_fallback(
    runtime_factory, error
):
    backend = HintedOCR()
    backend.error = error
    harness = runtime_factory(backend)
    harness.runtime.session.control_state = "needs_takeover"
    harness.runtime.session.generation = 3

    result = await harness.runtime.observe(APP)

    assert len(backend.calls) == 1
    assert backend.calls[0][0] == "hinted"
    assert result.page_id is None
    assert result.elements == []
    assert result.layout_signature is None
    assert "layout_source" not in result.diagnostics
    assert result.diagnostics["T1"] == str(error)
    assert result.diagnostics["T0"] == "fixture tree unavailable"
    assert harness.runtime.session.control_state == "needs_takeover"
    assert harness.runtime.session.generation == 3
    assert harness.runtime.session.actions == {}
    assert harness.runtime.session.observations[result.observation_id] == result


async def test_empty_hint_result_cannot_infer_page_from_requested_page_id_or_hint_strings(runtime_factory):
    backend = HintedOCR()
    backend.elements = []
    harness = runtime_factory(backend)
    result = await harness.runtime.observe(APP, page_id="search_input")
    assert "搜商品" in backend.calls[0][2]
    assert result.page_id is None
    assert result.elements == []
    assert "page_fingerprint" not in result.diagnostics
    assert "layout_source" not in result.diagnostics
    assert harness.runtime.session.control_state == "agent_active"


@pytest.fixture
def regional_output(tmp_path, monkeypatch):
    """Model native substring boxes for the archived raw line, without Swift I/O."""
    image = tmp_path / "saved-frame.png"
    Image.new("RGB", (1240, 2772), "white").save(image)
    executable = tmp_path / "cached-vision-helper"
    state = SimpleNamespace(image=image, calls=[], confidence=0.8)

    def run(command, **options):
        with Image.open(command[1]) as crop:
            assert crop.size == (1240, 320)
        hints = json.loads(command[2]) if len(command) == 3 else []
        state.calls.append((list(command), options, hints))
        # Raw text is from header-roi-ocr.json. These explicit native output
        # boxes use native crop pixels; only a native-reported substring is added.
        records = [
            record("《 搜商品", (65, 40, 360, 115), confidence=state.confidence),
            record("菜心", (159, 201, 268, 260), confidence=1),
            record("搜索", (1039, 204, 1136, 253), confidence=1),
        ]
        if "搜商品" in hints:
            records.append(record("搜商品", (156, 40, 360, 115), confidence=state.confidence))
        return SimpleNamespace(
            returncode=0,
            stderr="",
            stdout=json.dumps(
                {
                    "coordinate_space": "image_px_top_left",
                    "image_width": 1240,
                    "image_height": 320,
                    "observations": records,
                },
                ensure_ascii=False,
            ),
        )

    monkeypatch.setattr(ocr.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(ocr, "_vision_executable", lambda *args: executable)
    monkeypatch.setattr(ocr.subprocess, "run", run)
    return state


HEADER_REGION = NormalizedRegion(left=0, top=0.045, right=1, bottom=0.16)


@pytest.mark.parametrize("hints", [None, ["搜索", "搜商品", "搜索"]])
@pytest.mark.parametrize("cpu_only", [True, False])
def test_region_preserves_crop_pixels_and_offsets_native_boxes(tmp_path, monkeypatch, hints, cpu_only):
    """Exercise actual Pillow crop/PNG and production parser, replacing native I/O."""
    image = tmp_path / "archived-frame.png"
    original = Image.new("RGB", (1240, 2772), (31, 47, 63))
    # Distinct boundary/interior pixels detect crop shifts, padding and resizing.
    for point, color in (
        ((148, 124), (255, 0, 0)),
        ((1239, 443), (0, 255, 0)),
        ((702, 301), (0, 0, 255)),
        ((147, 124), (255, 255, 0)),
        ((148, 444), (255, 0, 255)),
    ):
        original.putpixel(point, color)
    original.save(image)
    before = image.read_bytes()
    expected_crop = original.crop((148, 124, 1240, 444))
    # Non-integral edges exercise floor(left/top) and ceil(right/bottom).
    region = NormalizedRegion(left=0.12, top=0.045, right=1, bottom=0.16)
    calls = []

    def forbidden_resize(*args, **kwargs):
        pytest.fail("Regional OCR must preserve native screenshot pixels")

    def run(command, **options):
        calls.append(command)
        assert options["stdin"] == ocr.subprocess.DEVNULL
        assert (json.loads(command[2]) if len(command) >= 3 else []) == sorted(set(hints or []))
        if not cpu_only:
            assert len(command) == 4 and json.loads(command[3]) == {"cpu_only": False}
        with Image.open(command[1]) as crop:
            assert crop.size == (1092, 320)
            assert crop.mode == expected_crop.mode
            assert crop.tobytes() == expected_crop.tobytes()
        return SimpleNamespace(
            returncode=0,
            stderr="",
            stdout=json.dumps(
                {
                    "coordinate_space": "image_px_top_left",
                    "image_width": 1092,
                    "image_height": 320,
                    "observations": [
                        record("口蘑", (6.25, 204.5, 117.75, 258.25), confidence=0.5),
                        record("候选", (200, 40, 260, 80), confidence=0.25),
                        record("低于候选阈值", (300, 40, 420, 80), confidence=0.24),
                    ],
                },
                ensure_ascii=False,
            ),
        )

    monkeypatch.setattr(Image.Image, "resize", forbidden_resize)
    monkeypatch.setattr(ocr.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(ocr, "_vision_executable", lambda *args: tmp_path / "cached-vision-helper")
    monkeypatch.setattr(ocr.subprocess, "run", run)
    backend = ocr.MacVisionOCRBackend(enabled=True, cpu_only=cpu_only)
    options_before = dict(vars(backend))
    hints_before = list(hints) if hints is not None else None

    elements = backend.read_region_candidates(str(image), region, hints=hints)

    assert len(calls) == 1
    assert [(e.text, e.confidence) for e in elements] == [("口蘑", 0.5), ("候选", 0.25)]
    assert elements[0].bounds == Rect(left=154.25, top=328.5, right=265.75, bottom=382.25)
    assert elements[1].bounds == Rect(left=348, top=164, right=408, bottom=204)
    assert not Path(calls[0][1]).exists()
    assert image.read_bytes() == before
    assert vars(backend) == options_before
    assert hints == hints_before


def test_region_hints_reach_native_split_and_map_actual_token_boxes_without_mutation(regional_output):
    backend = ocr.MacVisionOCRBackend(enabled=True)
    regional_output.confidence = 0.3
    hints = ["搜商品", "搜索", "未读到的字符串"]
    before = regional_output.image.read_bytes()
    original = dict(vars(backend))

    elements = backend.read_region_candidates(str(regional_output.image), HEADER_REGION, hints=hints)
    by_text = {value.text: value for value in elements}
    assert by_text["《 搜商品"].bounds == Rect(left=65, top=164, right=360, bottom=239)
    assert by_text["搜商品"].bounds == Rect(left=156, top=164, right=360, bottom=239)
    assert by_text["菜心"].bounds == Rect(left=159, top=325, right=268, bottom=384)
    assert by_text["搜商品"].confidence == by_text["《 搜商品"].confidence == 0.3
    assert "未读到的字符串" not in by_text
    assert regional_output.calls[0][2] == sorted(hints)
    assert hints == ["搜商品", "搜索", "未读到的字符串"]
    assert not Path(regional_output.calls[0][0][1]).exists()
    assert regional_output.image.read_bytes() == before
    assert vars(backend) == original

    unhinted = backend.read_region_candidates(str(regional_output.image), HEADER_REGION)
    assert "《 搜商品" in {value.text for value in unhinted}
    assert "搜商品" not in {value.text for value in unhinted}
    assert regional_output.calls[1][2] == []
    assert len(regional_output.calls) == 2


@pytest.mark.parametrize("confidence", [0.3, 0.8])
async def test_scene_regional_hints_identify_only_actual_tokens_above_existing_threshold(
    runtime_factory, regional_output, confidence
):
    regional_output.confidence = confidence
    backend = ocr.MacVisionOCRBackend(enabled=True)
    harness = runtime_factory(backend)
    ui = harness.runtime._ui(APP)
    page = ui.pages[0]
    detection = page.detection.model_copy(
        update={"key_elements": [Locator(strategy="ocr", value=word) for word in ("搜商品", "搜索")]}
    )
    harness.runtime.session.ui_cache[APP] = ui.model_copy(
        update={"pages": [page.model_copy(update={"detection": detection}), *ui.pages[1:]]}
    )
    scene = Scene(harness.runtime, APP, page_id="search_input", phase="verify", fixed_method="T1")
    await scene.ensure_ocr(region=HEADER_REGION)
    result = await scene.observation()

    assert len(regional_output.calls) == 1
    assert set(regional_output.calls[0][2]) == {"搜商品", "搜索", "取消", "购物车", "管理", "结算"}
    assert result.page_id == ("search_input" if confidence >= 0.5 else None)
    assert ("搜商品" in {value.text for value in result.elements}) == (confidence >= 0.5)
    assert all(value.confidence >= 0.5 for value in result.elements)
    assert result.diagnostics["resource_reads"] == {"T0": 0, "frame": 1, "T1": 1}
    assert result.diagnostics["ocr_complete"] is False
    assert result.diagnostics["ocr_regions"] == [list(HEADER_REGION.model_dump().values())]


@pytest.mark.parametrize("signature", ["old", "positional_only", "keyword", "kwargs"])
async def test_scene_regional_reader_signature_compatibility(runtime_factory, signature):
    backend = HintedOCR()
    harness = runtime_factory(backend)
    calls = []

    def collect(image, region, hints):
        calls.append((image, region, deepcopy(hints)))
        return list(backend.elements)

    if signature == "old":

        def reader(image, region):
            return collect(image, region, None)

    elif signature == "positional_only":

        def reader(image, region, hints=None, /):
            return collect(image, region, hints)

    elif signature == "keyword":

        def reader(image, region, *, hints=None):
            return collect(image, region, hints)

    else:

        def reader(image, region, **kwargs):
            return collect(image, region, kwargs.get("hints"))

    backend.read_region_candidates = reader
    scene = Scene(harness.runtime, APP, phase="verify", fixed_method="T1")
    await scene.ensure_ocr(region=HEADER_REGION)
    result = await scene.observation()
    assert len(calls) == 1 and calls[0][:2] == (harness.captures[0][1].screenshot_ref, HEADER_REGION)
    if signature in {"old", "positional_only"}:
        assert calls[0][2] is None
    else:
        assert set(calls[0][2]) == {"搜商品", "热门搜索", "搜索", "取消", "购物车", "管理", "结算"}
    assert backend.calls == []
    assert result.elements == backend.elements
    assert "T1" not in result.diagnostics


async def test_scene_regional_reader_typeerror_is_recorded_without_second_read(runtime_factory):
    backend = HintedOCR()
    calls = []

    def reader(image, region, *, hints=None):
        calls.append((image, region, hints))
        raise TypeError("actual regional recognition failure")

    backend.read_region_candidates = reader
    harness = runtime_factory(backend)
    scene = Scene(harness.runtime, APP, phase="verify", fixed_method="T1")
    await scene.ensure_ocr(region=HEADER_REGION)
    result = await scene.observation()
    assert len(calls) == 1 and "搜商品" in calls[0][2]
    assert backend.calls == []
    assert result.elements == [] and result.page_id is None
    assert result.diagnostics["verification_ocr_error"] == "actual regional recognition failure"
    assert result.diagnostics["resource_reads"] == {"T0": 0, "frame": 1, "T1": 1}
