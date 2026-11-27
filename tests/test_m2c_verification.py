"""Fixed-plan preparation and local image evidence; synthetic data only."""

from __future__ import annotations

import builtins
import hashlib
import io
import subprocess
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from pydantic import ValidationError

from phone_agent.common import locator_merge
from phone_agent.common.errors import AgentError
from phone_agent.common.models import (
    ActionRequest,
    AppOverride,
    ExpectedChange,
    Observation,
    Page,
    Rect,
    Target,
    UiElement,
    UIFile,
    VerificationImageReference,
    VerificationRegion,
)
from phone_agent.perception.fingerprints import page_fingerprint
from phone_agent.perception.verification_image import (
    evaluate_verification_image,
    verification_conditions_match,
    verification_patch_digest,
)
from phone_agent.runtime.verification import for_method, prepare_verification

APP = "synthetic_app"
PACKAGE = "test.synthetic.app"
WIDTH, HEIGHT = 40, 60
PAGE_PATCHES = [(1, 1, 9, 7), (20, 1, 29, 7)]
TARGET_PATCH = (4, 30, 17, 39)


def spec(method="page_policy", **params):
    return {"method": method, "params": params}


def page(page_id="source", *, verification=spec(), field_verification=None, strategy="text"):
    return Page.model_validate(
        {
            "page_id": page_id,
            "detection": {
                "key_elements": [
                    {"strategy": strategy, "value": f"{page_id}-title"},
                    {"strategy": strategy, "value": f"{page_id}-anchor"},
                ]
            },
            "elements": [
                {
                    "element_id": "count",
                    "locators": [{"strategy": strategy, "value": "Count"}],
                    "verification": field_verification,
                }
            ],
            "verification": verification,
        }
    )


def ui(*pages):
    return UIFile(app_id=APP, app_package=PACKAGE, pages=list(pages or [page()]))


def target(page_id="source", element_id="count", **updates):
    return Target(app_id=APP, page_id=page_id, element_id=element_id, **updates)


def request(**updates):
    return ActionRequest.model_validate({"action_type": "tap", "target": target(), **updates})


def observation(**updates):
    return Observation.model_validate(
        {
            "observation_id": "synthetic-frame",
            "captured_at": 1,
            "screen_width": WIDTH,
            "screen_height": HEIGHT,
            "app_package": PACKAGE,
            "keyboard_open": False,
            "page_id": "source",
            "layout_signature": "synthetic-layout",
            "screenshot_ref": "/nonexistent/prepare-must-not-open-this.png",
            **updates,
        }
    )


def conditions(p, **updates):
    return {
        "screen_width": WIDTH,
        "screen_height": HEIGHT,
        "orientation": "portrait",
        "keyboard_open": False,
        "page_fingerprint": page_fingerprint(p),
        **updates,
    }


def region(p, *, element_id=None, bounds=(0, 0, WIDTH, HEIGHT), **updates):
    return VerificationRegion(
        kind="ocr_region",
        page_id=p.page_id,
        element_id=element_id,
        bounds=bounds,
        conditions=conditions(p, **updates),
        evidence_refs=["synthetic-proof"],
    )


def image_asset(p, *, element_id=None, hashes=None, **updates):
    bounds = PAGE_PATCHES + ([TARGET_PATCH] if element_id is not None else [])
    hashes = hashes or ["0" * 64] * len(bounds)
    return VerificationImageReference.model_validate(
        {
            "kind": "image_reference",
            "page_id": p.page_id,
            "element_id": element_id,
            "conditions": conditions(p, **updates),
            "evidence_refs": ["synthetic-proof"],
            "patches": [
                {"purpose": "page" if index < 2 else "target", "bounds": box, "sha256": digest}
                for index, (box, digest) in enumerate(zip(bounds, hashes, strict=True))
            ],
        }
    )


def prepare(expected=None, *, config=None, override=None, actual=None, before=None, req=None, **kwargs):
    actual = actual or target()
    return prepare_verification(
        req or request(),
        expected or ExpectedChange(type="element_present"),
        actual,
        config or ui(),
        override,
        before or observation(),
        **kwargs,
    )


def precondition(reason, call):
    with pytest.raises(AgentError) as exc:
        call()
    error = exc.value
    assert error.code == "E_PRECONDITION"
    assert error.details["reason"] == reason
    assert set(error.details["binding"]) == {"app_id", "page_id", "element_id"}
    assert "method" in error.details
    return error


