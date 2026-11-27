"""Pure plan projections and archived click review contracts; synthetic data only."""

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_m2c_verification import (
    APP,
    image_asset,
    observation,
    page,
    prepare,
    region,
    request,
    target,
    ui,
)

from phone_agent.common.errors import AgentError
from phone_agent.common.models import ActionRequest, AppOverride, Locator, Rect, UiElement
from phone_agent.runtime import verification_learning as learning
from phone_agent.runtime.verification import _hash, verification_plan_record


def projection_fixture(asset_kind):
    asset = {"none": lambda: None, "region": lambda: region(page()), "image": lambda: image_asset(page())}[
        asset_kind
    ]()
    prepared = prepare()
    binding = replace(
        prepared.bindings[0],
        asset=asset,
        asset_hash=_hash(asset.model_dump(mode="json")) if asset else None,
        configured_order=("T4", "T0", "T1"),
        execution_order=("T0", "T1"),
        skipped_layers=(("T4", "verification_not_supported"),),
    )
    leaf = replace(
        prepared,
        asset=asset,
        asset_hash=binding.asset_hash,
        bindings=(binding, replace(binding, asset=None, asset_hash=None, allowed_t0=False)),
        configured_order=binding.configured_order,
        execution_order=binding.execution_order,
        skipped_layers=binding.skipped_layers,
    )
    empty = replace(leaf, bindings=(), configured_order=(), execution_order=(), skipped_layers=())
    return replace(leaf, branches=(empty, replace(leaf, branches=(leaf,))))


@pytest.mark.parametrize("asset_kind", ["none", "region", "image"])
@pytest.mark.parametrize("witness", [False, True])
def test_plan_projection_preserves_recursive_shapes_assets_and_identity(monkeypatch, asset_kind, witness):
    prepared = projection_fixture(asset_kind)
    original = deepcopy(prepared)
    calls = []
    if prepared.asset is not None:
        asset_type = type(prepared.asset)
        dump = asset_type.model_dump

        def counted_dump(self, **kwargs):
            calls.append(self)
            return dump(self, **kwargs)

        monkeypatch.setattr(asset_type, "model_dump", counted_dump)
    result = verification_plan_record(prepared, witness=witness)
    assert len(calls) == (3 if witness and prepared.asset is not None else 0)
    vector = tuple if witness else list

    def check(plan, source):
        assert list(plan) == [
            "method",
            "config_hash",
            "asset_hash",
            "dump_mode",
            "configured_order",
            "execution_order",
            "skipped_layers",
            "bindings",
            *(["branches"] if source.branches else []),
        ]
        for value, expected in [(plan, source), *zip(plan["bindings"], source.bindings)]:
            for field in ("configured_order", "execution_order", "skipped_layers"):
                assert type(value[field]) is vector
                assert json.dumps(value[field]) == json.dumps(getattr(expected, field))
            assert all(type(pair) is vector for pair in value["skipped_layers"])
        for binding, expected in zip(plan["bindings"], source.bindings):
            assert list(binding) == [
                "expected",
                "target",
                "source",
                "spec",
                "config_hash",
                "asset_hash",
                *(["asset"] if witness else []),
                "allowed_t0",
                "dump_mode",
                "configured_order",
                "execution_order",
                "skipped_layers",
            ]
            if witness:
                assert binding["asset"] == (
                    expected.asset.model_dump(mode="json") if expected.asset else None
                )
        for branch, expected in zip(plan.get("branches", []), source.branches):
            check(branch, expected)

    check(result, prepared)
    assert prepared == original
    assert learning._policy_plan_matches(verification_plan_record(prepared), learning._plan(prepared))
    if witness:
        assert result == learning._plan(prepared)


def review_fixture(source="T1", offset=None):
    locator = Locator(strategy="ocr" if source == "T1" else "text", value="Count", relative_offset=offset)
    baseline = ui()
    baseline.pages[0].elements[0].locators[:] = [locator]
    candidate = baseline.model_copy(deep=True)
    candidate.pages[0].elements[0] = (
        candidate.pages[0].elements[0].model_copy(update={"description": "reviewed"})
    )
    item = {"target_type": "ui", "target_id": "ui", "payload": candidate.model_dump(mode="json")}
    req = request(trial_id="trial", step_id="step")
    plans = [
        {
            "kind": kind,
            "target_id": "ui",
            "step_id": "step",
            "app_id": APP,
            "page_id": "source",
            "element_id": "count",
        }
        for kind in ("page_update", "element_update")
    ]
    context = {"candidate": {"targets": [item], "action_plan": plans}, "uis": {APP: baseline}}
    runtime = learning.VerificationLearningMixin()
    runtime._verification_context = lambda trial_id: context
    runtime._override = lambda *args: AppOverride()
    node = UiElement(text="Count", bounds=Rect(left=5, top=20, right=15, bottom=30), source=source)
    obs = observation(
        elements=[
            UiElement(text="source-title", bounds=Rect(left=0, top=0, right=10, bottom=5), source=source),
            UiElement(text="source-anchor", bounds=Rect(left=20, top=0, right=30, bottom=5), source=source),
            node,
        ]
    )
    located = {"status": "located", "layer": source, "element": node, "coordinates": [10, 25]}
    if offset is not None:
        located.update(anchor_element=node, coordinates=[10 + offset[0] * 10, 25 + offset[1] * 10])
    return runtime, req, item, located, obs, locator


