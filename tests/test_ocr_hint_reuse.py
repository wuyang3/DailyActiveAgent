"""Offline OCR hint ordering, call-local preparation and candidate invalidation."""

import hashlib
from unittest.mock import Mock, call

import pytest
from PIL import Image
from test_ocr_hints import APP, HEADER_REGION, HintedOCR, LegacyOCR, ui_payload
from test_ocr_hints import runtime_factory as runtime_factory

from phone_agent.common.models import Observation, UIFile
from phone_agent.runtime import observation, verification_witness
from phone_agent.runtime.observation import Scene
from phone_agent.runtime.observation_resources import ocr_hints

HINTS = ["搜商品", "热门搜索", "搜索", "取消", "搜商品", "搜索", "优惠", "购物车", "管理", "结算"]


@pytest.fixture
def hint_ui():
    payload = ui_payload()
    page = payload["pages"][0]
    page["detection"]["key_elements"].extend(
        [
            {"strategy": "text", "value": r"商品\d+", "text_match": "regex"},
            {"strategy": "ocr", "value": r"标题\d+", "text_match": "regex"},
            {"strategy": "content_desc", "value": "仅锚点描述"},
        ]
    )
    page["elements"][0]["locators"].extend(
        [
            {"strategy": "text", "value": "搜商品", "text_match": "contains"},
            {"strategy": "ocr", "value": "搜索", "region": HEADER_REGION.model_dump()},
            {"strategy": "ocr", "value": r"数量\d+", "text_match": "regex"},
            {"strategy": "text", "value": r"合计\d+", "text_match": "regex"},
            {"strategy": "resource_id", "value": "fixture:id/label"},
        ]
    )
    page["elements"].append({"element_id": "discount", "locators": [{"strategy": "text", "value": "优惠"}]})
    return UIFile.model_validate(payload)


class RegionalHintedOCR(HintedOCR):
    def read_region_candidates(self, image, region, *, hints=None):
        self.calls.append(("regional", image, region, hints))
        return list(self.elements)


def track_preparation(monkeypatch, runtime):
    ui_reader = Mock(wraps=runtime._ui)
    extract = Mock(wraps=ocr_hints)
    monkeypatch.setattr(runtime, "_ui", ui_reader)
    monkeypatch.setattr(observation, "ocr_hints", extract)
    return ui_reader, extract


def start_trial(harness, ui):
    pending = harness.store.create_pending(
        {
            "skill_id": "ocr_hint_reuse_fixture",
            "targets": [
                {
                    "target_id": "ui",
                    "target_type": "ui",
                    "app_id": APP,
                    "payload": ui.model_dump(mode="json"),
                }
            ],
        }
    )
    trial = harness.runtime.trials.start("ocr_hint_reuse_fixture", pending["pending_id"])
    harness.runtime.session.trial_overlays[trial["trial_id"]] = trial["overlay"]
    return trial["trial_id"]


def change_candidate(runtime, trial_id):
    payload = runtime.session.trial_overlays[trial_id][0]["payload"]
    payload["pages"][-1]["elements"][-1]["locators"].append({"strategy": "ocr", "value": "候选新增标签"})


@pytest.mark.parametrize("empty", [False, True])
def test_hint_extraction_keeps_order_duplicates_and_input(hint_ui, empty):
    ui = UIFile(app_id=APP) if empty else hint_ui
    original = ui.model_dump_json()
    hints = ocr_hints(ui)
    assert hints == ([] if empty else HINTS)
    hints.append("caller-only")
    assert ocr_hints(ui) == ([] if empty else HINTS)
    assert ui.model_dump_json() == original


@pytest.mark.parametrize("region", [None, HEADER_REGION], ids=["full", "region"])
@pytest.mark.parametrize("empty", [False, True])
async def test_one_ui_lookup_and_extraction_per_ocr(runtime_factory, monkeypatch, hint_ui, region, empty):
    backend = RegionalHintedOCR()
    harness = runtime_factory(backend)
    ui = UIFile(app_id=APP) if empty else hint_ui
    harness.runtime.session.ui_cache[APP] = ui
    ui_reader, extract = track_preparation(monkeypatch, harness.runtime)
    scene = Scene(harness.runtime, APP)

    await scene.ensure_ocr(region=region)

    ui_reader.assert_called_once_with(APP, None)
    extract.assert_called_once_with(ui)
    assert len(backend.calls) == 1
    assert backend.calls[0][-1] == ([] if empty else HINTS)
    assert isinstance(backend.calls[0][-1], list)
    assert scene._ocr_parameters == (id(backend), 0.5, tuple([] if empty else HINTS))
    assert scene.reads == {"T0": 0, "frame": 1, "T1": 1}
    assert len(harness.captures) == 1


@pytest.mark.parametrize("empty", [False, True])
async def test_archived_hints_use_sorted_unique_baseline(tmp_path, monkeypatch, hint_ui, empty):
    baseline = UIFile(app_id=APP) if empty else hint_ui
    image = Image.new("RGB", (1240, 2772), "white")
    path = tmp_path / "archive.png"
    image.save(path)
    original = Observation(
        observation_id="hint-archive",
        captured_at=1,
        screen_width=1240,
        screen_height=2772,
        layout_signature="hint-archive-layout",
        screenshot_ref=str(path),
        diagnostics={"frame_sha256": hashlib.sha256(image.tobytes()).hexdigest()},
    )
    backend = HintedOCR()
    extract = Mock(wraps=ocr_hints)
    monkeypatch.setattr(verification_witness, "ocr_hints", extract)

    result = await verification_witness.archived_witness_observation(original, "T1", baseline, backend)

    extract.assert_called_once_with(baseline)
    assert backend.calls == [("hinted", str(path), [] if empty else sorted(set(HINTS)))]
    assert result.elements == backend.elements
    assert result.diagnostics["ocr_complete"] is True
    assert result.diagnostics["archive_reads"] == {"frame": 2, "xml": 0}
    assert result.diagnostics["device_reads"] == {"dump": 0, "frame": 0, "state": 0}


