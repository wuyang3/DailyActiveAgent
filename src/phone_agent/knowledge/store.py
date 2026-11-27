"""Synchronous YAML store. Runtime owns verification and session overlays.

``write_learning`` and ``commit_pending_target`` are internal Runtime APIs. The
store validates structure, target scope, paths and CAS; it cannot infer whether
an action or a pending trial has been verified. Do not expose them as MCP tools.

Memory write results include memory_written, audit_status and audit_path. Audit
failure preserves the successful Memory result and adds audit_error. Rejected or
failed writes keep their original exception type; audit metadata and before/after
hashes are attached as attributes, and also in AgentError.details.
"""

from __future__ import annotations

import copy
import fcntl
import math
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from phone_agent.common.errors import AgentError
from phone_agent.common.locator_merge import resolve_order
from phone_agent.common.models import (
    AppOverride,
    DesktopEntry,
    DeviceFile,
    ImageVerificationSpec,
    LearningUpdate,
    PagePolicyVerificationSpec,
    T1VerificationSpec,
    UIFile,
    VerificationImageReference,
    VerificationRegion,
)

from .audit import WriteAudit, error_summary
from .evidence import atomic_write_evidence, evidence_lock, evidence_yaml_bytes, read_tool_result
from .files import atomic_write, digest, identifier, read_bytes, within, yaml_bytes, yaml_load
from .markdown import validate_markdown


def _verification_references(ui: UIFile):
    """Yield portable asset references in page/element declaration order."""
    for page in ui.pages:
        for element_id, spec in [
            (None, page.verification),
            *((element.element_id, element.verification) for element in page.elements),
        ]:
            if isinstance(spec, ImageVerificationSpec):
                yield spec.params.reference_ref, VerificationImageReference, page.page_id, element_id
            elif (
                isinstance(spec, (T1VerificationSpec, PagePolicyVerificationSpec))
                and spec.params.region_ref is not None
            ):
                yield spec.params.region_ref, VerificationRegion, page.page_id, element_id


