"""Prepare narrow, source-bound knowledge candidates without activating Memory.

The caller supplies file hashes, existing observations and explicit changes.
Runtime remains responsible for real action coverage, independent witnesses and
commit CAS. This module never acquires a device observation or dispatches actions.
"""

from __future__ import annotations

import io
import json
from copy import deepcopy
from pathlib import Path
from typing import Annotated, Literal

from PIL import Image
from pydantic import Field, TypeAdapter, ValidationError, model_validator

from phone_agent.common.errors import AgentError
from phone_agent.common.models import (
    DeviceFile,
    ElementSpec,
    ImageComparison,
    Locator,
    Model,
    Observation,
    Page,
    PageDetection,
    UIFile,
    VerificationImageReference,
    VerificationSpec,
)
from phone_agent.common.ui_tree import parse_hierarchy_with_package

from .files import digest, identifier, read_bytes, relative_parts, within, yaml_load
from .store import KnowledgeStore

_SHA256 = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]


class PageAddUpdate(Model):
    kind: Literal["page_add"]
    page: Page

    @model_validator(mode="after")
    def structure_only(self):
        if self.page.verification is not None or any(
            element.verification is not None for element in self.page.elements
        ):
            raise ValueError(
                "New pages and their elements require verification=None; prepare verification later"
            )
        return self


class ElementAddUpdate(Model):
    kind: Literal["element_add"]
    page_id: str
    element: ElementSpec

    @model_validator(mode="after")
    def structure_only(self):
        if self.element.verification is not None:
            raise ValueError("New elements require verification=None; prepare verification later")
        return self


class ElementPatch(Model):
    locators: list[Locator] | None = None
    description: str | None = None
    role: str | None = None
    coordinate_learning: Literal["off", "fixed", "repeat"] | None = None

    @model_validator(mode="after")
    def partial_fields(self):
        if not self.model_fields_set:
            raise ValueError("element_update requires a nonempty patch")
        for field in self.model_fields_set - {"role"}:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        if self.locators == []:
            raise ValueError("locators must be nonempty")
        return self


class ElementUpdate(Model):
    kind: Literal["element_update"]
    page_id: str
    element_id: str
    patch: ElementPatch


class PageDetectionUpdate(Model):
    kind: Literal["page_detection"]
    page_id: str
    detection: PageDetection


class PagePatch(Model):
    interruption: Literal["overlay", "verification"] | None = None

    @model_validator(mode="after")
    def nonempty(self):
        if not self.model_fields_set:
            raise ValueError("page_update requires a nonempty patch")
        return self


class PageUpdate(Model):
    kind: Literal["page_update"]
    page_id: str
    patch: PagePatch


class PageRemoveUpdate(Model):
    kind: Literal["page_remove"]
    page_id: str
    replacement_page_id: str


class VerificationSpecUpdate(Model):
    kind: Literal["verification_spec"]
    page_id: str
    element_id: str | None = None
    spec: VerificationSpec


class VerificationAssetUpdate(Model):
    kind: Literal["verification_asset"]
    asset_id: str
    comparison: ImageComparison


class DefaultT0DumpModeUpdate(Model):
    kind: Literal["default_t0_dump_mode"]
    mode: Literal["normal", "compressed"]


class PageT0DumpModeUpdate(Model):
    kind: Literal["page_t0_dump_mode"]
    page_id: str
    mode: Literal["normal", "compressed"]


KnowledgeUpdate = Annotated[
    PageAddUpdate
    | ElementAddUpdate
    | ElementUpdate
    | PageDetectionUpdate
    | PageUpdate
    | PageRemoveUpdate
    | VerificationSpecUpdate
    | VerificationAssetUpdate
    | DefaultT0DumpModeUpdate
    | PageT0DumpModeUpdate,
    Field(discriminator="kind"),
]


class _BaseHashes(Model):
    ui: _SHA256
    device: _SHA256 | None = None


class _SourceRef(Model):
    path: str
    sha256: _SHA256


def _invalid_source(reason: str, **details) -> AgentError:
    return AgentError(
        "E_EVIDENCE_BINDING",
        "Knowledge update source cannot be verified",
        reason=reason,
        **details,
    )


