"""Archive supplied evidence and extract UI candidates without device commands.

Trajectory JSON: {skill_id, steps: [{step_id, action_type, captured_at, layout,
version, app_id?, page_id?, element_id?, selector?, point?, dump?: {path,
captured_at, layout, version}}]}. XML paths are relative to the trajectory file.
Page identifiers and semantic field names must come from supplied evidence.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from phone_agent.common.errors import AgentError
from phone_agent.common.models import ElementSpec, Locator, Page, PageDetection, UIFile

CAPABILITIES = {
    "manual_steps": True,
    "evidence_import": True,
    "deterministic_dump_extraction": True,
    "getevent_capture": False,
    "llm_parameterization": False,
    "full_recording_available": False,
}


class EvidenceStore(Protocol):
    def write_evidence(self, session_id: str, kind: str, payload: dict) -> Any: ...

    def create_pending(self, candidate: dict) -> dict: ...


@dataclass(frozen=True)
class DumpSnapshot:
    xml: str
    captured_at: float
    layout: str
    version: int

    def matches(self, step: dict) -> bool:
        stamp = step.get("captured_at")
        return (
            isinstance(self.xml, str)
            and isinstance(stamp, (int, float))
            and not isinstance(stamp, bool)
            and math.isfinite(stamp)
            and isinstance(self.captured_at, (int, float))
            and not isinstance(self.captured_at, bool)
            and math.isfinite(self.captured_at)
            and 0 <= self.captured_at <= stamp
            and isinstance(self.layout, str)
            and bool(self.layout)
            and self.layout == step.get("layout")
            and isinstance(self.version, int)
            and not isinstance(self.version, bool)
            and isinstance(step.get("version"), int)
            and not isinstance(step.get("version"), bool)
            and self.version >= 0
            and self.version == step.get("version")
        )


def _node_locators(node: ET.Element) -> list[Locator]:
    return [
        Locator(strategy=strategy, value=node.attrib[attribute])
        for attribute, strategy in [
            ("resource-id", "resource_id"),
            ("text", "text"),
            ("content-desc", "content_desc"),
        ]
        if node.attrib.get(attribute, "").strip()
    ]


def _identity(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and value not in {".", ".."}
        and not any(character in value for character in "/\\\x00:")
        and not any(ord(character) < 32 for character in value)
    )


def _extract(step: dict, dump: DumpSnapshot) -> tuple[dict | None, str]:
    if not dump.matches(step):
        return None, "dump_stale_or_unversioned"
    if not all(_identity(step.get(key)) for key in ("app_id", "page_id")):
        return None, "page_identity_missing"
    if "<!DOCTYPE" in dump.xml or "<!ENTITY" in dump.xml:
        return None, "dump_invalid_xml"
    try:
        root = ET.fromstring(dump.xml)
    except ET.ParseError:
        return None, "dump_invalid_xml"
    nodes = [node for node in root.iter() if node.attrib.get("visible-to-user", "true") != "false"]
    package = root.attrib.get("package") or next(
        (n.attrib["package"] for n in nodes if n.attrib.get("package")), None
    )
    if not package:
        return None, "app_package_missing"
    # Ignore keyboard/system-window nodes when forming an app's page fingerprint.
    nodes = [n for n in nodes if n.attrib.get("package", package) == package]
    counts = Counter((loc.strategy, loc.value) for node in nodes for loc in _node_locators(node))
    unique = {
        id(node): [loc for loc in _node_locators(node) if counts[(loc.strategy, loc.value)] == 1]
        for node in nodes
    }
    fingerprint = []
    for node in nodes:
        if unique[id(node)]:
            fingerprint.append(unique[id(node)][0])
        if len(fingerprint) == 2:
            break
    if len(fingerprint) < 2:
        return None, "page_fingerprint_insufficient"
    matches = []
    selector = step.get("selector")
    if isinstance(selector, dict) and selector.get("strategy") in {"resource_id", "text", "content_desc"}:
        matches = [
            node
            for node in nodes
            if any(
                loc.strategy == selector["strategy"] and loc.value == selector.get("value")
                for loc in _node_locators(node)
            )
        ]
    elif isinstance(step.get("point"), (list, tuple)) and len(step["point"]) == 2:
        x, y = step["point"]
        if not all(
            isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            for value in (x, y)
        ):
            return None, "point_invalid"
        bounded = []
        for node in nodes:
            bound = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", node.attrib.get("bounds", ""))
            if bound:
                left, top, right, bottom = map(int, bound.groups())
                if left <= x < right and top <= y < bottom and unique[id(node)]:
                    bounded.append(((right - left) * (bottom - top), node))
        if bounded:
            smallest = min(area for area, _ in bounded)
            matches = [node for area, node in bounded if area == smallest]
    if len(matches) != 1:
        return None, "element_unresolved"
    node = matches[0]
    locators = unique[id(node)]
    resource_id = node.attrib.get("resource-id", "")
    # Android's actual resource name is a usable local identity; its full value
    # stays in the locator. Text-only controls need an explicitly supplied name.
    element_id = step.get("element_id") or (
        resource_id.split(":id/", 1)[1] if ":id/" in resource_id else None
    )
    if not locators or not _identity(element_id):
        return None, "element_identity_missing"
    element = ElementSpec(
        element_id=element_id,
        locators=locators,
        description=node.attrib.get("content-desc") or node.attrib.get("text", ""),
    )
    page = Page(
        page_id=step["page_id"], detection=PageDetection(key_elements=fingerprint), elements=[element]
    )
    return {"app_id": step["app_id"], "app_package": package, "page": page.model_dump(mode="json")}, "bound"


class RecordingManager:
    """One manual recording at a time, producing Evidence and new UI pending targets.

    Each recorded action consumes its supplied dump. Reusing a consumed snapshot
    requires a fresh capture, even when the page name has stayed unchanged.
    The caller supplies page identity and layout versions; this module infers neither.
    """

    def __init__(self, store: EvidenceStore, session_id: str):
        self.store = store
        self.session_id = session_id
        self._recording_id: str | None = None
        self._skill_id: str | None = None
        self._steps: list[dict] = []
        self._consumed: set[tuple] = set()
        self._warnings: list[str] = []

    def start(self, skill_id: str) -> dict:
        if self._recording_id is not None:
            raise AgentError("E_RECORDING_ACTIVE", "a manual recording is already active")
        if not isinstance(skill_id, str) or not skill_id.strip():
            raise AgentError("E_INVALID_RECORDING", "skill_id is required")
        self._recording_id = f"recording_{uuid4().hex}"
        self._skill_id = skill_id
        self._steps = []
        self._consumed = set()
        self._warnings = []
        return {
            "recording_id": self._recording_id,
            "status": "manual_recording",
            "capabilities": dict(CAPABILITIES),
        }

    def record_step(self, step: dict, dump: DumpSnapshot | None = None) -> dict:
        if self._recording_id is None:
            raise AgentError("E_RECORDING_INACTIVE", "start a manual recording first")
        if not isinstance(step, dict) or not all(
            isinstance(step.get(key), str) and step[key].strip() for key in ("step_id", "action_type")
        ):
            raise AgentError("E_INVALID_RECORDING", "step_id and action_type are required")
        if any(record["step"]["step_id"] == step["step_id"] for record in self._steps):
            raise AgentError("E_INVALID_RECORDING", "step_id must be unique")
        binding, reason = None, "dump_missing"
        if dump is not None:
            if not dump.matches(step):
                reason = "dump_stale_or_unversioned"
            else:
                signature = (
                    dump.captured_at,
                    dump.layout,
                    dump.version,
                    hashlib.sha256(dump.xml.encode()).hexdigest(),
                )
                if signature in self._consumed:
                    reason = "dump_consumed_by_previous_action"
                elif (
                    self._steps
                    and isinstance(self._steps[-1]["step"].get("captured_at"), (int, float))
                    and (dump.captured_at <= self._steps[-1]["step"]["captured_at"])
                ):
                    reason = "dump_predates_previous_action"
                else:
                    binding, reason = _extract(step, dump)
                    self._consumed.add(signature)
        payload = {
            "recording_id": self._recording_id,
            "step": deepcopy(step),
            "dump": asdict(dump) if dump is not None else None,
            "binding": binding,
            "binding_status": reason,
        }
        evidence_ref = self.store.write_evidence(self.session_id, "recording", payload)
        record = {**payload, "evidence_ref": evidence_ref}
        self._steps.append(record)
        return deepcopy(record)

    def stop(self) -> dict:
        if self._recording_id is None:
            raise AgentError("E_RECORDING_INACTIVE", "no manual recording is active")
        # One new UI target per app. No Skill semantics or existing-file merge is inferred.
        apps: dict[str, dict] = {}
        conflicts: set[str] = set()
        for record in self._steps:
            binding = record["binding"]
            if binding is None:
                continue
            app_id = binding["app_id"]
            app = apps.setdefault(
                app_id, {"package": binding["app_package"], "pages": {}, "steps": [], "refs": []}
            )
            if app["package"] != binding["app_package"]:
                conflicts.add(app_id)
                continue
            page = deepcopy(binding["page"])
            stored = app["pages"].setdefault(page["page_id"], page)
            if stored != page:
                elements = {element["element_id"]: element for element in stored["elements"]}
                for element in page["elements"]:
                    if element["element_id"] in elements and elements[element["element_id"]] != element:
                        conflicts.add(app_id)
                    elif element["element_id"] not in elements:
                        stored["elements"].append(element)
            app["steps"].append(record["step"]["step_id"])
            app["refs"].append(record["evidence_ref"])
        targets = []
        for app_id, app in apps.items():
            if app_id in conflicts:
                self._warnings.append(f"conflicting_app_evidence:{app_id}")
                continue
            ui = UIFile(app_id=app_id, app_package=app["package"], pages=list(app["pages"].values()))
            targets.append(
                {
                    "target_id": f"ui_{app_id}",
                    "target_type": "ui",
                    "app_id": app_id,
                    "payload": ui.model_dump(mode="json"),
                    "dependencies": [],
                    "expected_hash": None,
                    "verification_requirements": {"required_steps": app["steps"]},
                    "evidence_refs": app["refs"],
                }
            )
        pending_id = f"pending_{uuid4().hex}" if targets else None
        pending_ref = None
        pending_hash = None
        if targets:
            pending = self.store.create_pending(
                {
                    "pending_id": pending_id,
                    "source": "demo",
                    "skill_id": self._skill_id,
                    "targets": targets,
                    "recording_id": self._recording_id,
                }
            )
            pending_ref = pending.get("path")
            pending_hash = pending["content_hash"]
        result = {
            "recording_id": self._recording_id,
            "status": "pending_created" if targets else "raw_evidence_only",
            "pending_id": pending_id,
            "pending_ref": pending_ref,
            "pending_hash": pending_hash,
            "targets": targets,
            "steps": deepcopy(self._steps),
            "warnings": list(self._warnings),
            "capabilities": dict(CAPABILITIES),
            "limitations": ["getevent capture is unimplemented", "LLM parameterization is unimplemented"],
        }
        self._recording_id = None
        return result

    def import_evidence(self, trajectory_path: str | Path) -> dict:
        if self._recording_id is not None:
            raise AgentError("E_RECORDING_ACTIVE", "stop the active recording before importing")
        path = Path(trajectory_path)
        raw = path.read_bytes()
        trajectory = json.loads(raw)
        if not isinstance(trajectory, dict) or not isinstance(trajectory.get("steps"), list):
            raise AgentError("E_INVALID_RECORDING", "trajectory must contain a steps list")
        self.start(trajectory.get("skill_id"))
        source_ref = self.store.write_evidence(
            self.session_id,
            "recording",
            {
                "recording_id": self._recording_id,
                "source_path": str(path),
                "source_sha256": hashlib.sha256(raw).hexdigest(),
                "trajectory": trajectory,
            },
        )
        for raw_step in trajectory["steps"]:
            if not isinstance(raw_step, dict):
                self._warnings.append("invalid_step_archived_in_source")
                continue
            step = deepcopy(raw_step)
            metadata = step.pop("dump", None)
            dump = None
            if isinstance(metadata, dict):
                try:
                    xml_path = path.parent / metadata["path"]
                    dump = DumpSnapshot(
                        xml=xml_path.read_text(encoding="utf-8"),
                        captured_at=metadata["captured_at"],
                        layout=metadata["layout"],
                        version=metadata["version"],
                    )
                except (OSError, KeyError, TypeError, UnicodeError) as exc:
                    self._warnings.append(f"dump_unavailable:{step.get('step_id')}:{type(exc).__name__}")
            try:
                self.record_step(step, dump)
            except AgentError as exc:
                self._warnings.append(f"invalid_step_archived_in_source:{exc.code}")
        return {**self.stop(), "source_ref": source_ref}