@pytest.mark.parametrize("region", [None, HEADER_REGION], ids=["full", "region"])
@pytest.mark.parametrize("app_id", [None, APP], ids=["no-app", "app"])
@pytest.mark.parametrize("missing_key", [False, True])
async def test_optional_app_and_parameter_key_preserve_hint_calls(
    runtime_factory, monkeypatch, hint_ui, region, app_id, missing_key
):
    backend = RegionalHintedOCR()
    harness = runtime_factory(backend)
    harness.runtime.session.ui_cache[APP] = hint_ui
    ui_reader, extract = track_preparation(monkeypatch, harness.runtime)
    scene = Scene(harness.runtime, app_id)
    key_reader = Mock(return_value=None) if missing_key else Mock(wraps=scene._ocr_parameter_key)
    monkeypatch.setattr(scene, "_ocr_parameter_key", key_reader)

    await scene.ensure_ocr(region=region)

    key_reader.assert_called_once_with()
    assert ui_reader.call_args_list == ([call(APP, None)] if app_id else [])
    assert extract.call_count == (1 if app_id else 0)
    assert len(backend.calls) == 1
    if app_id:
        assert backend.calls[0][-1] == HINTS
    elif region is None:
        assert backend.calls == [("legacy", harness.captures[0][1].screenshot_ref)]
    else:
        assert backend.calls[0] == ("regional", harness.captures[0][1].screenshot_ref, region, None)
    assert (scene._ocr_parameters is None) == missing_key
    assert scene.reads == {"T0": 0, "frame": 1, "T1": 1}


@pytest.mark.parametrize("region", [None, HEADER_REGION], ids=["full", "region"])
async def test_keyless_legacy_reader_does_not_request_hints(runtime_factory, monkeypatch, region):
    backend = LegacyOCR()

    def read_region(image, region):
        backend.calls.append(("regional", image, region))
        return list(backend.elements)

    backend.read_region_candidates = read_region
    harness = runtime_factory(backend)
    ui_reader, extract = track_preparation(monkeypatch, harness.runtime)
    scene = Scene(harness.runtime, APP)
    monkeypatch.setattr(scene, "_ocr_parameter_key", lambda: None)

    await scene.ensure_ocr(region=region)

    ui_reader.assert_not_called()
    extract.assert_not_called()
    assert len(backend.calls) == 1
    assert scene.ocr == backend.elements
    assert scene.reads == {"T0": 0, "frame": 1, "T1": 1}


@pytest.mark.parametrize("change", ["candidate", "confidence", "backend"])
async def test_next_ocr_rebuilds_current_trial_parameters(runtime_factory, monkeypatch, hint_ui, change):
    backend = RegionalHintedOCR()
    harness = runtime_factory(backend)
    trial_id = start_trial(harness, hint_ui)
    ui_reader, extract = track_preparation(monkeypatch, harness.runtime)
    scene = Scene(harness.runtime, APP, trial_id)
    await scene.ensure_ocr(region=HEADER_REGION)
    first_key = scene._ocr_parameters
    assert first_key == (id(backend), 0.5, tuple(HINTS))

    expected_hints = HINTS
    if change == "candidate":
        change_candidate(harness.runtime, trial_id)
        expected_hints = [*HINTS, "候选新增标签"]
    elif change == "confidence":
        backend.min_confidence = 0.75
    else:
        harness.runtime.cascade.ocr_backend = RegionalHintedOCR()
    current_backend = harness.runtime.cascade.ocr_backend

    await scene.ensure_ocr()

    assert ui_reader.call_args_list == [call(APP, trial_id), call(APP, trial_id)]
    assert extract.call_count == 2
    assert backend.calls[0][-1] == HINTS
    assert current_backend.calls[-1][-1] == expected_hints
    assert scene._ocr_parameters == (
        id(current_backend),
        getattr(current_backend, "min_confidence", 0.5),
        tuple(expected_hints),
    )
    assert scene._ocr_parameters != first_key
    assert scene.reads == {"T0": 0, "frame": 1, "T1": 2}
    assert len(harness.captures) == 1


@pytest.mark.parametrize("changed", [False, True])
async def test_restored_scene_rechecks_trial_hints_before_ocr_reuse(
    runtime_factory, monkeypatch, hint_ui, changed
):
    backend = RegionalHintedOCR()
    harness = runtime_factory(backend)
    trial_id = start_trial(harness, hint_ui)
    scene = Scene(harness.runtime, APP, trial_id)
    await scene.ensure_ocr()
    source = await scene.observation()
    frozen = source.model_dump()
    if changed:
        change_candidate(harness.runtime, trial_id)
    ui_reader, extract = track_preparation(monkeypatch, harness.runtime)

    restored = Scene(harness.runtime, APP, trial_id, initial=source)
    assert restored.ocr_done is not changed
    await restored.ensure_ocr()

    assert ui_reader.call_args_list == [call(APP, trial_id)] * (2 if changed else 1)
    assert extract.call_count == (2 if changed else 1)
    assert len(backend.calls) == (2 if changed else 1)
    assert backend.calls[-1][-1] == ([*HINTS, "候选新增标签"] if changed else HINTS)
    assert restored.reads == {"T0": 0, "frame": 0, "T1": 1 if changed else 0}
    assert len(harness.captures) == 1
    assert source.model_dump() == frozen