class _Evidence:
    """Read exact local Evidence bytes and retain hashes for a final recheck."""

    def __init__(self, root: Path):
        self.root = root
        self.hashes: dict[str, str] = {}

    def path(self, value: str) -> Path:
        if not isinstance(value, str) or not value:
            raise AgentError("E_INVALID_PATH", "Expected an Evidence path")
        path = Path(value)
        if path.is_absolute():
            try:
                value = str(path.relative_to(self.root))
            except ValueError as exc:
                raise AgentError("E_INVALID_PATH", "Source must be inside Evidence", path=value) from exc
        parts = relative_parts(value)
        if len(parts) < 2 or parts[0] != "Evidence":
            raise AgentError("E_INVALID_PATH", "Source must be inside Evidence", path=value)
        return within(self.root, *parts)

    def read(self, value: str, expected: str | None = None) -> tuple[Path, bytes]:
        path = self.path(value)
        try:
            content = read_bytes(self.root, path)
        except OSError as exc:
            raise _invalid_source("source_file_unreadable", path=str(path)) from exc
        if content is None:
            raise _invalid_source("source_file_missing", path=str(path))
        actual = digest(content)
        previous = self.hashes.get(str(path))
        if (expected is not None and actual != expected.lower()) or (
            previous is not None and actual != previous
        ):
            raise _invalid_source("source_file_changed", path=str(path), actual=actual)
        self.hashes[str(path)] = actual
        return path, content

    def recheck(self):
        for path, expected in list(self.hashes.items()):
            self.read(path, expected)

    def refs(self) -> list[dict]:
        return [{"path": path, "sha256": sha} for path, sha in sorted(self.hashes.items())]


def _image(content: bytes, size: tuple[int, int]) -> Image.Image:
    try:
        with Image.open(io.BytesIO(content)) as source:
            if source.format != "PNG":
                raise _invalid_source("screenshot_not_png")
            if source.size != size:
                raise _invalid_source("screenshot_dimensions_mismatch", expected_size=list(size))
            return source.convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise _invalid_source("screenshot_unreadable") from exc


def _check_t0_xml(evidence: _Evidence, observation: Observation) -> dict:
    """Bind all native nodes to the original XML using the shared pure parser."""
    if not observation.xml_ref:
        raise _invalid_source("xml_missing")
    diagnostics = observation.diagnostics
    error = diagnostics.get("T0")
    if (
        isinstance(error, str)
        and error in {"skipped_for_frame_probe", "skipped_by_policy"}
        and diagnostics.get("t0_attempted") is True
    ):
        error = None
    if error or diagnostics.get("T0_error") or diagnostics.get("tree_complete") is False:
        raise _invalid_source("tree_incomplete")
    expected = diagnostics.get("xml_sha256")
    if expected is not None:
        try:
            expected = TypeAdapter(_SHA256).validate_python(expected, strict=True)
        except ValidationError as exc:
            raise _invalid_source("xml_sha256_invalid") from exc
    path, content = evidence.read(observation.xml_ref, expected)
    try:
        xml = content.decode("utf-8")
        elements, package = parse_hierarchy_with_package(xml)
    except (UnicodeError, AgentError) as exc:
        raise _invalid_source("xml_invalid") from exc
    if package != observation.app_package:
        raise _invalid_source("xml_package_mismatch")
    archived = [node for node in observation.elements if node.source == "T0"]
    if not elements or not archived:
        raise _invalid_source("tree_incomplete")
    if elements != archived:
        raise _invalid_source("xml_nodes_mismatch")
    return {"path": str(path), "sha256": digest(content)}


def _requires_image(changes, ui: UIFile) -> bool:
    for change in changes:
        if isinstance(change, PageAddUpdate):
            locators = [
                *change.page.detection.key_elements,
                *[locator for element in change.page.elements for locator in element.locators],
            ]
        elif isinstance(change, ElementAddUpdate):
            locators = change.element.locators
        elif isinstance(change, ElementUpdate):
            owner = next(
                (
                    element
                    for page in ui.pages
                    if page.page_id == change.page_id
                    for element in page.elements
                    if element.element_id == change.element_id
                ),
                None,
            )
            locators = (
                change.patch.locators
                if change.patch.locators is not None
                else (owner.locators if owner else [])
            )
        elif isinstance(change, PageDetectionUpdate):
            locators = change.detection.key_elements
        elif isinstance(change, (PageUpdate, PageRemoveUpdate)):
            identities = {change.page_id}
            if isinstance(change, PageRemoveUpdate):
                identities.add(change.replacement_page_id)
            locators = [
                key for page in ui.pages if page.page_id in identities for key in page.detection.key_elements
            ]
        else:
            return True
        if any(locator.strategy == "ocr" or locator.relative_offset is not None for locator in locators):
            return True
    return False