def test_element_precedence_and_page_inheritance_have_explicit_provenance():
    inherited = prepare()
    assert inherited.source.scope == "page"
    assert inherited.source.element_id is None
    assert inherited.element_id == "count"
    assert inherited.source.path == f"apps/{APP}/ui.yaml"
    chosen = prepare(config=ui(page(field_verification=spec("page_policy"))))
    assert chosen.spec.method == "page_policy"
    assert asdict(chosen.source) == {
        "scope": "element",
        "app_id": APP,
        "page_id": "source",
        "element_id": "count",
        "path": f"apps/{APP}/ui.yaml",
    }
    assert chosen.bindings[0].target == target()
    assert chosen.config_hash != inherited.config_hash


@pytest.mark.parametrize("method", ["T0", "T1"])
def test_legacy_element_method_is_rejected_without_parent_fallback(method):
    config = ui(page(field_verification={"method": method, "params": {}}))
    error = precondition(
        "verification_legacy_method", lambda: prepare(ExpectedChange(type="element_present"), config=config)
    )
    assert error.details["method"] == method


def test_missing_semantic_spec_uses_page_policy_without_mutating_legacy_snapshot():
    p = page(verification=None)
    config = UIFile.model_validate(ui(p).model_dump())
    assert config.pages[0].verification is None
    assert prepare(config=config).method == "page_policy"
    assert config.pages[0].verification is None


@pytest.mark.parametrize("method", ["page_policy", "image", "agent_vision"])
def test_destination_page_selects_its_own_plan_without_identification(method):
    params = {"reference_ref": "destination-image"} if method == "image" else {}
    dest = page("destination", verification=spec(method, **params))
    override = AppOverride(verification_assets={"destination-image": image_asset(dest)})
    expected = ExpectedChange(type="page_id", value="destination")
    if method == "agent_vision":
        precondition("method_not_implemented", lambda: prepare(expected, config=ui(page(), dest)))
    else:
        prepared = prepare(
            expected,
            config=ui(page(), dest),
            override=override,
            before=observation(page_id=None, elements=[]),
        )
        assert (prepared.method, prepared.page_id, prepared.element_id) == (method, "destination", None)
        assert prepared.source.page_id == "destination"


def test_explicit_field_target_wins_over_action_and_hashes_actual_binding():
    config = ui(page(), page("destination", field_verification=spec("page_policy")))
    field = target("destination")
    prepared = prepare(ExpectedChange(type="text_equals", value="3", target=field), config=config)
    assert prepared.method == "page_policy"
    assert prepared.bindings[0].target == field
    assert prepared.source.scope == "element"


@pytest.mark.parametrize(
    ("kind", "value", "field", "needs_before"),
    [
        ("keyboard_state", "open", "keyboard_open", True),
        ("app_package", "test.other.app", "app_package", False),
    ],
)
def test_unbound_system_postconditions_use_builtin_state_even_without_ui_plan(
    kind, value, field, needs_before
):
    prepared = prepare(ExpectedChange(type=kind, value=value), config=ui(page(verification=None)))
    assert prepared.spec.method == "state"
    assert prepared.spec.params.field == field
    assert prepared.source.scope == "builtin"
    assert prepared.page_id is None and prepared.element_id is None
    assert prepared.requires_before == needs_before


def test_explicit_state_binding_requires_configuration_and_checks_field_capability():
    expected = ExpectedChange(type="keyboard_state", value="open", target=target(element_id=None))
    precondition("unsupported_postcondition", lambda: prepare(expected, config=ui(page(verification=None))))
    precondition(
        "unsupported_postcondition",
        lambda: prepare(expected, config=ui(page(verification=spec("state", field="app_package")))),
    )
    assert (
        prepare(expected, config=ui(page(verification=spec("state", field="keyboard_open")))).method
        == "state"
    )


def test_page_verification_order_is_independent_of_element_order():
    override = AppOverride(
        locator_policy={"source": {"count": ["T4", "T1"]}}, page_t0_dump_mode={"source": "compressed"}
    )
    prepared = prepare(override=override)
    assert prepared.method == "page_policy" and prepared.dump_mode == "compressed"
    assert prepared.configured_order == ("T0", "T1", "T4")
    assert prepared.execution_order == ("T0", "T1")
    assert prepared.bindings[0].allowed_t0 is True