@pytest.mark.parametrize(
    "point,inside",
    [
        ((0, 0), True),
        ((39, 59), True),
        ((40, 25), False),
        ((10, 60), False),
        ((-1, 25), False),
        ((10, -1), False),
    ],
)
def test_element_review_keeps_half_open_screen_bounds_separate_from_metadata(point, inside):
    offset = ((point[0] - 10) / 10, (point[1] - 25) / 10)
    runtime, req, item, located, obs, _ = review_fixture(offset=offset)
    assert runtime._page_metadata_used(req, req.target, item, located, obs)
    assert runtime._element_update_used(req, req.target, item, located, obs) is inside


@pytest.mark.parametrize("source", ["T0", "T1"])
def test_review_stops_at_first_matching_locator_and_checks_allowed_before_coordinates(source):
    _, _, _, located, obs, first = review_fixture(source)
    second = first.model_copy(update={"text_match": "regex", "value": "^Count$"})
    malformed = first.model_copy(update={"text_match": "regex", "value": "["})
    node = located["element"]
    assert learning._review_located_node(node, target(), [first, malformed], located, obs) == (10, 25)
    # A later allowed match cannot credit a locator that was never selected.
    assert (
        learning._review_located_node(
            node, target(), [first, second], located, obs, allowed_locators=[second]
        )
        is None
    )
    located["coordinates"] = object()  # Reading this as a coordinate sequence would raise.
    assert (
        learning._review_located_node(node, target(), [first, malformed], located, obs, allowed_locators=[])
        is None
    )
    with pytest.raises(AgentError) as caught:
        learning._review_located_node(node, target(), [malformed, first], located, obs)
    assert caught.value.code == "E_INVALID_TARGET"


@pytest.mark.parametrize("mutation", ["missing_anchor", "coordinates", "foreign_node", "source"])
def test_both_callers_reject_unbound_click_evidence(mutation):
    runtime, req, item, located, obs, _ = review_fixture(offset=(1, 0))
    assert runtime._page_metadata_used(req, req.target, item, located, obs)
    assert runtime._element_update_used(req, req.target, item, located, obs)
    if mutation == "missing_anchor":
        located.pop("anchor_element")
    elif mutation == "coordinates":
        located["coordinates"] = [10, 25]
    elif mutation == "foreign_node":
        obs = obs.model_copy(update={"elements": obs.elements[:-1]})
    else:
        located["layer"] = "T0"
    assert not runtime._page_metadata_used(req, req.target, item, located, obs)
    assert not runtime._element_update_used(req, req.target, item, located, obs)


def test_text_only_metadata_review_accepts_no_locator_but_element_allowlist_requires_one():
    _, _, _, located, obs, _ = review_fixture("T0")
    text_target = target(element_id=None, text="Count")
    node = located["element"]
    assert learning._review_located_node(node, text_target, [], located, obs) == (10, 25)
    assert learning._review_located_node(node, text_target, [], located, obs, allowed_locators=[]) is None


def test_candidate_field_expansion_once_retains_removed_units(monkeypatch):
    baseline = ui(page(field_verification={"method": "page_policy"}), page("removed"))
    candidate = baseline.model_copy(deep=True)
    candidate.pages.pop()
    candidate.pages[0].elements.clear()
    item = {"target_type": "ui", "target_id": "ui", "payload": candidate.model_dump(mode="json")}
    context = {"uis": {APP: baseline}, "candidate": {"action_plan": []}}
    fields = Mock(wraps=learning._page_fields)
    monkeypatch.setattr(learning, "_page_fields", fields)
    runtime = learning.VerificationLearningMixin()
    assert runtime._verification_units(item, context, candidate=candidate) == {
        ("ui", APP, "source", "count"): None,
        ("ui", APP, "removed", None): None,
    }
    assert [call.args[0] for call in fields.call_args_list] == [baseline, candidate]
    fields.reset_mock()
    context["candidate"]["action_plan"] = [{"kind": "page_remove", "target_id": "ui", "page_id": "removed"}]
    assert runtime._verification_units(item, context, candidate=candidate) == {
        ("ui", APP, "source", "count"): None,
    }
    assert fields.call_count == 2


@pytest.mark.parametrize("policy", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_used_targets_serializes_request_once_and_preserves_empty_history(monkeypatch, policy, empty):
    runtime = learning.VerificationLearningMixin()
    prepared = prepare()
    if not policy:
        prepared = prepare(config=ui(page(verification={"method": "T0", "params": {}})), allow_legacy=True)
    req = request(trial_id="trial", step_id="step")
    plan = verification_plan_record(prepared)
    plan["actual_method"] = "T0"
    record = {
        "request": req.model_dump(mode="json"),
        "after": {"observation_id": "after"},
        "result": {"status": "success", "verification": "confirmed", "verification_plan": plan},
    }
    records = {"match": record, **{str(i): {**record, "request": {}} for i in range(5)}}
    runtime.session = SimpleNamespace(actions={} if empty else records)
    context = {"candidate": {"targets": [{"target_id": "ui"}]}}
    runtime._verification_context = lambda trial_id: context
    runtime._verification_successful_policy_plan = lambda record, plan, trial_id: plan
    runtime._verification_used_units = Mock(return_value={"unit"})
    dump = ActionRequest.model_dump
    calls = []

    def counted_dump(self, **kwargs):
        calls.append(self)
        return dump(self, **kwargs)

    monkeypatch.setattr(ActionRequest, "model_dump", counted_dump)
    assert runtime.verification_used_targets(req, prepared) == ([] if policy and empty else ["ui"])
    assert calls == ([] if empty else [req])
    if not (policy and empty):
        assert runtime._verification_used_units.call_args.kwargs["after"] == (
            None if empty else record["after"]
        )