def _check_observation(
    evidence: _Evidence,
    observation: Observation,
    *,
    app_package: str,
    device_id: str,
    current: bool = False,
    archive_device_id: str | None = None,
    require_image: bool = True,
    structure: bool = False,
) -> dict:
    if observation.app_package != app_package:
        raise _invalid_source("app_package_mismatch", observation_id=observation.observation_id)
    identities = [
        value for value in (archive_device_id, observation.diagnostics.get("device_id")) if value is not None
    ]
    if any(value != device_id for value in identities):
        raise _invalid_source("device_id_mismatch", observation_id=observation.observation_id)
    if not current and not identities:
        raise _invalid_source(
            "archived_device_id_missing",
            hint="Use source_observation_id from the current Observation in a new session.",
        )
    source = {
        "observation": observation.model_dump(mode="json"),
        "device_id": device_id,
        "device_binding": "session.observations" if current else "archive",
        "candidate_source_only": True,
    }
    if structure and any(node.source == "T0" for node in observation.elements):
        source["xml_ref"] = _check_t0_xml(evidence, observation)
    if not observation.screenshot_ref:
        if require_image or any(node.source != "T0" for node in observation.elements):
            raise _invalid_source("screenshot_missing")
        if "xml_ref" not in source:
            source["xml_ref"] = _check_t0_xml(evidence, observation)
        source["source_kind"] = "T0"
        return source
    recorded = observation.diagnostics.get("frame_sha256")
    try:
        recorded = TypeAdapter(_SHA256).validate_python(recorded, strict=True).lower()
    except ValidationError as exc:
        raise _invalid_source("frame_sha256_missing_or_invalid") from exc
    frame_path, content = evidence.read(observation.screenshot_ref)
    image = _image(content, (observation.screen_width, observation.screen_height))
    actual = digest(image.tobytes())
    if actual != recorded:
        raise _invalid_source("screenshot_changed", path=str(frame_path))
    return {
        **source,
        "frame_ref": {"path": str(frame_path), "sha256": digest(content)},
        "frame_sha256": actual,
    }


def _archived_observation(payload: dict, app_id: str) -> tuple[Observation, str | None]:
    if not isinstance(payload, dict):
        raise _invalid_source("expected_observation_or_action_after")
    if "observation_id" in payload:
        # A device_id envelope field is also accepted; Observation itself keeps
        # its existing schema and normally records identity in diagnostics.
        raw = {key: value for key, value in payload.items() if key != "device_id"}
    elif isinstance(payload.get("after"), dict):
        raw = payload["after"]
        request = payload.get("request", {})
        result = payload.get("result", {})
        if not isinstance(request, dict) or not isinstance(result, dict):
            raise _invalid_source("invalid_action_archive")
        target = request.get("target", {})
        observations = result.get("observations", {})
        if not isinstance(target, dict) or not isinstance(observations, dict):
            raise _invalid_source("invalid_action_archive")
        request_app = target.get("app_id")
        if request_app is not None and request_app != app_id:
            raise _invalid_source("action_app_id_mismatch")
        after_id = observations.get("after")
        if after_id is not None and after_id != raw.get("observation_id"):
            raise _invalid_source("action_after_binding_mismatch")
    else:
        raise _invalid_source("expected_observation_or_action_after")
    try:
        return Observation.model_validate(raw), payload.get("device_id")
    except ValidationError as exc:
        raise _invalid_source("invalid_archived_observation", validation=str(exc)) from exc


def _baseline(store: KnowledgeStore, kind: str, identity: str, expected: str | None) -> dict:
    return store.query_knowledge(kind, identity, expected_hash=expected)


def _check_asset_reference(evidence: _Evidence, asset: VerificationImageReference) -> None:
    """Check only the first explicit PNG, as selected by Runtime's cache.

    Case-insensitive suffix selection preserves evidence_refs order. Historical
    YAML/JSON audit refs remain untouched, and failure never selects a later PNG.
    Exact baseline crop hashes bind this PNG to the existing verified asset.
    """
    ref = next((ref for ref in asset.evidence_refs if Path(ref).suffix.lower() == ".png"), None)
    if ref is None:
        raise AgentError(
            "E_VERIFICATION_PREPARATION_REQUIRED",
            "Existing asset needs an accessible, hash-matching reference PNG",
            page_id=asset.page_id,
            element_id=asset.element_id,
        )
    _, content = evidence.read(ref)
    image = _image(content, (asset.conditions.screen_width, asset.conditions.screen_height))
    for patch in asset.patches:
        if digest(image.crop(patch.bounds).tobytes()) != patch.sha256.lower():
            raise _invalid_source("reference_patch_changed", reference=ref, bounds=list(patch.bounds))