@pytest.mark.parametrize(
    "override",
    [
        AppOverride(default_locator_policy=["T1", "T4"]),
        AppOverride(page_locator_policy={"source": ["T1"]}),
        AppOverride(default_locator_policy=["T1"], page_locator_policy={"source": ["T0"]}),
    ],
)
def test_app_page_t0_read_ban_survives_allow_gate(override):
    if override.page_locator_policy.get("source") == ["T0"]:
        precondition("verification_policy_empty", lambda: prepare(override=override, allowed_gate=True))
    else:
        prepared = prepare(override=override, allowed_gate=True)
        assert prepared.execution_order == ("T1",)
        assert prepared.bindings[0].allowed_t0 is False


@pytest.mark.parametrize("gate", [False, {}, {(APP, "other"): True}, {(APP, "source"): False}])
def test_explicit_gate_fails_closed(gate):
    prepared = prepare(allowed_gate=gate)
    assert prepared.execution_order == ("T1",)
    assert prepared.bindings[0].allowed_t0 is False
    assert ("T0", "t0_read_forbidden") in prepared.skipped_layers


def test_permission_and_dump_mode_use_destination_not_action_page():
    expected = ExpectedChange(type="page_id", value="destination")
    override = AppOverride(
        page_locator_policy={"source": ["T1"]}, page_t0_dump_mode={"destination": "compressed"}
    )
    prepared = prepare(
        expected,
        config=ui(page(), page("destination")),
        override=override,
        allowed_gate={(APP, "destination"): True},
    )
    assert prepared.dump_mode == "compressed"


@pytest.mark.parametrize(
    ("method", "strategy", "expected", "reason"),
    [
        ("T0", "ocr", ExpectedChange(type="page_id", value="source"), "detection_source_unavailable"),
        ("T1", "resource_id", ExpectedChange(type="page_id", value="source"), "detection_source_unavailable"),
        (
            "T1",
            "content_desc",
            ExpectedChange(type="page_id", value="source"),
            "detection_source_unavailable",
        ),
        ("T1", "text", ExpectedChange(type="element_focused"), "unsupported_postcondition"),
        ("image", "text", ExpectedChange(type="text_equals", value="42"), "unsupported_postcondition"),
        ("image", "text", ExpectedChange(type="element_absent"), "unsupported_postcondition"),
    ],
)
def test_source_and_method_capabilities_are_checked_before_delivery(method, strategy, expected, reason):
    params = {"reference_ref": "unused"} if method == "image" else {}
    semantic = method in {"T0", "T1"}
    error = precondition(
        "verification_policy_empty" if semantic else reason,
        lambda: prepare(
            expected,
            config=ui(
                page(verification=spec("page_policy" if semantic else method, **params), strategy=strategy)
            ),
            override=AppOverride(page_locator_policy={"source": [method]}) if semantic else None,
        ),
    )
    if semantic:
        assert (method, reason) in error.details["skipped_layers"]


def test_field_requires_source_usable_locators_and_override_can_supply_them():
    p = page(verification=spec("page_policy"))
    data = p.model_dump()
    data["elements"][0]["locators"] = [{"strategy": "resource_id", "value": "id"}]
    p = Page.model_validate(data)
    policy = AppOverride(page_locator_policy={"source": ["T1"]})
    error = precondition("verification_policy_empty", lambda: prepare(config=ui(p), override=policy))
    assert ("T1", "locator_source_unavailable") in error.details["skipped_layers"]
    override = AppOverride.model_validate(
        {
            "page_locator_policy": {"source": ["T1"]},
            "locator_overrides": {
                "source": {
                    "count": [
                        {"strategy": "ocr", "value": "Count"},
                    ]
                }
            },
        }
    )
    assert prepare(config=ui(p), override=override).execution_order == ("T1",)


def test_numeric_and_changed_request_baselines_without_reading_or_matching_before():
    before = observation(elements=[], page_id=None)
    numeric = prepare(ExpectedChange(type="number_delta", value="1", target=target()), before=before)
    changed = prepare(ExpectedChange(type="changed"), before=before)
    assert numeric.requires_before and changed.requires_before
    assert numeric.bindings[0].target.element_id == "count"
    assert changed.element_id is None
    assert not prepare(ExpectedChange(type="text_equals", value="7")).requires_before


def test_parameterized_field_and_actual_page_fill_missing_expected_target_page():
    expected = ExpectedChange(type="text_equals", value="hello", target=Target(app_id=APP, text="label"))
    prepared = prepare(expected)
    assert prepared.bindings[0].target == Target(app_id=APP, page_id="source", text="label")
    assert prepared.source.scope == "page"