class KnowledgeStore:
    def __init__(self, root: Path):
        self.root = Path(root).expanduser().resolve()

    def _path(self, target_type: str, target_id: str) -> Path:
        routes = {
            "ui": ("Memory", "apps", target_id, "ui.yaml"),
            "device": ("Memory", "devices", f"{target_id}.yaml"),
            "skill": ("Memory", "skills", target_id, "SKILL.md"),
            "knowledge": ("Memory", "apps", target_id, "knowledge.md"),
        }
        if target_type not in routes:
            raise AgentError(
                "E_UNKNOWN_TARGET_TYPE", "Unknown knowledge target type", target_type=target_type
            )
        identifier(target_id)
        return within(self.root, *routes[target_type])

    @contextmanager
    def _locked(self):
        """Serialize read/check/replace across threads and store processes."""
        self.root.mkdir(parents=True, exist_ok=True)
        lock_path = within(self.root, ".knowledge.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    def _cas(content: bytes | None, expected_hash: str | None, *, required: bool = False):
        actual = digest(content) if content is not None else None
        if (required or expected_hash is not None) and actual != expected_hash:
            raise AgentError("E_CONFLICT", "Knowledge content changed", expected=expected_hash, actual=actual)

    @staticmethod
    def _raw(payload: Any) -> Any:
        return payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload

    @staticmethod
    def _coordinate_keys(payload: Any, trail: tuple = (), seen: set | None = None):
        """Find Runtime-owned coordinates/guards, including hidden metadata."""
        if seen is None:
            seen = set()
        if not isinstance(payload, (dict, list, tuple)):
            return
        if id(payload) in seen:
            raise AgentError("E_SCHEMA_MISMATCH", "Recursive configuration is forbidden")
        seen.add(id(payload))
        if isinstance(payload, dict):
            identifier_map = (
                trail == ("overrides",)
                or (
                    len(trail) in {3, 4}
                    and trail[0] == "overrides"
                    and trail[2] in {"locator_policy", "locator_overrides", "coordinate_overrides"}
                )
                or (
                    len(trail) == 3
                    and trail[0] == "overrides"
                    and trail[2] in {"page_locator_policy", "page_t0_dump_mode", "verification_assets"}
                )
            )
            for key, value in payload.items():
                if key == "coordinate_overrides" or (
                    not identifier_map and key in {"guard", "signature_source", "image_guards"}
                ):
                    yield trail + (key,)
                yield from KnowledgeStore._coordinate_keys(value, trail + (key,), seen)
        else:
            for index, value in enumerate(payload):
                yield from KnowledgeStore._coordinate_keys(value, trail + (index,), seen)
        seen.remove(id(payload))

    @staticmethod
    def _policy(order: Any):
        if (
            not isinstance(order, list)
            or not order
            or any(tier not in ("T0", "T1", "T4") for tier in order)
            or len(set(order)) != len(order)
        ):
            raise AgentError("E_INVALID_POLICY", "Policy requires a nonempty unique list of T0, T1, T4")

    def _validate_ui(self, data: UIFile):
        identifier(data.app_id)
        pages = set()
        for page in data.pages:
            identifier(page.page_id)
            if page.page_id in pages:
                raise AgentError("E_SEMANTIC_VIOLATION", "Duplicate page_id", page_id=page.page_id)
            pages.add(page.page_id)
            elements = set()
            for element in page.elements:
                identifier(element.element_id)
                if element.element_id in elements:
                    raise AgentError(
                        "E_SEMANTIC_VIOLATION", "Duplicate element_id", element_id=element.element_id
                    )
                elements.add(element.element_id)
        # A portable reference still has a single page/kind/element scope,
        # even before a particular device's assets have been loaded.
        references = {}
        for ref, asset_type, page_id, element_id in _verification_references(data):
            previous = references.get(ref)
            if previous is not None and (
                previous[:2] != (page_id, asset_type)
                or (asset_type is VerificationImageReference and previous[2] != element_id)
            ):
                raise AgentError("E_SEMANTIC_VIOLATION", "Verification reference has conflicting bindings")
            references[ref] = (page_id, asset_type, element_id)

    @staticmethod
    def _validate_asset_bindings(ui: UIFile, override: AppOverride, *, strict_assets: bool = False):
        pages = {page.page_id: page for page in ui.pages}
        for asset_id, asset in override.verification_assets.items():
            page = pages.get(asset.page_id)
            if strict_assets and (
                page is None
                or (
                    asset.element_id is not None
                    and asset.element_id not in {element.element_id for element in page.elements}
                )
            ):
                raise AgentError(
                    "E_SEMANTIC_VIOLATION",
                    "Verification asset has an unknown page or element",
                    asset_id=asset_id,
                )
        for ref, asset_type, page_id, element_id in _verification_references(ui):
            asset = override.verification_assets.get(ref)
            # UI is portable. Missing device assets are preparation needs
            # for Runtime; existing assets must never bind another target.
            if asset is None:
                continue
            if (
                not isinstance(asset, asset_type)
                or asset.page_id != page_id
                or (asset.element_id is not None and asset.element_id != element_id)
                or (asset_type is VerificationImageReference and asset.element_id != element_id)
            ):
                raise AgentError(
                    "E_SEMANTIC_VIOLATION",
                    "Verification reference belongs to a different target or kind",
                    reference=ref,
                )

    def check_page_removal_references(
        self, app_id: str, page_ids: set[str], *, device_snapshots: dict[str, DeviceFile] | None = None
    ) -> None:
        """Reject known structural references without migrating device knowledge.

        Inspect every real device file, including devices outside this session.
        Callers replacing UI invoke this under the store lock again at commit,
        so new devices/references appearing after preparation cannot slip in.
        """
        if not page_ids:
            return
        identifier(app_id)
        references = []

        def pointer(path, parts):
            escaped = [str(part).replace("~", "~0").replace("/", "~1") for part in parts]
            label = str(path.relative_to(self.root)) if isinstance(path, Path) else path
            references.append(label + "#/" + "/".join(escaped))

        def navigation(path, value, parts):
            if isinstance(value, dict):
                if (
                    value.get("app_id") == app_id
                    and isinstance(value.get("page_id"), str)
                    and value["page_id"] in page_ids
                ):
                    pointer(path, (*parts, "page_id"))
                if value.get("launcher_app_id") == app_id:
                    for field in ("launcher_page_id", "folder_page_id"):
                        if isinstance(value.get(field), str) and value[field] in page_ids:
                            pointer(path, (*parts, field))
                for key, child in value.items():
                    navigation(path, child, (*parts, key))
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    navigation(path, child, (*parts, index))

        directory = within(self.root, "Memory", "devices")
        devices = list((device_snapshots or {}).items())
        for entry in sorted(directory.glob("*.yaml")):
            path = self._path("device", entry.stem)
            devices.append((path, self.load_device(entry.stem)))
        for path, device in devices:
            override = device.overrides.get(app_id)
            if override is not None:
                for field in (
                    "page_locator_policy",
                    "locator_policy",
                    "locator_overrides",
                    "coordinate_overrides",
                    "page_t0_dump_mode",
                ):
                    for page_id in page_ids.intersection(getattr(override, field)):
                        pointer(path, ("overrides", app_id, field, page_id))
                for asset_id, asset in override.verification_assets.items():
                    if asset.page_id in page_ids:
                        pointer(path, ("overrides", app_id, "verification_assets", asset_id, "page_id"))
            navigation(path, device.desktop_entries, ("desktop_entries",))
        if references:
            raise AgentError(
                "E_PAGE_REFERENCED",
                "Page removal requires explicit migration of structural references",
                app_id=app_id,
                page_ids=sorted(page_ids),
                references=sorted(set(references)),
            )

    def _validate_ui_device_bindings(self, ui: UIFile, targets: list[dict] | None = None):
        """Check known device references when replacing UI knowledge.

        Candidate device assets supersede their current files during preparation.
        A portable UI need not have assets on every device; Runtime reports those
        missing assets before dispatch.
        """
        previous_ui = read_bytes(self.root, self._path("ui", ui.app_id))
        if previous_ui is not None:
            old = self._decode_model("ui", ui.app_id, previous_ui)
            self.check_page_removal_references(
                ui.app_id, {page.page_id for page in old.pages} - {page.page_id for page in ui.pages}
            )
        candidates = {
            self._target_identifier(target): target["payload"]
            for target in (targets or ())
            if target.get("target_type") == "device"
        }
        directory = within(self.root, "Memory", "devices")
        device_ids = {path.stem for path in directory.glob("*.yaml")} | candidates.keys()
        for device_id in device_ids:
            previous = read_bytes(self.root, self._path("device", device_id))
            if device_id in candidates:
                payload = candidates[device_id]
                model = DeviceFile.model_validate(payload)
                patch = self._verification_device_patch(
                    {
                        "schema_version": model.schema_version,
                        **model.model_dump(mode="json", exclude_unset=True),
                    }
                )
                if patch is not None:
                    payload = self._merge_verification_device(device_id, patch, previous)
                device = self._normalize_model("device", device_id, payload, ui_context={ui.app_id: ui})
            else:
                if previous is None:
                    continue
                device = self._decode_model("device", device_id, previous)
            override = device.overrides.get(ui.app_id)
            if override is not None and override.verification_assets:
                self._validate_asset_bindings(ui, override)

    def _validate_device(
        self,
        data: DeviceFile,
        ui_context: dict[str, UIFile] | None = None,
        *,
        strict_assets: bool = False,
    ):
        identifier(data.device_id)
        for app_id, entry in data.desktop_entries.items():
            try:
                DesktopEntry.model_validate(self._raw(entry))
            except ValidationError as exc:
                errors = [
                    {**error, "loc": ("desktop_entries", app_id, *error["loc"])} for error in exc.errors()
                ]
                reason = str(ValidationError.from_exception_data("DeviceFile", errors))
                raise AgentError(
                    "E_SCHEMA_MISMATCH",
                    "Invalid desktop entry",
                    reason=reason,
                    errors=[
                        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
                        for error in errors
                    ],
                ) from exc
        for app_id, override in data.overrides.items():
            identifier(app_id)
            for page_id in override.page_t0_dump_mode:
                identifier(page_id)
            for asset_id in override.verification_assets:
                identifier(asset_id)
            if override.verification_assets:
                ui = (ui_context or {}).get(app_id)
                if ui is None:
                    content = read_bytes(self.root, self._path("ui", app_id))
                    if content is not None:
                        ui = self._decode_model("ui", app_id, content)
                if ui is not None:
                    self._validate_asset_bindings(ui, override, strict_assets=strict_assets)
            if override.default_locator_policy is not None:
                self._policy(override.default_locator_policy)
            for page_id, order in override.page_locator_policy.items():
                identifier(page_id)
                self._policy(order)
                self._policy(resolve_order(override, page_id))
            for group in (override.locator_policy, override.locator_overrides, override.coordinate_overrides):
                for page_id, elements in group.items():
                    identifier(page_id)
                    for element_id in elements:
                        identifier(element_id)
            for page_id, policies in override.locator_policy.items():
                for element_id, order in policies.items():
                    self._policy(order)
                    self._policy(resolve_order(override, page_id, element_id))
            for page_id, coordinates in override.coordinate_overrides.items():
                for coordinate in coordinates.values():
                    conditions = coordinate.conditions
                    if (
                        conditions.page_id != page_id
                        or not conditions.page_fingerprint.strip()
                        or not coordinate.verified_at.strip()
                        or not math.isfinite(coordinate.x)
                        or not math.isfinite(coordinate.y)
                        or not 0 <= coordinate.x < conditions.screen_width
                        or not 0 <= coordinate.y < conditions.screen_height
                    ):
                        raise AgentError(
                            "E_SEMANTIC_VIOLATION", "Coordinate conditions or bounds are invalid"
                        )
                    if conditions.guard == "image" and not any(
                        guard.purpose == "target"
                        and guard.region.left <= coordinate.x / conditions.screen_width < guard.region.right
                        and guard.region.top <= coordinate.y / conditions.screen_height < guard.region.bottom
                        for guard in conditions.image_guards
                    ):
                        raise AgentError(
                            "E_SEMANTIC_VIOLATION", "Image target guard must contain the final coordinate"
                        )

    @staticmethod
    def _coordinates(device: DeviceFile) -> dict:
        return {
            app_id: {
                page_id: {element_id: coord.model_dump(mode="json") for element_id, coord in elements.items()}
                for page_id, elements in override.coordinate_overrides.items()
                if elements
            }
            for app_id, override in device.overrides.items()
            if any(override.coordinate_overrides.values())
        }

    def _validated_raw(self, target_type: str, target_id: str, payload: Any) -> Any:
        self._path(target_type, target_id)
        raw = self._raw(payload)
        for location in self._coordinate_keys(raw):
            coordinate_root = len(location) == 3 and location[-1] == "coordinate_overrides"
            guard_field = (
                len(location) == 7
                and location[2] == "coordinate_overrides"
                and location[5] == "conditions"
                and location[6] in {"guard", "signature_source", "image_guards"}
            )
            if target_type != "device" or location[0] != "overrides" or not (coordinate_root or guard_field):
                raise AgentError(
                    "E_COORDINATE_WRITE_FORBIDDEN", "Coordinates belong to Runtime device learning"
                )
        return raw

    def _normalize(
        self,
        target_type: str,
        target_id: str,
        payload: Any,
        *,
        ui_context: dict[str, UIFile] | None = None,
        strict_assets: bool = False,
    ) -> dict:
        """Validate YAML knowledge without encoding or changing its source file."""
        return self._normalize_model(
            target_type, target_id, payload, ui_context=ui_context, strict_assets=strict_assets
        ).model_dump(mode="json")

    def _normalize_model(
        self,
        target_type: str,
        target_id: str,
        payload: Any,
        *,
        ui_context: dict[str, UIFile] | None = None,
        strict_assets: bool = False,
    ) -> UIFile | DeviceFile:
        """Keep validated models inside Store; raw inputs always undergo full checks."""
        raw = self._validated_raw(target_type, target_id, payload)
        schema = UIFile if target_type == "ui" else DeviceFile
        try:
            model = schema.model_validate(raw)
        except ValidationError as exc:
            policy_fields = {"locator_policy", "default_locator_policy", "page_locator_policy"}
            policy_error = any(policy_fields.intersection(error["loc"]) for error in exc.errors())
            code = "E_INVALID_POLICY" if policy_error else "E_SCHEMA_MISMATCH"
            raise AgentError(code, "Invalid knowledge schema", reason=str(exc)) from exc
        model_id = model.app_id if isinstance(model, UIFile) else model.device_id
        if model_id != target_id:
            raise AgentError("E_SEMANTIC_VIOLATION", "Payload identity differs from target identifier")
        if isinstance(model, UIFile):
            self._validate_ui(model)
        else:
            self._validate_device(model, ui_context, strict_assets=strict_assets)
        return model

    def _prepare(
        self,
        target_type: str,
        target_id: str,
        payload: Any,
        *,
        ui_context: dict[str, UIFile] | None = None,
        strict_assets: bool = False,
    ) -> tuple[dict, bytes]:
        if target_type in {"skill", "knowledge"}:
            raw = self._validated_raw(target_type, target_id, payload)
            data, content = validate_markdown(self.root, target_type, target_id, raw)
            if any(self._coordinate_keys(data)):
                raise AgentError(
                    "E_COORDINATE_WRITE_FORBIDDEN", "Coordinates belong to Runtime device learning"
                )
            return data, content
        data = self._normalize(
            target_type, target_id, payload, ui_context=ui_context, strict_assets=strict_assets
        )
        return data, yaml_bytes(data)

    def _decode(self, target_type: str, target_id: str, content: bytes) -> dict:
        if target_type in {"skill", "knowledge"}:
            try:
                raw = content.decode("utf-8")
            except UnicodeError as exc:
                raise AgentError("E_SCHEMA_MISMATCH", "Markdown must be UTF-8") from exc
            return self._prepare(target_type, target_id, raw)[0]
        return self._decode_model(target_type, target_id, content).model_dump(mode="json")

    def _decode_model(self, target_type: str, target_id: str, content: bytes) -> UIFile | DeviceFile:
        return self._normalize_model(target_type, target_id, yaml_load(content))

    def _guard_coordinates(
        self, target_type: str, target_id: str, data: dict | UIFile | DeviceFile, previous: bytes | None
    ):
        if target_type == "device":
            before = DeviceFile(device_id=target_id)
            if previous is not None:
                before = self._decode_model("device", target_id, previous)
            after = data if isinstance(data, DeviceFile) else DeviceFile.model_validate(data)
            if self._coordinates(before) != self._coordinates(after):
                raise AgentError(
                    "E_COORDINATE_WRITE_FORBIDDEN",
                    "Agent and pending writes must preserve every existing coordinate and guard unchanged",
                )

    def _guard_verification(self, target_type: str, target_id: str, data: dict, previous: bytes | None):
        """Fixed verification knowledge is only activated by an internal trial commit."""

        def fields(payload):
            if target_type == "ui":
                return {
                    (page["page_id"], element_id): spec
                    for page in payload.get("pages", [])
                    for element_id, spec in [
                        (None, page.get("verification")),
                        *((e["element_id"], e.get("verification")) for e in page.get("elements", [])),
                    ]
                    if spec is not None
                }
            if target_type == "device":
                return {
                    app_id: {
                        "default_t0_dump_mode": override.get("default_t0_dump_mode", "normal"),
                        **{
                            key: override.get(key, {}) for key in ("verification_assets", "page_t0_dump_mode")
                        },
                    }
                    for app_id, override in payload.get("overrides", {}).items()
                    if override.get("verification_assets")
                    or override.get("page_t0_dump_mode")
                    or override.get("default_t0_dump_mode", "normal") != "normal"
                }
            return {}

        before = self._decode(target_type, target_id, previous) if previous is not None else {}
        if fields(before) != fields(data):
            raise AgentError(
                "E_VERIFICATION_WRITE_FORBIDDEN",
                "Fixed verification changes require a verified pending trial",
            )

    @staticmethod
    def _verification_device_patch(payload: dict) -> dict | None:
        """Narrow field merge for device verification trials; no coordinate path."""
        overrides = payload.get("overrides", {})
        if not any(
            o.get("verification_assets") or o.get("page_t0_dump_mode") or "default_t0_dump_mode" in o
            for o in overrides.values()
        ):
            return None
        if any(payload.get(key) for key in ("device_info", "installed_apps", "desktop_entries")) or any(
            value
            for override in overrides.values()
            for key, value in override.items()
            if key not in {"verification_assets", "page_t0_dump_mode", "default_t0_dump_mode"}
        ):
            raise AgentError(
                "E_SEMANTIC_VIOLATION", "Device verification targets must contain only verification fields"
            )
        return {
            "schema_version": payload["schema_version"],
            "device_id": payload["device_id"],
            "overrides": {
                app_id: {
                    **{key: override.get(key, {}) for key in ("verification_assets", "page_t0_dump_mode")},
                    **(
                        {"default_t0_dump_mode": override["default_t0_dump_mode"]}
                        if "default_t0_dump_mode" in override
                        else {}
                    ),
                }
                for app_id, override in overrides.items()
            },
        }

    def _merge_verification_device(self, target_id: str, patch: dict, previous: bytes | None) -> dict:
        data = (
            self._decode("device", target_id, previous)
            if previous is not None
            else (DeviceFile(device_id=target_id).model_dump(mode="json"))
        )
        for app_id, override in patch["overrides"].items():
            app = data["overrides"].setdefault(app_id, {})
            for key in ("verification_assets", "page_t0_dump_mode"):
                app.setdefault(key, {}).update(override[key])
            if "default_t0_dump_mode" in override:
                app["default_t0_dump_mode"] = override["default_t0_dump_mode"]
        return data

    def load_app_ui(self, app_id: str) -> UIFile:
        result = self.query_knowledge("ui", app_id)
        return UIFile.model_validate(result["payload"])

    def _read_app_identities(self) -> tuple[dict[str, str], list[dict]]:
        """Read real App identities for a new session, without loading UI snapshots.

        This internal directory read never synthesizes the empty UI returned by
        query_knowledge for missing files. Each entry uses the normal safe path
        and schema checks; a broken entry cannot hide other valid Apps.
        """
        identities, diagnostics = {}, []

        def failed(path, exc, app_id=None):
            diagnostics.append(
                {"app_id": app_id, "path": str(path), "reason": "identity_read_failed", **error_summary(exc)}
            )

        directory = self.root / "Memory" / "apps"
        try:
            directory = within(self.root, "Memory", "apps")
            entries = sorted(directory.iterdir(), key=lambda entry: entry.name) if directory.exists() else []
        except (AgentError, OSError) as exc:
            failed(directory, exc)
            return identities, diagnostics
        for entry in entries:
            path = entry / "ui.yaml"
            try:
                identifier(entry.name)
                within(self.root, "Memory", "apps", entry.name)
                if not entry.is_dir():
                    continue
                path = self._path("ui", entry.name)
                content = read_bytes(self.root, path)
                if content is None:
                    continue
                data = self._decode("ui", entry.name, content)
                package = data["app_package"]
                if not isinstance(package, str) or not package.strip() or package != package.strip():
                    diagnostics.append(
                        {"app_id": entry.name, "path": str(path), "reason": "app_package_missing_or_invalid"}
                    )
                    continue
                identities[data["app_id"]] = package
            except (AgentError, OSError, ValueError, RecursionError) as exc:
                failed(path, exc, entry.name)
        return identities, diagnostics

    def load_device(self, device_id: str) -> DeviceFile:
        result = self.query_knowledge("device", device_id)
        return DeviceFile.model_validate(result["payload"])

    def load_skill(self, skill_id: str) -> dict:
        result = self.query_knowledge("skill", skill_id)
        payload = result["payload"]
        metadata = payload["frontmatter"]
        script_path = None
        if metadata["script"] is not None:
            script_path = within(self.root, "Memory", "skills", skill_id, metadata["script"])
            if not script_path.is_file():
                raise AgentError("E_FILE_NOT_FOUND", "Skill script does not exist", path=str(script_path))
        return {
            **result,
            **metadata,
            "frontmatter": metadata,
            "body": payload["body"],
            "script_path": str(script_path) if script_path is not None else None,
        }

    def query_knowledge(self, target_type: str, identifier: str, *, expected_hash: str | None = None) -> dict:
        """Read once and optionally check the raw hash before decoding/validation.

        None leaves the read unchecked. The returned hash and payload always
        describe the same bytes, even when a concurrent edit leaves invalid YAML.
        """
        path = self._path(target_type, identifier)
        content = read_bytes(self.root, path)
        content_hash = digest(content) if content is not None else None
        if expected_hash is not None and content_hash != expected_hash.lower():
            raise AgentError(
                "E_CONFLICT",
                "Knowledge baseline changed",
                target_type=target_type,
                expected=expected_hash.lower(),
                actual=content_hash,
            )
        if content is None:
            if target_type == "ui":
                payload = UIFile(app_id=identifier).model_dump(mode="json")
            elif target_type == "device":
                payload = DeviceFile(device_id=identifier).model_dump(mode="json")
            else:
                raise AgentError("E_FILE_NOT_FOUND", "Knowledge file does not exist", path=str(path))
        else:
            payload = self._decode(target_type, identifier, content)
        return {
            "payload": payload,
            "content_hash": content_hash,
            "path": str(path),
        }

    def _write(
        self,
        target_type: str,
        target_id: str,
        payload: Any,
        expected_hash: str | None,
        audit: WriteAudit,
        *,
        verified_pending: bool = False,
        ui_context: dict[str, UIFile] | None = None,
    ) -> dict:
        """Replace a complete file under the store lock; None expects absence."""
        path = self._path(target_type, target_id)
        previous = read_bytes(self.root, path)
        audit.track(path, previous)
        data, content = self._prepare(target_type, target_id, payload, ui_context=ui_context)
        self._cas(previous, expected_hash, required=True)
        self._guard_coordinates(target_type, target_id, data, previous)
        if target_type == "skill":
            before = self._decode(target_type, target_id, previous) if previous is not None else {}
            if any(
                payload.get("frontmatter", {}).get(field) is not None
                for payload in (before, data)
                for field in ("script", "builtin", "execution")
            ):
                raise AgentError(
                    "E_SEMANTIC_VIOLATION",
                    "Skill writes require text-only content and an existing text-only Skill",
                )
        if not verified_pending:
            self._guard_verification(target_type, target_id, data, previous)
        if target_type == "ui":
            self._validate_ui_device_bindings(UIFile.model_validate(data))
        atomic_write(self.root, path, content)
        audit.written(content)
        return {
            "status": "success",
            "path": str(path),
            "payload": data,
            "content_hash": digest(content),
            "content_hash_before": digest(previous) if previous is not None else None,
        }

    def write_knowledge(
        self, target_type: str, identifier: str, payload: Any, expected_hash: str | None = None
    ) -> dict:
        """Agent full replacement: None creates; updates require the current hash.

        Returns audit_status/audit_path/memory_written in addition to file data.
        An audit failure after replacement returns success with audit_status=failed.
        """
        with self._locked():
            with WriteAudit(
                self.root,
                "write_knowledge",
                {"target_type": target_type, "identifier": identifier},
                expected_hash,
            ) as audit:
                return audit.returning(self._write(target_type, identifier, payload, expected_hash, audit))

    def write_learning(
        self, device_id: str, update: LearningUpdate, expected_hash: str | None = None
    ) -> dict:
        """Internal field merge; caller must validate the action evidence.

        Without expected_hash, merge into the latest device file under the store
        lock. Supplying a hash additionally requires that baseline to match.
        Audit failure returns a successful Memory result with audit_error.
        """
        raw = self._raw(update)
        refs = {"action_id": raw.get("action_id")} if isinstance(raw, dict) else {}
        target = {"target_type": "device", "identifier": device_id}
        if isinstance(raw, dict):
            target.update({key: raw.get(key) for key in ("app_id", "page_id", "element_id")})
        with self._locked():
            with WriteAudit(self.root, "write_learning", target, expected_hash, **refs) as audit:
                path = self._path("device", device_id)
                previous = read_bytes(self.root, path)
                audit.track(path, previous)
                try:
                    update = LearningUpdate.model_validate(raw)
                except ValidationError as exc:
                    raise AgentError("E_SCHEMA_MISMATCH", "Invalid learning update", reason=str(exc)) from exc
                for value in (update.action_id, update.app_id, update.page_id, update.element_id):
                    identifier(value)
                if update.coordinate is None and update.order is None and update.stale is None:
                    raise AgentError("E_SEMANTIC_VIOLATION", "Learning update has no changes")
                if update.order is not None:
                    self._policy(update.order)
                if update.coordinate is not None and update.coordinate.conditions.page_id != update.page_id:
                    raise AgentError("E_SEMANTIC_VIOLATION", "Learning coordinate belongs to another page")
                self._cas(previous, expected_hash)
                data = self.load_device(device_id).model_dump(mode="json")
                app = data["overrides"].setdefault(update.app_id, {})
                if update.coordinate is not None:
                    app.setdefault("coordinate_overrides", {}).setdefault(update.page_id, {})[
                        update.element_id
                    ] = update.coordinate.model_dump(mode="json")
                if update.stale is not None:
                    coordinate = (
                        app.get("coordinate_overrides", {}).get(update.page_id, {}).get(update.element_id)
                    )
                    if coordinate is None:
                        raise AgentError("E_SEMANTIC_VIOLATION", "Cannot mark a missing coordinate stale")
                    coordinate["stale"] = update.stale
                if update.order is not None:
                    app.setdefault("locator_policy", {}).setdefault(update.page_id, {})[update.element_id] = (
                        update.order
                    )
                data, content = self._prepare("device", device_id, data)
                atomic_write(self.root, path, content)
                audit.written(content)
                return audit.returning(
                    {
                        "status": "success",
                        "path": str(path),
                        "payload": data,
                        "content_hash": digest(content),
                        "content_hash_before": digest(previous) if previous is not None else None,
                        "action_id": update.action_id,
                    }
                )

    def write_evidence(
        self, session_id: str, kind: str, payload: Any, *, include_evidence_ref: bool = False
    ) -> str:
        """Record an outcome, optionally adding its final path to a mapping payload."""
        identifier(session_id)
        identifier(kind)
        parts = ("Evidence", "sessions", session_id, f"{kind}_{uuid4().hex}.yaml")
        payload = self._raw(payload)
        if include_evidence_ref:
            # Allocate the final reference before serializing the mapping once.
            payload = {**payload, "evidence_ref": str(self.root.joinpath(*parts))}
        content = evidence_yaml_bytes(payload)
        with evidence_lock(self._locked()):
            path = within(self.root, *parts)
            atomic_write_evidence(self.root, path, content)
        return str(path)

    def read_tool_result(self, result_ref: str) -> dict:
        return read_tool_result(self.root, result_ref)

    def _pending_path(self, pending_id: str) -> Path:
        identifier(pending_id)
        return within(self.root, "Evidence", "pending", f"{pending_id}.yaml")

    @staticmethod
    def _target_identifier(target: dict) -> str:
        target_type = target.get("target_type")
        field = {"ui": "app_id", "device": "device_id"}.get(target_type)
        if field is None:
            raise AgentError("E_UNKNOWN_TARGET_TYPE", "Unknown pending target type", target_type=target_type)
        result = target.get("identifier", target.get(field))
        if field in target and target[field] != result:
            raise AgentError("E_SEMANTIC_VIOLATION", "Conflicting pending target identifiers")
        return identifier(result)

    def create_pending(self, candidate: dict) -> dict:
        """Store immutable UI/device candidates without applying their targets."""
        if not isinstance(candidate, dict):
            raise AgentError("E_SCHEMA_MISMATCH", "Pending candidate must be a mapping")
        data = copy.deepcopy(candidate)
        pending_id = identifier(data.setdefault("pending_id", f"pend_{uuid4().hex}"))
        if any(key in data for key in ("content_hash", "applied_targets", "target_results")):
            raise AgentError("E_SCHEMA_MISMATCH", "Pending progress fields are store-owned")
        targets = data.get("targets")
        if (
            not isinstance(targets, list)
            or not targets
            or not all(isinstance(target, dict) for target in targets)
        ):
            raise AgentError("E_SCHEMA_MISMATCH", "Pending requires a nonempty list of target mappings")
        target_ids = [identifier(target.get("target_id")) for target in targets]
        if len(set(target_ids)) != len(target_ids):
            raise AgentError("E_SEMANTIC_VIOLATION", "Duplicate pending target_id")
        with self._locked():
            path = self._pending_path(pending_id)
            if read_bytes(self.root, path) is not None:
                raise AgentError("E_CONFLICT", "Pending candidate already exists", pending_id=pending_id)
            ui_context = self._pending_ui_context(targets)
            for target in targets:
                dependencies = target.setdefault("dependencies", [])
                if not isinstance(dependencies, list) or any(
                    dep not in target_ids or dep == target["target_id"] for dep in dependencies
                ):
                    raise AgentError("E_SEMANTIC_VIOLATION", "Invalid pending dependencies")
                target_type = target.get("target_type")
                target_id = self._target_identifier(target)
                memory_path = self._path(target_type, target_id)
                previous = read_bytes(self.root, memory_path)
                if any(self._coordinate_keys(self._raw(target.get("payload")))):
                    raise AgentError(
                        "E_COORDINATE_WRITE_FORBIDDEN",
                        "Pending candidates cannot contain coordinate overrides",
                    )
                model = self._normalize_model(
                    target_type,
                    target_id,
                    target.get("payload"),
                    ui_context=ui_context,
                    strict_assets=True,
                )
                payload = model.model_dump(mode="json")
                if target_type == "device":
                    requested = self._raw(target.get("payload")).get("overrides", {})
                    for app_id, override in payload["overrides"].items():
                        if "default_t0_dump_mode" not in requested[app_id]:
                            # Loader defaults initialize Memory, but must not turn
                            # an asset/page patch into an App-default candidate.
                            override.pop("default_t0_dump_mode", None)
                verification_patch = (
                    self._verification_device_patch(payload) if target_type == "device" else None
                )
                checked_model = model
                if verification_patch is not None:
                    checked_model = self._normalize_model(
                        "device",
                        target_id,
                        self._merge_verification_device(target_id, verification_patch, previous),
                        ui_context=ui_context,
                    )
                self._guard_coordinates(target_type, target_id, checked_model, previous)
                # Schema defaults must not introduce a forbidden coordinate field
                # into a candidate that will be inspected by Runtime's trial gate.
                if target_type == "device":
                    for app_id, override in payload["overrides"].items():
                        if override.get("default_locator_policy") or override.get("page_locator_policy"):
                            raise AgentError(
                                "E_INVALID_POLICY",
                                "Pending trials do not support default_locator_policy or "
                                "page_locator_policy; apply manual App/page policies with write_knowledge",
                                app_id=app_id,
                            )
                        override.pop("coordinate_overrides", None)
                if verification_patch is not None:
                    payload = verification_patch
                target["payload"] = payload
                target["identifier"] = target_id
                identity_field = {"ui": "app_id", "device": "device_id"}[target_type]
                target[identity_field] = target_id
                # Bind the target's baseline, including absence, at candidate creation.
                target.setdefault("expected_hash", digest(previous) if previous is not None else None)
            self._validate_pending_verification_dependencies(targets)
            for ui in ui_context.values():
                self._validate_ui_device_bindings(ui, targets)
            atomic_write(self.root, path, yaml_bytes(data))
        return self.load_pending(pending_id)

    def _pending_ui_context(self, targets: list[dict]) -> dict[str, UIFile]:
        context = {}
        for target in targets:
            if target.get("target_type") == "ui":
                app_id = self._target_identifier(target)
                candidate = self._normalize_model("ui", app_id, target.get("payload"))
                if app_id in context:
                    previous = context[app_id]
                    if (previous.schema_version, previous.app_package) != (
                        candidate.schema_version,
                        candidate.app_package,
                    ):
                        raise AgentError(
                            "E_SEMANTIC_VIOLATION",
                            "Pending UI targets have conflicting App metadata",
                            app_id=app_id,
                        )
                    pages = {page.page_id: page for page in previous.pages}
                    for page in candidate.pages:
                        if page.page_id in pages and pages[page.page_id] != page:
                            raise AgentError(
                                "E_SEMANTIC_VIOLATION",
                                "Pending UI targets have conflicting page definitions",
                                app_id=app_id,
                                page_id=page.page_id,
                            )
                        pages[page.page_id] = page
                    candidate = candidate.model_copy(update={"pages": list(pages.values())})
                    self._validate_ui(candidate)
                context[app_id] = candidate
        return context

    @staticmethod
    def _validate_pending_verification_dependencies(targets: list[dict]):
        for target in targets:
            if target.get("target_type") != "ui":
                continue
            ui = UIFile.model_validate(target["payload"])
            refs = {ref for ref, _, _, _ in _verification_references(ui)}
            for device_target in targets:
                if device_target.get("target_type") != "device":
                    continue
                override = device_target["payload"].get("overrides", {}).get(ui.app_id, {})
                assets = override.get("verification_assets", {})
                default_used = "default_t0_dump_mode" in override and any(
                    page.page_id not in override.get("page_t0_dump_mode", {})
                    and any(
                        spec is None or spec.method in {"T0", "page_policy"}
                        for spec in [
                            page.verification,
                            *(element.verification or page.verification for element in page.elements),
                        ]
                    )
                    for page in ui.pages
                )
                if (refs.intersection(assets) or default_used) and device_target["target_id"] not in target[
                    "dependencies"
                ]:
                    raise AgentError(
                        "E_SEMANTIC_VIOLATION",
                        "UI verification requires an explicit device configuration dependency",
                        target_id=target["target_id"],
                        dependency=device_target["target_id"],
                    )

    def load_pending(self, pending_id: str) -> dict:
        path = self._pending_path(pending_id)
        content = read_bytes(self.root, path)
        if content is None:
            raise AgentError("E_FILE_NOT_FOUND", "Pending candidate does not exist", pending_id=pending_id)
        data = yaml_load(content)
        if (
            not isinstance(data, dict)
            or data.get("pending_id") != pending_id
            or not isinstance(data.get("targets"), list)
        ):
            raise AgentError("E_SCHEMA_MISMATCH", "Invalid pending candidate")
        progress_path = within(self.root, "Evidence", "pending", "progress", f"{pending_id}.yaml")
        progress_content = read_bytes(self.root, progress_path)
        progress = yaml_load(progress_content) if progress_content is not None else {}
        if not isinstance(progress, dict):
            raise AgentError("E_SCHEMA_MISMATCH", "Invalid pending progress")
        candidate_hash = digest(content)
        # Progress from an older candidate is never trusted after a file edit.
        results = (
            progress.get("target_results", {}) if progress.get("candidate_hash") == candidate_hash else {}
        )
        if not isinstance(results, dict):
            raise AgentError("E_SCHEMA_MISMATCH", "Invalid pending target results")
        return {
            **data,
            "payload": data,
            "path": str(path),
            "content_hash": candidate_hash,
            "target_results": results,
            "applied_targets": list(results),
        }

    def commit_pending_target(self, pending_id: str, target_id: str, expected_hash: str) -> dict:
        """Internal, Runtime-only: trial coverage/dependencies MUST be verified by caller.

        ``expected_hash`` binds the immutable candidate (not the progress sidecar).
        Each target's ``expected_hash`` separately binds its Memory baseline. Thus
        all targets in a verified trial can use the same candidate hash.
        If Memory is applied but the progress sidecar fails, return applied with
        progress_status=failed and progress_error. Audit errors likewise remain
        visible without changing the applied Memory outcome.
        """
        with self._locked():
            with WriteAudit(
                self.root,
                "commit_pending_target",
                {"target_id": target_id},
                pending_id=pending_id,
                expected_pending_hash=expected_hash,
            ) as audit:
                identifier(target_id)
                pending = self.load_pending(pending_id)
                audit.record["evidence_refs"]["pending_hash"] = pending["content_hash"]
                target = next((t for t in pending["targets"] if t.get("target_id") == target_id), None)
                if target is None:
                    raise AgentError("E_MISSING_TARGET", "Pending target does not exist", target_id=target_id)
                target_identifier = self._target_identifier(target)
                path = self._path(target["target_type"], target_identifier)
                audit.track(path, read_bytes(self.root, path))
                audit.record["target"].update(target_type=target["target_type"], identifier=target_identifier)
                audit.record["expected_hash"] = WriteAudit.references({"value": target.get("expected_hash")})[
                    "value"
                ]
                if not expected_hash or pending["content_hash"] != expected_hash:
                    raise AgentError(
                        "E_CONFLICT", "Pending candidate changed", actual=pending["content_hash"]
                    )
                if any(self._coordinate_keys(self._raw(target.get("payload")))):
                    raise AgentError(
                        "E_COORDINATE_WRITE_FORBIDDEN",
                        "Pending candidates cannot contain coordinate overrides",
                    )
                if target_id in pending["target_results"]:
                    audit.record["outcome"] = "noop"
                    return audit.returning(
                        {**pending["target_results"][target_id], "content_hash": expected_hash}
                    )
                ui_context = self._pending_ui_context(pending["targets"])
                self._validate_pending_verification_dependencies(pending["targets"])
                payload = target["payload"]
                if target["target_type"] == "device":
                    self._normalize_model(
                        "device",
                        target_identifier,
                        payload,
                        ui_context=ui_context,
                        strict_assets=True,
                    )
                    patch = self._verification_device_patch(payload)
                    if patch is not None:
                        payload = self._merge_verification_device(
                            target_identifier, patch, read_bytes(self.root, path)
                        )
                memory_result = self._write(
                    target["target_type"],
                    target_identifier,
                    payload,
                    target.get("expected_hash"),
                    audit,
                    verified_pending=True,
                    ui_context=ui_context,
                )
                result = {
                    "status": "applied",
                    "target_id": target_id,
                    "path": memory_result["path"],
                    "memory_content_hash": memory_result["content_hash"],
                    "progress_status": "recorded",
                }
                results = {**pending["target_results"], target_id: result}
                try:
                    progress_path = within(self.root, "Evidence", "pending", "progress", f"{pending_id}.yaml")
                    atomic_write(
                        self.root,
                        progress_path,
                        yaml_bytes(
                            {
                                "candidate_hash": expected_hash,
                                "target_results": results,
                            }
                        ),
                    )
                    audit.record["pending_progress_written"] = True
                except Exception as exc:
                    audit.record.update(
                        outcome="partial", pending_progress_written=False, error=error_summary(exc)
                    )
                    result.update(progress_status="failed", progress_error=error_summary(exc))
                return audit.returning({**result, "content_hash": expected_hash})
