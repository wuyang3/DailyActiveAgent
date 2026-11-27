"""Compile page policy or an explicit state/image plan from session data.

Runtime owns acquisition, before evidence, waiting and verification execution.
Historical fixed specs remain readable for independent archived witnesses.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from typing import Literal

from phone_agent.common.errors import AgentError
from phone_agent.common.locator_merge import resolve_order, resolve_t0_dump_mode, t0_read_allowed
from phone_agent.common.models import (
    ActionRequest,
    AppOverride,
    ExpectedChange,
    Locator,
    Observation,
    Page,
    PagePolicyVerificationSpec,
    StateVerificationParams,
    StateVerificationSpec,
    T0VerificationSpec,
    T1VerificationSpec,
    Target,
    UIFile,
    VerificationAsset,
    VerificationSpec,
)
from phone_agent.perception.fingerprints import page_fingerprint

AllowedGate = bool | Mapping[tuple[str, str | None], bool]
_FIELD_TYPES = {
    "element_present",
    "element_absent",
    "element_focused",
    "element_state",
    "text_equals",
    "number_delta",
}
_SEMANTIC_TYPES = _FIELD_TYPES | {"page_id", "text_present", "changed"}


@dataclass(frozen=True)
class VerificationSource:
    scope: Literal["builtin", "page", "element", "observation"]
    app_id: str
    page_id: str | None
    element_id: str | None
    path: str


@dataclass(frozen=True)
class VerificationBinding:
    expected: ExpectedChange
    target: Target
    spec: VerificationSpec
    app_id: str
    page_id: str | None
    element_id: str | None
    asset: VerificationAsset | None
    dump_mode: Literal["normal", "compressed"] | None
    source: VerificationSource
    config_hash: str
    asset_hash: str | None
    requires_before: bool
    allowed_t0: bool
    configured_order: tuple[str, ...] = ()
    execution_order: tuple[str, ...] = ()
    skipped_layers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PreparedVerification:
    spec: VerificationSpec
    app_id: str
    page_id: str | None
    element_id: str | None
    asset: VerificationAsset | None
    dump_mode: Literal["normal", "compressed"] | None
    source: VerificationSource
    config_hash: str
    asset_hash: str | None
    requires_before: bool
    bindings: tuple[VerificationBinding, ...]
    device_id: str | None = None
    configured_order: tuple[str, ...] = ()
    execution_order: tuple[str, ...] = ()
    skipped_layers: tuple[tuple[str, str], ...] = ()
    branches: tuple[PreparedVerification, ...] = ()

    @property
    def method(self) -> str:
        return self.spec.method


def verification_plan_record(prepared: PreparedVerification, *, witness: bool = False) -> dict:
    """Project a plan for action archives or independent witnesses, without I/O.

    Archives use lists and omit assets. Witnesses retain tuples and full assets,
    including explicit None values, for frozen candidate comparisons.
    """
    vector = tuple if witness else list
    result = {
        "method": prepared.method,
        "config_hash": prepared.config_hash,
        "asset_hash": prepared.asset_hash,
        "dump_mode": prepared.dump_mode,
        "configured_order": vector(prepared.configured_order),
        "execution_order": vector(prepared.execution_order),
        "skipped_layers": vector(map(vector, prepared.skipped_layers)),
        "bindings": [
            {
                "expected": binding.expected.model_dump(mode="json"),
                "target": binding.target.model_dump(mode="json"),
                "source": asdict(binding.source),
                "spec": binding.spec.model_dump(mode="json"),
                "config_hash": binding.config_hash,
                "asset_hash": binding.asset_hash,
                **(
                    {"asset": binding.asset.model_dump(mode="json") if binding.asset is not None else None}
                    if witness
                    else {}
                ),
                "allowed_t0": binding.allowed_t0,
                "dump_mode": binding.dump_mode,
                "configured_order": vector(binding.configured_order),
                "execution_order": vector(binding.execution_order),
                "skipped_layers": vector(map(vector, binding.skipped_layers)),
            }
            for binding in prepared.bindings
        ],
    }
    if prepared.branches:
        result["branches"] = [
            verification_plan_record(branch, witness=witness) for branch in prepared.branches
        ]
    return result


def _hash(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(data.encode("utf-8")).hexdigest()


def _fail(reason: str, target: Target, method: str | None = None, **details):
    raise AgentError(
        "E_PRECONDITION",
        "The verification plan needs preparation",
        reason=reason,
        binding={"app_id": target.app_id, "page_id": target.page_id, "element_id": target.element_id},
        method=method,
        **details,
    )


def _leaves(expected: ExpectedChange):
    if expected.type == "any_of":
        for clause in expected.alternatives:
            yield from _leaves(clause)
    else:
        yield expected


def is_specific_postcondition(expected: ExpectedChange | Mapping | None) -> bool:
    """Generic changes nested in an OR cannot certify a business result."""
    if expected is None:
        return False
    data = expected.model_dump() if isinstance(expected, ExpectedChange) else expected
    if data.get("type") == "changed":
        return False
    return data.get("type") != "any_of" or all(
        is_specific_postcondition(clause) for clause in data.get("alternatives", [])
    )


def _result_target(
    request: ActionRequest, expected: ExpectedChange, actual: Target, before: Observation
) -> Target:
    if expected.type == "page_id":
        if not (expected.value or "").strip():
            _fail("missing_destination_page", expected.target or actual)
        return Target(app_id=(expected.target or actual).app_id, page_id=expected.value)
    if expected.target is not None:
        target = expected.target
    elif expected.type in _FIELD_TYPES or (expected.type == "changed" and request.action_type == "type_text"):
        target = actual
    else:
        target = Target(app_id=actual.app_id, page_id=actual.page_id or before.page_id)
    explicit_app_text = (
        expected.target is not None and expected.type == "text_present" and not expected.has_field_target
    )
    if target.page_id is None and target.app_id == actual.app_id and not explicit_app_text:
        target = target.model_copy(update={"page_id": actual.page_id or before.page_id})
    return target


def _t0_allowed(override: AppOverride | None, target: Target, gate: AllowedGate | None) -> bool:
    # Membership is a read permission boundary. Element policies and policy
    # ordering have no role in selecting or permitting a verification method.
    if not t0_read_allowed(override, target.page_id):
        return False
    if gate is None:
        return True
    if isinstance(gate, bool):
        return gate
    return gate.get((target.app_id, target.page_id), False) is True


def _supports(spec: VerificationSpec, expected: ExpectedChange, target: Target):
    method = spec.method
    if method == "agent_vision":
        _fail("method_not_implemented", target, method)
    if method == "image_change":
        if expected.type != "changed":
            _fail("unsupported_postcondition", target, method, expected_type=expected.type)
    elif method == "state":
        required = {"keyboard_state": "keyboard_open", "app_package": "app_package"}.get(expected.type)
        if required is None or required != spec.params.field:
            _fail("unsupported_postcondition", target, method, expected_type=expected.type)
    elif method in {"T0", "T1", "page_policy"}:
        if expected.type not in _SEMANTIC_TYPES or (
            method == "T1" and expected.type in {"element_focused", "element_state"}
        ):
            _fail("unsupported_postcondition", target, method, expected_type=expected.type)
    elif method == "image":
        if expected.type not in {"page_id", "element_present"}:
            _fail("unsupported_postcondition", target, method, expected_type=expected.type)
        if expected.type == "element_present" and target.element_id is None:
            _fail("image_requires_element_id", target, method)
        if expected.type == "element_present" and (
            target.text is not None
            or target.coordinates is not None
            or target.index is not None
            or target.relative_offset is not None
            or target.region is not None
        ):
            _fail("unsupported_image_target_constraint", target, method)
    else:
        _fail("method_not_implemented", target, method)
    if expected.type in {"text_present", "app_package"} and not (expected.value or "").strip():
        _fail("missing_expected_value", target, method)


def _usable(locator: Locator, method: str) -> bool:
    strategies = {"text", "resource_id", "content_desc"} if method == "T0" else {"text", "ocr"}
    return locator.strategy in strategies and locator.relative_offset is None


def _check_rules(
    page: Page | None, locators: list[Locator], target: Target, expected: ExpectedChange, method: str
):
    keys = (
        {key.model_dump_json() for key in page.detection.key_elements if _usable(key, method)}
        if page
        else set()
    )
    if page is not None and len(keys) < page.detection.minimum_anchors:
        _fail("detection_source_unavailable", target, method)
    if target.element_id is not None and not any(_usable(locator, method) for locator in locators):
        _fail("locator_source_unavailable", target, method)
    field_condition = (
        expected.type in _FIELD_TYPES
        or (expected.type == "text_present" and expected.has_field_target)
        or (expected.type == "changed" and (target.element_id or target.text))
    )
    if field_condition:
        if target.element_id is None and not (target.text or "").strip():
            _fail("missing_field_target", target, method)
        if target.coordinates is not None:
            _fail("semantic_field_required", target, method)


def _check_asset(
    asset: VerificationAsset,
    target: Target,
    page: Page,
    method: str,
    before: Observation,
    device_id: str | None,
):
    if asset.page_id != target.page_id or (
        asset.element_id is not None and asset.element_id != target.element_id
    ):
        _fail("asset_scope_mismatch", target, method)
    if method == "image" and asset.element_id != target.element_id:
        _fail("asset_scope_mismatch", target, method)
    wanted_kind = "ocr_region" if method == "T1" else "image_reference"
    if asset.kind != wanted_kind:
        _fail("asset_kind_mismatch", target, method)
    conditions = asset.conditions
    if conditions.page_fingerprint != page_fingerprint(page):
        _fail("asset_fingerprint_mismatch", target, method)
    if conditions.orientation != "portrait" or before.orientation != "portrait":
        _fail("asset_orientation_mismatch", target, method)
    if (conditions.screen_width, conditions.screen_height) != (before.screen_width, before.screen_height):
        _fail("asset_dimensions_mismatch", target, method)
    observed_device = before.diagnostics.get("device_id")
    if device_id is not None and observed_device is not None and device_id != observed_device:
        _fail("asset_device_mismatch", target, method)
    # The asset belongs to the after page. Keyboard/layout/scroll and the actual
    # page identity must be checked after collecting the fixed method, never here.
    if method == "T1" and asset.element_id is None and (target.element_id or target.text):
        region = target.region
        if region is None:
            _fail("region_target_coverage_unknown", target, method)
        width, height = conditions.screen_width, conditions.screen_height
        left, top, right, bottom = asset.bounds
        if not (
            left <= region.left * width < region.right * width <= right
            and top <= region.top * height < region.bottom * height <= bottom
        ):
            _fail("region_target_not_covered", target, method)


def _prepare_binding(
    request: ActionRequest,
    expected: ExpectedChange,
    actual: Target,
    uis: Mapping[str, UIFile],
    overrides: Mapping[str, AppOverride],
    before: Observation,
    gate: AllowedGate | None,
    device_id: str | None,
    allow_legacy: bool,
) -> VerificationBinding:
    target = _result_target(request, expected, actual, before)
    ui = uis.get(target.app_id)
    if ui is None or ui.app_id != target.app_id:
        _fail("app_not_loaded", target)
    override = overrides.get(target.app_id)
    builtin = expected.type in {"keyboard_state", "app_package"} and expected.target is None
    observation_bound = target.page_id is None and target.element_id is None
    page = None
    locators = []
    if builtin:
        field = "keyboard_open" if expected.type == "keyboard_state" else "app_package"
        target = Target(app_id=actual.app_id)
        spec = StateVerificationSpec(method="state", params=StateVerificationParams(field=field))
        source = VerificationSource("builtin", target.app_id, None, None, f"builtin/state/{field}")
    elif observation_bound:
        if target.app_id != actual.app_id or before.app_package != ui.app_package:
            _fail("observation_app_mismatch", target)
        if expected.type in _FIELD_TYPES | {"text_present", "changed"}:
            if expected.type in _FIELD_TYPES and not (target.text or "").strip():
                _fail("missing_field_target", target)
            if expected.type == "changed" and request.action_type == "type_text":
                _fail("missing_field_target", target)
            spec = PagePolicyVerificationSpec(method="page_policy")
        else:
            _fail("observation_postcondition_unsupported", target)
        source = VerificationSource("observation", ui.app_id, None, None, before.observation_id)
    else:
        pages = [page for page in ui.pages if page.page_id == target.page_id]
        if len(pages) != 1:
            _fail("page_binding_missing_or_ambiguous", target)
        page = pages[0]
        spec = page.verification
        source = VerificationSource("page", ui.app_id, page.page_id, None, f"apps/{ui.app_id}/ui.yaml")
        if target.element_id is not None:
            elements = [element for element in page.elements if element.element_id == target.element_id]
            if len(elements) != 1:
                _fail("element_binding_missing_or_ambiguous", target)
            element = elements[0]
            locators = list(element.locators)
            if override is not None:
                locators = [
                    *override.locator_overrides.get(page.page_id, {}).get(element.element_id, []),
                    *locators,
                ]
            if element.verification is not None:
                spec = element.verification
                source = VerificationSource(
                    "element", ui.app_id, page.page_id, element.element_id, f"apps/{ui.app_id}/ui.yaml"
                )
        if spec is None:
            spec = PagePolicyVerificationSpec(method="page_policy")
    if spec.method in {"T0", "T1"} and not allow_legacy:
        _fail("verification_legacy_method", target, spec.method)
    _supports(spec, expected, target)
    allowed = _t0_allowed(override, target, gate)
    configured_order, execution_order, skipped_layers = (), (), ()
    if spec.method == "page_policy":
        configured_order = tuple(resolve_order(override, target.page_id))
        usable, skipped = [], []
        for tier in configured_order:
            if tier not in {"T0", "T1"}:
                skipped.append((tier, "verification_not_supported"))
                continue
            if tier == "T0" and not allowed:
                skipped.append((tier, "t0_read_forbidden"))
                continue
            try:
                fixed = (
                    T0VerificationSpec(method="T0", params={})
                    if tier == "T0"
                    else T1VerificationSpec(method="T1", params=spec.params)
                )
                _supports(fixed, expected, target)
                _check_rules(page, locators, target, expected, tier)
            except AgentError as exc:
                skipped.append((tier, exc.details.get("reason", exc.code)))
            else:
                usable.append(tier)
        execution_order, skipped_layers = tuple(usable), tuple(skipped)
        if not execution_order:
            details = {"skipped_layers": skipped_layers}
            if any(
                reason in {"missing_field_target", "semantic_field_required"} for _, reason in skipped_layers
            ):
                details["hint"] = (
                    "Set expected_change.target to a unique field identified by element_id or text. "
                    "Keep action coordinates in target, not in expected_change.target."
                )
            _fail("verification_policy_empty", target, spec.method, **details)
    dump_mode = None
    if spec.method == "T0" or "T0" in execution_order:
        if not allowed:
            _fail("t0_read_forbidden", target, spec.method)
        dump_mode = resolve_t0_dump_mode(override, target.page_id)
    if spec.method in {"T0", "T1"}:
        _check_rules(page, locators, target, expected, spec.method)
    asset = None
    asset_ref = None
    if spec.method in {"T1", "page_policy"}:
        asset_ref = spec.params.region_ref
    elif spec.method == "image":
        asset_ref = spec.params.reference_ref
    if asset_ref is not None:
        asset = override.verification_assets.get(asset_ref) if override is not None else None
        if asset is None:
            _fail("asset_missing", target, spec.method, asset_ref=asset_ref)
        _check_asset(
            asset, target, page, "T1" if spec.method == "page_policy" else spec.method, before, device_id
        )
    requires_before = expected.type in {"number_delta", "changed", "keyboard_state"} or (
        source.scope == "observation" and expected.type == "element_absent"
    )
    if expected.type == "text_equals" and expected.value is None:
        if request.action_type != "type_text" or request.text is None:
            _fail("missing_expected_value", target, spec.method)
    config_hash = _hash(
        {
            "spec": spec.model_dump(mode="json"),
            "source": source.__dict__,
            "target": target.model_dump(mode="json"),
            "detection": page.detection.model_dump(mode="json") if page is not None else None,
            "locators": [locator.model_dump(mode="json") for locator in locators],
            "dump_mode": dump_mode,
            **(
                {
                    "dump_mode_source": (
                        "page" if override and target.page_id in override.page_t0_dump_mode else "app"
                    )
                }
                if dump_mode is not None
                else {}
            ),
            "configured_order": configured_order,
            "execution_order": execution_order,
            "allowed_t0": allowed,
        }
    )
    return VerificationBinding(
        expected=expected.model_copy(deep=True),
        target=target.model_copy(deep=True),
        spec=spec.model_copy(deep=True),
        app_id=target.app_id,
        page_id=target.page_id,
        element_id=target.element_id,
        asset=asset.model_copy(deep=True) if asset is not None else None,
        dump_mode=dump_mode,
        source=source,
        config_hash=config_hash,
        asset_hash=_hash(asset.model_dump(mode="json")) if asset is not None else None,
        requires_before=requires_before,
        allowed_t0=allowed,
        configured_order=configured_order,
        execution_order=execution_order,
        skipped_layers=skipped_layers,
    )


def _acquisition_key(binding: VerificationBinding) -> tuple:
    method = binding.spec.method
    if method == "page_policy":
        return (
            method,
            binding.execution_order,
            binding.dump_mode,
            binding.spec.params.region_ref,
            binding.asset_hash,
        )
    if method == "state":
        return (method, binding.spec.params.field)
    if method == "T0":
        return (method, binding.allowed_t0, binding.dump_mode)
    if method == "T1" and binding.asset is not None:
        conditions = binding.asset.conditions
        return (
            method,
            binding.asset.bounds,
            conditions.screen_width,
            conditions.screen_height,
            conditions.orientation,
            conditions.keyboard_open,
            conditions.layout_signature,
            conditions.scroll_position,
        )
    if method == "image":
        conditions = binding.asset.conditions
        # One complete screenshot can check several page references. Each
        # reference retains its own after-state checks and exact patch matches.
        return (method, conditions.screen_width, conditions.screen_height, conditions.orientation)
    return (method, None)


def prepare_verification(
    request: ActionRequest,
    expected: ExpectedChange,
    target: Target,
    ui: UIFile | Mapping[str, UIFile],
    override: AppOverride | Mapping[str, AppOverride] | None,
    before: Observation,
    *,
    allowed_gate: AllowedGate | None = None,
    device_id: str | None = None,
    allow_legacy: bool = False,
) -> PreparedVerification:
    """Resolve and validate a single method, using only caller-owned snapshots.

    ``target`` is the actual located action target. A mapping supplies explicitly
    preloaded cross-app knowledge; a single override belongs to the single UI.
    ``allowed_gate`` can further deny T0; it cannot lift an App/page read ban.
    ``requires_before`` requests a baseline collected by Runtime with this same
    method. No field matching or additional observation happens in this function.

    Compatible any_of leaves share a plan. Distinct page_policy destinations
    retain independent plans over Runtime's shared scene. Conflicting native
    dump modes and other heterogeneous predicates still fail before delivery.
    """
    uis = {ui.app_id: ui} if isinstance(ui, UIFile) else ui
    if isinstance(override, AppOverride):
        if len(uis) != 1:
            _fail("override_app_scope_ambiguous", target)
        overrides = {next(iter(uis)): override}
    else:
        overrides = override or {}
    bindings = tuple(
        _prepare_binding(request, leaf, target, uis, overrides, before, allowed_gate, device_id, allow_legacy)
        for leaf in _leaves(expected)
    )
    first = bindings[0]
    separate = any(_acquisition_key(binding) != _acquisition_key(first) for binding in bindings[1:])
    destinations = all(
        binding.spec.method == "page_policy" and binding.expected.type == "page_id" for binding in bindings
    )
    modes = {binding.dump_mode for binding in bindings if "T0" in binding.execution_order}
    if separate and (not destinations or len(modes) > 1):
        _fail(
            "incompatible_any_of",
            first.target,
            first.spec.method,
            methods=[binding.spec.method for binding in bindings],
        )
    # Distinct app identities cannot share a single phone acquisition.
    if any(binding.app_id != first.app_id for binding in bindings[1:]):
        _fail("incompatible_any_of_app", first.target, first.spec.method)
    prepared = PreparedVerification(
        spec=first.spec,
        app_id=first.app_id,
        page_id=first.page_id,
        element_id=first.element_id,
        asset=first.asset,
        dump_mode=first.dump_mode,
        source=first.source,
        config_hash=(first.config_hash if len(bindings) == 1 else _hash([b.config_hash for b in bindings])),
        asset_hash=(
            first.asset_hash
            if len(bindings) == 1
            else _hash([b.asset_hash for b in bindings])
            if any(b.asset_hash for b in bindings)
            else None
        ),
        requires_before=any(binding.requires_before for binding in bindings),
        bindings=bindings,
        device_id=device_id,
        configured_order=first.configured_order,
        execution_order=first.execution_order,
        skipped_layers=first.skipped_layers,
    )
    if separate:
        branches = tuple(
            replace(
                prepared,
                page_id=binding.page_id,
                element_id=binding.element_id,
                spec=binding.spec,
                asset=binding.asset,
                dump_mode=binding.dump_mode,
                source=binding.source,
                config_hash=binding.config_hash,
                asset_hash=binding.asset_hash,
                bindings=(binding,),
                requires_before=False,
                configured_order=binding.configured_order,
                execution_order=binding.execution_order,
                skipped_layers=binding.skipped_layers,
            )
            for binding in bindings
        )
        prepared = replace(
            prepared, branches=branches, configured_order=(), execution_order=(), skipped_layers=()
        )
    return prepared


def for_method(prepared: PreparedVerification, method: str) -> PreparedVerification:
    """Select an actual acquisition without changing the frozen policy identity."""
    if prepared.branches:
        _fail("verification_branch_required", prepared.bindings[0].target, method)
    if prepared.method != "page_policy":
        if method != prepared.method:
            _fail("verification_method_mismatch", prepared.bindings[0].target, method)
        return prepared
    if method not in prepared.execution_order:
        _fail("verification_method_unavailable", prepared.bindings[0].target, method)

    def concrete(binding):
        spec = (
            T0VerificationSpec(method="T0", params={})
            if method == "T0"
            else T1VerificationSpec(method="T1", params=binding.spec.params)
        )
        return replace(binding, spec=spec, asset=binding.asset if method == "T1" else None)

    bindings = tuple(concrete(binding) for binding in prepared.bindings)
    return replace(prepared, spec=bindings[0].spec, asset=bindings[0].asset, bindings=bindings)