def test_any_of_destination_pages_share_one_compatible_t0_acquisition():
    expected = ExpectedChange(
        type="any_of",
        alternatives=[
            ExpectedChange(type="page_id", value="destination"),
            ExpectedChange(type="number_delta", value="1", target=target()),
        ],
    )
    prepared = prepare(expected, config=ui(page(), page("destination")))
    assert prepared.method == "page_policy"
    assert [b.page_id for b in prepared.bindings] == ["destination", "source"]
    assert prepared.requires_before
    assert len({b.dump_mode for b in prepared.bindings}) == 1


def test_any_of_incompatible_dump_modes_fail_before_delivery():
    dest = page("destination")
    expected = ExpectedChange(
        type="any_of",
        alternatives=[
            ExpectedChange(type="page_id", value="destination"),
            ExpectedChange(type="page_id", value="source"),
        ],
    )
    override = AppOverride(
        page_t0_dump_mode={"destination": "compressed"},
    )
    precondition(
        "incompatible_any_of",
        lambda: prepare(expected, config=ui(page(), dest), override=override),
    )


def test_any_of_destination_orders_and_permissions_keep_independent_plans():
    expected = ExpectedChange(
        type="any_of",
        alternatives=[
            ExpectedChange(type="page_id", value="destination"),
            ExpectedChange(type="page_id", value="source"),
        ],
    )
    prepared = prepare(
        expected,
        config=ui(page(), page("destination")),
        override=AppOverride(page_locator_policy={"destination": ["T1", "T4"]}),
    )
    assert prepared.execution_order == ()
    assert [p.execution_order for p in prepared.branches] == [("T1",), ("T0", "T1")]
    assert [p.bindings[0].allowed_t0 for p in prepared.branches] == [False, True]


def test_any_of_t1_full_frame_and_region_keep_independent_plans():
    dest = page("destination", verification=spec("page_policy", region_ref="dest-region"))
    expected = ExpectedChange(
        type="any_of",
        alternatives=[
            ExpectedChange(type="page_id", value="source"),
            ExpectedChange(type="page_id", value="destination"),
        ],
    )
    prepared = prepare(
        expected,
        config=ui(page(verification=spec("page_policy")), dest),
        override=AppOverride(verification_assets={"dest-region": region(dest)}),
    )
    assert len(prepared.branches) == 2
    assert prepared.branches[0].asset is None
    assert prepared.branches[1].asset == region(dest)


def test_internal_fixed_t1_witness_region_aliases_share_identical_capture():
    # Historical T1 Evidence uses the internal fixed compiler. Active legacy
    # bindings are rejected by the separate preparation and Runtime tests.
    source = page(verification={"method": "T1", "params": {"region_ref": "a"}})
    dest = page("destination", verification={"method": "T1", "params": {"region_ref": "b"}})
    expected = ExpectedChange(
        type="any_of",
        alternatives=[
            ExpectedChange(type="page_id", value="source"),
            ExpectedChange(type="page_id", value="destination"),
        ],
    )
    prepared = prepare(
        expected,
        config=ui(source, dest),
        override=AppOverride(verification_assets={"a": region(source), "b": region(dest)}),
        allow_legacy=True,
    )
    assert len(prepared.bindings) == 2
    assert prepared.method == "T1"


def test_nested_any_of_flattens_without_choosing_methods_in_order():
    expected = ExpectedChange(
        type="any_of",
        alternatives=[
            ExpectedChange(type="element_present"),
            ExpectedChange(
                type="any_of",
                alternatives=[
                    ExpectedChange(type="text_present", value="x"),
                    ExpectedChange(type="page_id", value="source"),
                ],
            ),
        ],
    )
    assert len(prepare(expected).bindings) == 3


def test_cross_app_requires_explicit_loaded_snapshot_and_override_scope():
    other = ui().model_copy(update={"app_id": "other"})
    expected = ExpectedChange(type="page_id", value="source", target=Target(app_id="other"))
    precondition("app_not_loaded", lambda: prepare(expected))
    prepared = prepare(expected, config={APP: ui(), "other": other}, override={})
    assert prepared.app_id == "other"
    precondition(
        "override_app_scope_ambiguous",
        lambda: prepare(expected, config={APP: ui(), "other": other}, override=AppOverride()),
    )


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"screen_width": WIDTH + 1}, "asset_dimensions_mismatch"),
        ({"orientation": "landscape"}, "asset_orientation_mismatch"),
        ({"page_fingerprint": "old-rules"}, "asset_fingerprint_mismatch"),
    ],
)
def test_asset_static_conditions_are_checked_before_delivery(changes, reason):
    p = page(verification=spec("image", reference_ref="image"))
    asset = image_asset(p, element_id="count", **changes)
    precondition(
        reason, lambda: prepare(config=ui(p), override=AppOverride(verification_assets={"image": asset}))
    )