def _share_image_steps(plans: list[dict], pages: dict, assets: dict, app_id: str, device_id: str):
    """Bind changed image specs and their changed, exactly scoped assets.

    A single Runtime action may use both targets. Its stable step binds the final
    spec and complete asset configuration; each unit keeps its own plan entry and
    target. Detection and unrelated references retain their independent steps.
    """
    asset_plans = {plan["asset_id"]: plan for plan in plans if plan["kind"] == "verification_asset"}
    for plan in plans:
        if plan["kind"] != "verification_spec":
            continue
        page = pages[plan["page_id"]]
        owner = page
        if plan["element_id"] is not None:
            owner = next(e for e in page["elements"] if e["element_id"] == plan["element_id"])
        spec = owner["verification"]
        if spec["method"] != "image":
            continue
        asset_id = spec["params"]["reference_ref"]
        asset = assets.get(asset_id)
        asset_plan = asset_plans.get(asset_id)
        if (
            asset is None
            or asset_plan is None
            or (asset["page_id"], asset["element_id"])
            != (
                plan["page_id"],
                plan["element_id"],
            )
        ):
            continue
        stable = json.dumps(
            [
                "image_verification",
                app_id,
                device_id,
                plan["page_id"],
                plan["element_id"],
                asset_id,
                spec,
                asset,
            ],
            sort_keys=True,
            separators=(",", ":"),
        )
        shared = "update_" + digest(stable.encode())[:24]
        plan["step_id"] = asset_plan["step_id"] = shared


def _share_page_steps(plans: list[dict], pages: dict, ui: UIFile, device_id: str):
    """One semantic handling action can prove every changed unit on a survivor.

    Bind the complete before/after templates and removal identities so changing
    any member changes the shared step. Other pages retain independent steps.
    """
    survivors = {
        plan.get("replacement_page_id", plan["page_id"])
        for plan in plans
        if plan["kind"] in {"page_update", "page_remove"}
    }
    for page_id in survivors:
        group = [
            plan
            for plan in plans
            if (plan["kind"] == "page_remove" and plan["replacement_page_id"] == page_id)
            or (plan["kind"] in {"page_update", "page_detection"} and plan["page_id"] == page_id)
        ]
        removed = sorted(plan["page_id"] for plan in group if plan["kind"] == "page_remove")
        stable = json.dumps(
            [
                "page_metadata",
                ui.app_id,
                device_id,
                page_id,
                removed,
                [page.model_dump(mode="json") for page in ui.pages if page.page_id in {page_id, *removed}],
                pages[page_id],
            ],
            sort_keys=True,
            separators=(",", ":"),
        )
        step_id = "update_" + digest(stable.encode())[:24]
        for plan in group:
            plan["step_id"] = step_id


def _removal_device_snapshots(session) -> dict[str, DeviceFile]:
    snapshots = {"session.device_config": session.device_config}
    for field in ("effective_adjustments", "verification_device_adjustments"):
        overrides = getattr(session, field, {})
        if overrides:
            snapshots["session." + field] = DeviceFile(device_id=session.device_id, overrides=overrides)
    return snapshots