def test_after_keyboard_layout_and_scroll_are_deferred_by_prepare():
    p = page("destination", verification=spec("image", reference_ref="image"))
    asset = image_asset(
        p, keyboard_open=True, layout_signature="future-layout", scroll_position="future-scroll"
    )
    prepared = prepare(
        ExpectedChange(type="page_id", value="destination"),
        config=ui(page(), p),
        override=AppOverride(verification_assets={"image": asset}),
        before=observation(),
    )
    assert prepared.asset == asset


def test_asset_scope_kind_missing_and_device_identity_errors():
    p = page(verification=spec("image", reference_ref="image"))
    precondition("asset_missing", lambda: prepare(config=ui(p)))
    foreign_page = image_asset(page("other"))
    precondition(
        "asset_scope_mismatch",
        lambda: prepare(config=ui(p), override=AppOverride(verification_assets={"image": foreign_page})),
    )
    precondition(
        "asset_kind_mismatch",
        lambda: prepare(
            config=ui(p), override=AppOverride(verification_assets={"image": region(p, element_id="count")})
        ),
    )
    asset = image_asset(p, element_id="count")
    precondition(
        "asset_device_mismatch",
        lambda: prepare(
            config=ui(p),
            override=AppOverride(verification_assets={"image": asset}),
            device_id="a",
            before=observation(diagnostics={"device_id": "b"}),
        ),
    )


def test_image_element_requires_explicit_matching_asset_target_and_no_dynamic_constraints():
    p = page(verification=spec("image", reference_ref="image"))
    precondition(
        "asset_scope_mismatch",
        lambda: prepare(config=ui(p), override=AppOverride(verification_assets={"image": image_asset(p)})),
    )
    precondition(
        "unsupported_image_target_constraint",
        lambda: prepare(config=ui(p), actual=target(text="dynamic-price")),
    )
    precondition(
        "image_requires_element_id",
        lambda: prepare(config=ui(p), actual=target(element_id=None, text="arbitrary element")),
    )


def test_t1_page_region_for_field_requires_declared_complete_target_coverage():
    p = page(verification=spec("page_policy", region_ref="region"))
    override = AppOverride(verification_assets={"region": region(p, bounds=(0, 0, WIDTH, 30))})
    precondition("region_target_coverage_unknown", lambda: prepare(config=ui(p), override=override))
    prepared = prepare(
        config=ui(p),
        override=override,
        actual=target(region={"left": 0, "top": 0, "right": 1, "bottom": 0.5}),
    )
    assert prepared.asset.kind == "ocr_region"
    precondition(
        "region_target_not_covered",
        lambda: prepare(
            config=ui(p),
            override=override,
            actual=target(region={"left": 0, "top": 0, "right": 1, "bottom": 0.75}),
        ),
    )
    bound = AppOverride(verification_assets={"region": region(p, element_id="count")})
    assert prepare(config=ui(p), override=bound).method == "page_policy"


def test_prepare_is_pure_with_zero_hidden_io_and_snapshot_copies(monkeypatch):
    p = page(verification=spec("image", reference_ref="image"))
    config = ui(p)
    override = AppOverride(verification_assets={"image": image_asset(p, element_id="count")})
    inputs = (config.model_dump_json(), override.model_dump_json())

    def forbidden(*args, **kwargs):
        raise AssertionError("prepare attempted hidden I/O")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(io, "open", forbidden)
    monkeypatch.setattr(Image, "open", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(locator_merge, "resolve_order", forbidden)
    prepared = prepare(config=config, override=override)
    again = prepare(config=config, override=override)
    assert prepared == again
    assert prepared.asset is not override.verification_assets["image"]
    prepared.asset.evidence_refs.append("local-only-mutation")
    assert (config.model_dump_json(), override.model_dump_json()) == inputs


def test_hashes_bind_config_asset_and_resolved_target_versions():
    p = page(verification=spec("image", reference_ref="image"))
    original = image_asset(p, element_id="count")
    changed = image_asset(p, element_id="count", hashes=["1" * 64] * 3)
    first = prepare(config=ui(p), override=AppOverride(verification_assets={"image": original}))
    second = prepare(config=ui(p), override=AppOverride(verification_assets={"image": changed}))
    assert first.config_hash == second.config_hash
    assert first.asset_hash != second.asset_hash
    assert first.asset_hash.startswith("sha256:")
    assert (
        prepare(ExpectedChange(type="element_present")).config_hash
        != prepare(ExpectedChange(type="page_id", value="source")).config_hash
    )


@pytest.fixture
def frame(tmp_path):
    path = tmp_path / "synthetic.png"
    image = Image.new("RGB", (WIDTH, HEIGHT))
    image.putdata(
        [
            ((x * 13 + y) % 256, (y * 17 + x) % 256, (x * y + 31) % 256)
            for y in range(HEIGHT)
            for x in range(WIDTH)
        ]
    )
    image.save(path)
    return path


def bound_image(frame, *, element_id=None, **condition_updates):
    p = page()
    boxes = PAGE_PATCHES + ([TARGET_PATCH] if element_id else [])
    hashes = [verification_patch_digest(frame, box) for box in boxes]
    return p, image_asset(p, element_id=element_id, hashes=hashes, **condition_updates)


def image_check(frame, *, asset=None, p=None, element_id=None, expected=None, after=None, **kwargs):
    if p is None:
        p, default = bound_image(frame, element_id=element_id)
        asset = asset or default
    expected = expected or ExpectedChange(
        type="element_present" if element_id else "page_id", value=p.page_id
    )
    return evaluate_verification_image(
        expected,
        after or observation(screenshot_ref=str(frame)),
        asset,
        app_id=APP,
        page=p,
        element_id=element_id,
        app_package=PACKAGE,
        **kwargs,
    )


@pytest.mark.parametrize("known_page", [None, "previous_page", "source"])
def test_image_page_confirmed_only_by_matching_pixels_without_after_page_recognition(frame, known_page):
    result = image_check(frame, after=observation(screenshot_ref=str(frame), page_id=known_page))
    assert result.verification == "confirmed"
    assert result.reason == "patches_matched"
    assert len(result.patch_hashes) == 2


def test_element_image_confirms_matching_explicit_target_patch(frame):
    p, asset = bound_image(frame, element_id="count")
    expected = ExpectedChange(type="element_present", target=target())
    assert (
        evaluate_verification_image(
            expected,
            observation(screenshot_ref=str(frame), page_id=None),
            asset,
            app_id=APP,
            page=p,
            element_id="count",
            app_package=PACKAGE,
        ).verification
        == "confirmed"
    )
    assert image_check(frame, p=p, asset=asset, expected=expected).verification == "unverifiable"
    wrong = ExpectedChange(type="element_present", target=target(element_id="other"))
    assert (
        image_check(frame, p=p, asset=asset, expected=wrong, element_id="count").verification
        == "unverifiable"
    )


@pytest.mark.parametrize("patch_index", [0, 1, 2])
def test_any_page_or_target_pixel_mismatch_prevents_confirmation(frame, patch_index):
    p, asset = bound_image(frame, element_id="count")
    box = [*PAGE_PATCHES, TARGET_PATCH][patch_index]
    with Image.open(frame) as source:
        image = source.convert("RGB")
    image.putpixel(box[:2], (250, 251, 252))
    image.save(frame)
    result = image_check(frame, p=p, asset=asset, element_id="count")
    assert result.verification == "unverifiable"
    assert result.reason == "reference_mismatch"


@pytest.mark.parametrize(
    "change",
    [
        {"keyboard_open": None},
        {"keyboard_open": True},
        {"screen_width": WIDTH + 1},
        {"orientation": "landscape"},
        {"app_package": "foreign"},
        {"app_package": None},
        {"diagnostics": {"device_id": "foreign-device"}},
    ],
)
def test_after_metadata_mismatches_are_unknown_without_reading_another_method(frame, change):
    result = image_check(frame, after=observation(screenshot_ref=str(frame), **change), device_id="device")
    assert result.verification == "unverifiable"
    assert result.reason == "conditions_mismatch"


def test_after_fingerprint_layout_and_scroll_conditions(frame):
    p, asset = bound_image(frame, layout_signature="future-layout", scroll_position="future-scroll")
    assert image_check(frame, p=p, asset=asset).reason == "conditions_mismatch"
    after = observation(
        screenshot_ref=str(frame), layout_signature="future-layout", scroll_signature="future-scroll"
    )
    assert image_check(frame, p=p, asset=asset, after=after).verification == "confirmed"
    changed_page = page(strategy="resource_id")
    assert not verification_conditions_match(asset.conditions, after, changed_page)


@pytest.mark.parametrize("kind", ["text_present", "text_equals", "number_delta", "element_absent", "changed"])
def test_image_never_claims_text_dynamic_numeric_absence_or_changed_evidence(frame, kind):
    expected = ExpectedChange(type=kind, value="1", target=target())
    result = image_check(frame, expected=expected)
    assert result.verification == "unverifiable" and result.reason == "unsupported_postcondition"


def test_corrupt_missing_cropped_and_uniform_images_remain_unknown(frame, tmp_path):
    p, asset = bound_image(frame)
    frame.write_bytes(b"invalid PNG")
    assert image_check(frame, p=p, asset=asset).reason == "screenshot_unreadable"
    assert (
        image_check(frame, p=p, asset=asset, after=observation(screenshot_ref=None)).reason
        == "screenshot_missing"
    )
    Image.new("RGB", (WIDTH // 2, HEIGHT)).save(frame)
    assert image_check(frame, p=p, asset=asset).reason == "screenshot_dimensions_mismatch"
    Image.new("RGB", (WIDTH, HEIGHT)).save(frame)
    p, asset = bound_image(frame)
    assert image_check(frame, p=p, asset=asset).reason == "uniform_page_patch"


def test_full_frame_rgb_conversion_and_exact_digest(frame, tmp_path):
    with Image.open(frame) as image:
        expected = hashlib.sha256(image.convert("RGB").crop(PAGE_PATCHES[0]).tobytes()).hexdigest()
        rgba = tmp_path / "rgba.png"
        image.convert("RGBA").save(rgba)
    assert verification_patch_digest(frame, PAGE_PATCHES[0]) == expected
    assert verification_patch_digest(rgba, PAGE_PATCHES[0]) == expected
    p, asset = bound_image(frame)
    assert image_check(rgba, p=p, asset=asset).verification == "confirmed"
    with pytest.raises(ValueError):
        verification_patch_digest(frame, (-1, 0, 10, 10))


def test_image_opens_only_supplied_full_frame_once_and_has_no_hidden_collectors(frame, monkeypatch):
    p, asset = bound_image(frame)
    real_open = Image.open
    opened = []

    def counted(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    def forbidden(*args, **kwargs):
        raise AssertionError("image verification attempted external I/O")

    monkeypatch.setattr(Image, "open", counted)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name.startswith(("phone_agent.device", "phone_agent.knowledge", "phone_agent.perception.ocr")):
            raise AssertionError(f"hidden collector import: {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    assert image_check(frame, p=p, asset=asset).verification == "confirmed"
    assert opened == [str(frame)]


def test_any_of_image_references_share_one_frame_with_independent_bound_patches(frame):
    source = page(verification=spec("image", reference_ref="a"))
    dest = page("destination", verification=spec("image", reference_ref="b"))
    hashes = [verification_patch_digest(frame, box) for box in PAGE_PATCHES]
    expected = ExpectedChange(
        type="any_of",
        alternatives=[
            ExpectedChange(type="page_id", value="source"),
            ExpectedChange(type="page_id", value="destination"),
        ],
    )
    prepared = prepare(
        expected,
        config=ui(source, dest),
        override=AppOverride(
            verification_assets={
                "a": image_asset(source, hashes=["0" * 64] * 2),
                "b": image_asset(dest, hashes=hashes),
            }
        ),
    )
    assert prepared.method == "image"
    statuses = [
        evaluate_verification_image(
            binding.expected,
            observation(screenshot_ref=str(frame), page_id=None),
            binding.asset,
            app_id=APP,
            page={"source": source, "destination": dest}[binding.page_id],
            app_package=PACKAGE,
        ).verification
        for binding in prepared.bindings
    ]
    assert statuses == ["unverifiable", "confirmed"]


def test_models_refuse_duplicate_page_patches_and_missing_element_patch():
    asset = image_asset(page()).model_dump()
    asset["patches"][1]["bounds"] = asset["patches"][0]["bounds"]
    with pytest.raises(ValidationError):
        VerificationImageReference.model_validate(asset)
    asset = image_asset(page()).model_dump()
    asset["element_id"] = "count"
    with pytest.raises(ValidationError):
        VerificationImageReference.model_validate(asset)


def _runtime_for_fixed_verification(config):
    # Exercise the actual verification wiring without initializing storage,
    # drivers, session knowledge loading, or any device acquisition.
    from phone_agent.runtime.pipeline import Runtime

    runtime = object.__new__(Runtime)
    configs = config if isinstance(config, dict) else {config.app_id: config}
    runtime.session = SimpleNamespace(device_id="synthetic-device", generation=1, observations={})
    runtime._ui = lambda app_id, trial_id=None: configs[app_id]
    runtime._override = lambda *args: AppOverride()
    runtime.verification = runtime._create_verification_executor()
    return runtime


def _semantic_nodes(*, page_id="source", source="T1"):
    return [
        UiElement(
            text=f"{page_id}-{label}", source=source, bounds=Rect(left=1, top=top, right=20, bottom=top + 3)
        )
        for label, top in [("title", 1), ("anchor", 8)]
    ]


async def test_fixed_t1_observation_filters_native_only_postcondition_evidence(monkeypatch):
    config = ui(page(verification=spec("page_policy")))
    expected = ExpectedChange(type="text_present", value="native-only-success")
    before = observation(elements=_semantic_nodes())
    prepared = for_method(prepare(expected, config=config, before=before), "T1")
    runtime = _runtime_for_fixed_verification(config)
    native = UiElement(
        text="native-only-success", source="T0", bounds=Rect(left=1, top=20, right=20, bottom=23)
    )
    mixed_after = observation(elements=[native, *_semantic_nodes()])
    reads = []

    class SyntheticScene:
        def __init__(self, *args, **kwargs):
            pass

        async def ensure_ocr(self, tier, purpose, **kwargs):
            reads.append(tier)

        async def observation(self):
            return mixed_after

    monkeypatch.setattr("phone_agent.runtime.pipeline.Scene", SyntheticScene)
    after, result = await runtime.verification.observe(request(), before, config, APP, expected, prepared)
    assert result == "suspected_noop"
    assert {element.source for element in after.elements} == {"T1"}
    assert reads == ["T1"]


async def test_app_state_jump_keeps_source_ui_when_destination_profile_is_loaded():
    source = ui(page(verification=None))
    destination = source.model_copy(update={"app_id": "destination-app", "app_package": "test.destination"})
    before = observation()
    expected = ExpectedChange(type="app_package", value=destination.app_package)
    prepared = prepare(expected, config=source, before=before)
    runtime = _runtime_for_fixed_verification({APP: source, destination.app_id: destination})
    after = observation(app_package=destination.app_package, elements=[], page_id=None)
    calls = []

    async def read_fixed(plan, baseline, trial_id):
        calls.append((plan.method, plan.app_id))
        return after

    runtime.verification.fixed_observation = read_fixed
    result_after, result = await runtime.verification.observe(
        request(), before, destination, destination.app_id, expected, prepared
    )
    assert result == "confirmed"
    assert result_after.app_package == "test.destination"
    assert calls == [("state", APP)]


async def test_pipeline_image_any_of_captures_once_and_identifies_after_from_pixels(frame):
    source = page(verification=spec("image", reference_ref="source-image"))
    destination = page("destination", verification=spec("image", reference_ref="destination-image"))
    config = ui(source, destination)
    hashes = [verification_patch_digest(frame, box) for box in PAGE_PATCHES]
    override = AppOverride(
        verification_assets={
            "source-image": image_asset(source, hashes=["0" * 64] * 2),
            "destination-image": image_asset(destination, hashes=hashes),
        }
    )
    expected = ExpectedChange(
        type="any_of",
        alternatives=[
            ExpectedChange(type="page_id", value="source"),
            ExpectedChange(type="page_id", value="destination"),
        ],
    )
    before = observation()
    prepared = prepare(expected, config=config, override=override, before=before)
    runtime = _runtime_for_fixed_verification(config)
    after = observation(screenshot_ref=str(frame), page_id=None, elements=[])
    captures = []

    async def read_fixed(plan, baseline, trial_id):
        captures.append(plan.method)
        return after

    runtime.verification.fixed_observation = read_fixed
    result_after, result = await runtime.verification.observe(
        request(), before, config, APP, expected, prepared
    )
    assert result == "confirmed" and result_after.page_id == "destination"
    assert result_after.diagnostics["page_source"] == "verification_image"
    assert captures == ["image"]