def prepare_knowledge_update(
    store: KnowledgeStore,
    session,
    *,
    skill_id: str,
    app_id: str,
    base_hashes: dict,
    updates: list[KnowledgeUpdate],
    source_observation_id: str | None = None,
    source_refs: list[dict] | None = None,
) -> dict:
    """Create an Evidence pending candidate for an existing App's UI/verification.

    ``base_hashes`` is ``{"ui": <raw-file SHA256>, "device": <SHA256>}``;
    device is required for asset/dump-mode updates and otherwise optional. ``source_refs``
    contains only ``{path, sha256}`` mappings for raw Observation or action/after
    archives inside this store's Evidence directory. Current observations bind
    to their owning session; archives must carry an explicit verifiable device_id.

    All update variants forbid extra fields. Page/element additions reject existing
    IDs and require verification=None, including elements nested in a new page.
    Element updates require a target in the original UI baseline; additions in
    the same batch must supply their final definitions in element_add/page_add.
    Fixed verification changes use a separate candidate after the structural trial.
    Asset updates only replace comparison on existing image references. A changed
    image spec and its changed reference share a step binding both configurations.
    Stable required_steps and action_plan supply no confirmation or Runtime coverage facts.
    """
    identifier(skill_id)
    identifier(app_id)
    device_id = identifier(session.device_id)
    session_id = identifier(session.session_id)
    if session.device_config.device_id != device_id:
        raise _invalid_source("session_device_id_mismatch")
    if any(store._coordinate_keys(updates)):
        raise AgentError("E_COORDINATE_WRITE_FORBIDDEN", "Update tools cannot change coordinates or guards")
    try:
        hashes = _BaseHashes.model_validate(base_hashes, strict=True)
        changes = TypeAdapter(list[KnowledgeUpdate]).validate_python(updates, strict=True)
        refs = TypeAdapter(list[_SourceRef]).validate_python(
            [] if source_refs is None else source_refs, strict=True
        )
    except ValidationError as exc:
        raise AgentError("E_SCHEMA_MISMATCH", "Invalid knowledge update request", reason=str(exc)) from exc
    if not changes:
        raise AgentError("E_SCHEMA_MISMATCH", "updates must be a nonempty typed list")
    if any(
        isinstance(change, (PageAddUpdate, ElementAddUpdate, ElementUpdate, PageUpdate, PageRemoveUpdate))
        for change in changes
    ) and any(
        isinstance(
            change,
            (VerificationSpecUpdate, VerificationAssetUpdate, DefaultT0DumpModeUpdate, PageT0DumpModeUpdate),
        )
        for change in changes
    ):
        raise AgentError(
            "E_SCHEMA_MISMATCH",
            "Structure changes and fixed verification changes require separate candidates",
        )
    device_requested = any(
        isinstance(change, (VerificationAssetUpdate, DefaultT0DumpModeUpdate, PageT0DumpModeUpdate))
        for change in changes
    )
    if device_requested and hashes.device is None:
        raise AgentError("E_SCHEMA_MISMATCH", "Asset/dump-mode changes require base_hashes.device")
    ui_base = _baseline(store, "ui", app_id, hashes.ui)
    device_base = _baseline(store, "device", device_id, hashes.device)
    ui = UIFile.model_validate(ui_base["payload"])
    device = DeviceFile.model_validate(device_base["payload"])
    if not ui.app_package:
        raise _invalid_source("ui_app_package_missing")
    require_image = _requires_image(changes, ui)
    structure = any(
        isinstance(
            change,
            (
                PageAddUpdate,
                ElementAddUpdate,
                ElementUpdate,
                PageDetectionUpdate,
                PageUpdate,
                PageRemoveUpdate,
            ),
        )
        for change in changes
    )
    evidence = _Evidence(store.root)
    sources = []
    if source_observation_id is not None:
        identifier(source_observation_id)
        observation = session.observations.get(source_observation_id)
        if not isinstance(observation, Observation) or observation.observation_id != source_observation_id:
            raise _invalid_source("observation_not_in_session", observation_id=source_observation_id)
        sources.append(
            _check_observation(
                evidence,
                observation,
                app_package=ui.app_package,
                device_id=device_id,
                current=True,
                require_image=require_image,
                structure=structure,
            )
        )
    for ref in refs:
        path, content = evidence.read(ref.path, ref.sha256)
        observation, archived_device = _archived_observation(yaml_load(content), app_id)
        source = _check_observation(
            evidence,
            observation,
            app_package=ui.app_package,
            device_id=device_id,
            archive_device_id=archived_device,
            require_image=require_image,
            structure=structure,
        )
        sources.append({**source, "archive_ref": {"path": str(path), "sha256": digest(content)}})
    if not sources:
        raise _invalid_source("source_required")

    payload = ui.model_dump(mode="json")
    pages = {page["page_id"]: page for page in payload["pages"]}
    override = device.overrides.get(app_id)
    known_assets = override.verification_assets if override is not None else {}
    asset_patch = {}
    mode_patch = {}
    plans = []
    seen = set()
    target_ids = {"ui": f"ui_{app_id}", "device": f"device_{device_id}"}
    baseline_pages = {page.page_id: page for page in ui.pages}
    removals = {
        change.page_id: change.replacement_page_id
        for change in changes
        if isinstance(change, PageRemoveUpdate)
    }
    for removed, replacement in removals.items():
        identifier(removed)
        identifier(replacement)
        if removed not in baseline_pages or replacement not in baseline_pages:
            raise AgentError(
                "E_UNKNOWN_PAGE",
                "page_remove requires two existing pages",
                page_id=removed,
                replacement_page_id=replacement,
            )
        if removed == replacement or replacement in removals:
            raise AgentError(
                "E_SEMANTIC_VIOLATION",
                "page_remove cannot form a replacement chain or cycle",
                page_id=removed,
                replacement_page_id=replacement,
            )
        if any(
            getattr(change, "page_id", None) == removed and not isinstance(change, PageRemoveUpdate)
            for change in changes
        ):
            raise AgentError("E_SEMANTIC_VIOLATION", "Removed pages cannot also be modified", page_id=removed)
        if any(
            (
                getattr(change, "page_id", None) == replacement
                and not isinstance(change, (PageUpdate, PageDetectionUpdate))
            )
            or (isinstance(change, PageAddUpdate) and change.page.page_id == replacement)
            for change in changes
        ):
            raise AgentError(
                "E_SEMANTIC_VIOLATION",
                "Merge survivors preserve their elements and verification rules",
                page_id=replacement,
            )
    store.check_page_removal_references(
        app_id, set(removals), device_snapshots=_removal_device_snapshots(session)
    )
    # A batch may add a page and then its elements in either request order.
    for change in sorted(changes, key=lambda change: not isinstance(change, PageAddUpdate)):
        page_id = (
            change.page.page_id if isinstance(change, PageAddUpdate) else getattr(change, "page_id", None)
        )
        element_id = (
            change.element.element_id
            if isinstance(change, ElementAddUpdate)
            else getattr(change, "element_id", None)
        )
        asset_id = getattr(change, "asset_id", None)
        for identity in (page_id, element_id, asset_id):
            if identity is not None:
                identifier(identity)
        unit = (change.kind, page_id, element_id, asset_id)
        if unit in seen:
            raise AgentError("E_SCHEMA_MISMATCH", "Duplicate update unit", unit=list(unit))
        seen.add(unit)
        kind = (
            "device"
            if isinstance(change, (VerificationAssetUpdate, DefaultT0DumpModeUpdate, PageT0DumpModeUpdate))
            else "ui"
        )
        if isinstance(change, PageAddUpdate):
            if page_id in pages:
                raise AgentError(
                    "E_SEMANTIC_VIOLATION", "page_add cannot replace an existing page", page_id=page_id
                )
            value = change.page.model_dump(mode="json")
            pages[page_id] = value
            payload["pages"].append(value)
        elif isinstance(change, ElementAddUpdate):
            page = pages.get(page_id)
            if page is None:
                raise AgentError("E_UNKNOWN_PAGE", "Unknown page for element_add", page_id=page_id)
            if any(element["element_id"] == element_id for element in page["elements"]):
                raise AgentError(
                    "E_SEMANTIC_VIOLATION",
                    "element_add cannot replace an existing element",
                    page_id=page_id,
                    element_id=element_id,
                )
            value = change.element.model_dump(mode="json")
            page["elements"].append(value)
        elif isinstance(change, PageRemoveUpdate):
            value = {"replacement_page_id": change.replacement_page_id}
            payload["pages"].remove(pages.pop(page_id))
        elif isinstance(change, PageUpdate):
            if page_id not in baseline_pages:
                raise AgentError("E_UNKNOWN_PAGE", "page_update requires an existing page", page_id=page_id)
            value = change.patch.model_dump(mode="json", exclude_unset=True)
            if all(pages[page_id].get(key) == val for key, val in value.items()):
                continue
            pages[page_id].update(value)
        elif isinstance(change, (DefaultT0DumpModeUpdate, PageT0DumpModeUpdate)):
            value = change.mode
            if isinstance(change, DefaultT0DumpModeUpdate):
                if value == (override.default_t0_dump_mode if override is not None else "normal"):
                    continue
                mode_patch["default_t0_dump_mode"] = value
            else:
                if page_id not in pages:
                    raise AgentError("E_UNKNOWN_PAGE", "Unknown page for dump mode", page_id=page_id)
                if override is not None and override.page_t0_dump_mode.get(page_id) == value:
                    continue
                mode_patch.setdefault("page_t0_dump_mode", {})[page_id] = value
        elif kind == "ui":
            if isinstance(change, ElementUpdate):
                baseline_page = next((page for page in ui.pages if page.page_id == page_id), None)
                if baseline_page is None or not any(
                    element.element_id == element_id for element in baseline_page.elements
                ):
                    raise AgentError(
                        "E_UNKNOWN_PAGE" if baseline_page is None else "E_UNKNOWN_ELEMENT",
                        "element_update requires an element in the original UI baseline; "
                        "provide final definitions in element_add/page_add",
                        reason="element_update_target_not_in_baseline",
                        page_id=page_id,
                        element_id=element_id,
                    )
            page = pages.get(page_id)
            if page is None:
                raise AgentError("E_UNKNOWN_PAGE", "Unknown existing page", page_id=page_id)
            owner = page
            if element_id is not None:
                owner = next((e for e in page["elements"] if e["element_id"] == element_id), None)
                if owner is None:
                    raise AgentError(
                        "E_UNKNOWN_ELEMENT",
                        "Unknown existing element",
                        page_id=page_id,
                        element_id=element_id,
                    )
            if isinstance(change, ElementUpdate):
                patch = change.patch.model_dump(mode="json", exclude_unset=True)
                try:
                    value = ElementSpec.model_validate({**owner, **patch}).model_dump(mode="json")
                except ValidationError as exc:
                    raise AgentError("E_SCHEMA_MISMATCH", "Invalid element patch", reason=str(exc)) from exc
                if value == owner:
                    continue
                owner.update(value)
            else:
                field = "detection" if isinstance(change, PageDetectionUpdate) else "verification"
                value = getattr(change, "detection" if field == "detection" else "spec").model_dump(
                    mode="json"
                )
                if owner.get(field) == value:
                    continue
                owner[field] = value
        else:
            asset = known_assets.get(asset_id)
            if not isinstance(asset, VerificationImageReference):
                raise AgentError("E_UNKNOWN_ASSET", "Expected an existing image reference", asset_id=asset_id)
            page_id, element_id = asset.page_id, asset.element_id
            page = pages.get(page_id)
            if page is None or (
                element_id is not None and element_id not in {e["element_id"] for e in page["elements"]}
            ):
                raise AgentError(
                    "E_UNKNOWN_ASSET", "Asset binds an unknown page or element", asset_id=asset_id
                )
            value = change.comparison.model_dump(mode="json")
            if asset.comparison.model_dump(mode="json") == value:
                continue
            updated = {**asset.model_dump(mode="json"), "comparison": value}
            try:
                validated = VerificationImageReference.model_validate(updated)
            except ValidationError as exc:
                raise AgentError("E_SCHEMA_MISMATCH", "Invalid asset comparison", reason=str(exc)) from exc
            _check_asset_reference(evidence, validated)
            asset_patch[asset_id] = validated.model_dump(mode="json")
        stable = json.dumps([app_id, device_id, unit, value], sort_keys=True, separators=(",", ":"))
        step_id = "update_" + digest(stable.encode())[:24]
        if isinstance(change, (PageUpdate, PageRemoveUpdate)):
            hint = (
                "Explicitly target the surviving candidate page with a semantic handling action and a "
                "concrete postcondition. Runtime must recognize the changed template; merges require both "
                "original templates to match the same source and action baseline. Background refusals "
                "cannot cover this step."
            )
        elif isinstance(change, (PageAddUpdate, PageDetectionUpdate)):
            hint = (
                "Execute a semantic action using this candidate page detection and a concrete postcondition."
            )
        elif isinstance(change, (ElementAddUpdate, ElementUpdate)):
            hint = (
                "Execute a semantic action targeting this candidate element with a concrete postcondition; "
                "Runtime checks target coverage and actual use of changed locators."
            )
        else:
            hint = "Execute an action using this verification unit, then record an independent witness."
        if isinstance(change, (DefaultT0DumpModeUpdate, PageT0DumpModeUpdate)):
            hint = (
                "Execute an action whose result verification actually uses this T0 dump mode, "
                "then record an independent witness. App defaults require a page without an explicit mode."
            )
        plans.append(
            {
                "step_id": step_id,
                "target_id": target_ids[kind],
                "kind": change.kind,
                "app_id": app_id,
                "page_id": page_id,
                "element_id": element_id,
                "asset_id": asset_id,
                "hint": hint,
            }
        )
        if isinstance(change, PageUpdate):
            plans[-1]["patch"] = value
        elif isinstance(change, PageRemoveUpdate):
            plans[-1]["replacement_page_id"] = change.replacement_page_id
        if isinstance(change, (PageUpdate, PageRemoveUpdate)):

            def template_hash(identity):
                content = json.dumps(
                    baseline_pages[identity].model_dump(mode="json"),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                return "sha256:" + digest(content.encode())

            plans[-1]["baseline_page_hash"] = template_hash(page_id)
            if isinstance(change, PageRemoveUpdate):
                plans[-1]["replacement_page_hash"] = template_hash(change.replacement_page_id)
        if isinstance(change, VerificationSpecUpdate) and change.spec.method == "page_policy":
            plan = plans[-1]
            plan["hint"] = (
                "Execute an action with a concrete postcondition using the effective destination page "
                "policy; record the actual T0/T1 layer and an independent witness."
            )
            ref = change.spec.params.region_ref
            plan["preparation_needs"] = (
                [{"reason": "asset_missing", "asset_ref": ref, "page_id": page_id, "element_id": element_id}]
                if ref is not None and ref not in known_assets
                else []
            )
    if not plans:
        raise AgentError("E_NO_KNOWLEDGE_CHANGES", "All requested units already match their baseline")
    _share_image_steps(plans, pages, asset_patch, app_id, device_id)
    _share_page_steps(plans, pages, ui, device_id)
    plans.sort(
        key=lambda plan: (
            plan["step_id"],
            plan["kind"],
            plan["page_id"] or "",
            plan["element_id"] or "",
            plan["asset_id"] or "",
        )
    )
    targets = []
    if asset_patch or mode_patch:
        targets.append(
            {
                "target_id": target_ids["device"],
                "target_type": "device",
                "identifier": device_id,
                "expected_hash": hashes.device.lower(),
                "payload": {
                    "schema_version": device.schema_version,
                    "device_id": device_id,
                    "overrides": {
                        app_id: {"verification_assets": asset_patch, "page_t0_dump_mode": {}, **mode_patch}
                    },
                },
                "dependencies": [],
            }
        )
    if any(plan["target_id"] == target_ids["ui"] for plan in plans):
        references = {
            spec["params"].get("reference_ref", spec["params"].get("region_ref"))
            for page in payload["pages"]
            for spec in [page.get("verification"), *(e.get("verification") for e in page["elements"])]
            if spec is not None
        }
        targets.append(
            {
                "target_id": target_ids["ui"],
                "target_type": "ui",
                "identifier": app_id,
                "expected_hash": hashes.ui.lower(),
                "payload": payload,
                "dependencies": (
                    [target_ids["device"]] if references.intersection(asset_patch) or mode_patch else []
                ),
            }
        )
    for target in targets:
        steps = list(
            dict.fromkeys(plan["step_id"] for plan in plans if plan["target_id"] == target["target_id"])
        )
        target["verification_requirements"] = {"required_steps": steps, "final_step_id": steps[-1]}

    def recheck():
        _baseline(store, "ui", app_id, hashes.ui)
        if hashes.device is not None:
            _baseline(store, "device", device_id, hashes.device)
        evidence.recheck()
        store.check_page_removal_references(
            app_id, set(removals), device_snapshots=_removal_device_snapshots(session)
        )

    recheck()
    pending = store.create_pending(
        {
            "skill_id": skill_id,
            "app_id": app_id,
            "device_id": device_id,
            "source_session_id": session_id,
            "base_hashes": hashes.model_dump(mode="json", exclude_none=True),
            "source_observation_id": source_observation_id,
            "sources": sources,
            "source_refs": evidence.refs(),
            "required_steps": list(dict.fromkeys(plan["step_id"] for plan in plans)),
            "action_plan": plans,
            "targets": targets,
        }
    )
    try:
        # Store.create_pending binds expected_hash but does not perform prepare
        # CAS. Recheck the read set across its locked creation; commit CAS stays
        # authoritative. Withdraw only our own still-unchanged rejected candidate.
        recheck()
    except AgentError:
        path = evidence.path(pending["path"])
        content = read_bytes(store.root, path)
        if content is not None and digest(content) == pending["content_hash"]:
            path.unlink()
        raise
    return {
        "status": "prepared",
        "pending_id": pending["pending_id"],
        "pending_hash": pending["content_hash"],
        "candidate_hash": pending["content_hash"],
        "targets": deepcopy(pending["targets"]),
        "required_steps": pending["required_steps"],
        "dependencies": {target["target_id"]: target["dependencies"] for target in pending["targets"]},
        "action_plan": pending["action_plan"],
        "candidate_ref": {"path": pending["path"], "sha256": pending["content_hash"]},
    }
