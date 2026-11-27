"""Independent recognition of action archives, with no device or knowledge I/O."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from pathlib import Path
from uuid import uuid4

from PIL import Image

from phone_agent.common.errors import AgentError
from phone_agent.common.models import Observation, UiElement, UIFile
from phone_agent.common.timing import timed
from phone_agent.common.ui_tree import parse_hierarchy_with_package
from phone_agent.perception.fingerprints import layout_signature
from phone_agent.runtime.observation_resources import ocr_hints


def _invalid(reason: str) -> AgentError:
    return AgentError("E_UNVERIFIED_LEARNING", "Archived witness evidence is unavailable", reason=reason)


def _frame_digest(original: Observation) -> str:
    if not original.screenshot_ref:
        raise _invalid("archived_frame_missing")
    recorded = original.diagnostics.get("frame_sha256")
    if not isinstance(recorded, str) or re.fullmatch(r"[0-9a-fA-F]{64}", recorded) is None:
        raise _invalid("archived_frame_hash_missing")
    with Image.open(original.screenshot_ref) as image:
        if image.size != (original.screen_width, original.screen_height):
            raise _invalid("archived_frame_dimensions_mismatch")
        digest = hashlib.sha256(image.convert("RGB").tobytes()).hexdigest()
    if digest != recorded.lower():
        raise _invalid("archived_frame_changed")
    return digest


def _tree(original: Observation):
    if not original.xml_ref:
        raise _invalid("archived_xml_missing")
    diagnostics = original.diagnostics
    error = diagnostics.get("T0")
    if error in {"skipped_for_frame_probe", "skipped_by_policy"} and diagnostics.get("t0_attempted") is True:
        error = None
    if error or diagnostics.get("T0_error") or diagnostics.get("tree_complete") is False:
        raise _invalid("archived_tree_incomplete")
    path = Path(original.xml_ref)
    content = path.read_bytes()
    xml = content.decode("utf-8")
    elements, package = parse_hierarchy_with_package(xml)
    archived = [element for element in original.elements if element.source == "T0"]
    if not elements or not archived:
        raise _invalid("archived_tree_incomplete")
    if not package or package != original.app_package:
        raise _invalid("archived_xml_package_mismatch")
    if elements != archived:
        raise _invalid("archived_xml_nodes_mismatch")
    if path.read_bytes() != content:
        raise _invalid("archived_xml_changed_during_read")
    return elements, hashlib.sha256(content).hexdigest()


async def archived_witness_observation(
    original: Observation,
    method: str,
    baseline: UIFile,
    backend=None,
) -> Observation:
    """Re-recognize the complete archive using only frozen baseline OCR hints.

    Empty/incomplete/tampered sources yield an ineligible, unverifiable witness
    with a concrete diagnostic; no alternate source or method is attempted.
    """
    started = time.time()
    refs = {"observation_id": original.observation_id}
    diagnostics = {
        "phase": "verification_witness",
        "capture_kind": "archived_witness",
        "origin_eligible": False,
        "verification_method": method,
        "source_observation_id": original.observation_id,
        "recognition_started_at": started,
        "ocr_complete": False,
        "resource_reads": {"T0": 0, "frame": 0, "T1": 0, "state": 0},
        "archive_reads": {"frame": 0, "xml": 0},
        "recognition": {"T0": 0, "T1": 0},
        "device_reads": {"dump": 0, "frame": 0, "state": 0},
        "timings_ms": {},
        "source_refs": refs,
    }
    elements = []
    try:
        if method not in {"T0", "T1"}:
            raise _invalid("archived_method_unsupported")
        check_frame = method == "T1" or original.screenshot_ref is not None
        if check_frame:
            refs["screenshot_ref"] = original.screenshot_ref
            diagnostics["archive_reads"]["frame"] += 1
            with timed("runtime.witness.archive_frame", measurements=diagnostics["timings_ms"]):
                refs["frame_sha256"] = await asyncio.to_thread(_frame_digest, original)
            diagnostics["frame_sha256"] = refs["frame_sha256"]
        try:
            if method == "T0":
                refs["xml_ref"] = original.xml_ref
                diagnostics["archive_reads"]["xml"] += 1
                diagnostics["recognition"]["T0"] += 1
                with timed("runtime.witness.parse_tree", measurements=diagnostics["timings_ms"]):
                    elements, refs["xml_sha256"] = await asyncio.to_thread(_tree, original)
                diagnostics["tree_complete"] = True
            else:
                if backend is None or getattr(backend, "enabled", True) is False:
                    raise _invalid("archived_ocr_unavailable")
                hints = sorted(set(ocr_hints(baseline)))
                reader = getattr(backend, "recognize_with_hints", None)
                args = (original.screenshot_ref, hints)
                if not callable(reader):
                    reader, args = backend.recognize, (original.screenshot_ref,)
                diagnostics["resource_reads"]["T1"] = 1
                diagnostics["recognition"]["T1"] = 1
                diagnostics["ocr_backend"] = type(backend).__qualname__
                with timed("runtime.witness.ocr", measurements=diagnostics["timings_ms"]):
                    elements = await asyncio.to_thread(reader, *args)
                if not isinstance(elements, list) or any(
                    not isinstance(element, UiElement) or element.source != "T1" for element in elements
                ):
                    raise _invalid("archived_ocr_result_invalid")
                threshold = getattr(backend, "min_confidence", 0.5)
                elements = [element for element in elements if element.confidence >= threshold]
                diagnostics["ocr_complete"] = True
                diagnostics["ocr_regions"] = []
        finally:
            if check_frame:
                diagnostics["archive_reads"]["frame"] += 1
                with timed("runtime.witness.archive_frame", measurements=diagnostics["timings_ms"]):
                    if await asyncio.to_thread(_frame_digest, original) != refs["frame_sha256"]:
                        raise _invalid("archived_frame_changed")
    except (AgentError, OSError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
        diagnostics["witness_error"] = (
            exc.details.get("reason", exc.code)
            if isinstance(exc, AgentError)
            else "archived_source_read_failed"
        )
        diagnostics["recognition_error"] = str(exc)
        diagnostics["ocr_complete"] = False
        diagnostics["tree_complete"] = False
        elements = []
    diagnostics["recognized_at"] = time.time()
    signature = layout_signature(elements)
    diagnostics["layout_signatures"] = {method: signature}
    return original.model_copy(
        update={
            "observation_id": "witness_" + uuid4().hex,
            "elements": elements,
            "page_id": None,
            "layout_signature": signature,
            "scroll_signature": None,
            "xml_ref": original.xml_ref if method == "T0" else None,
            "diagnostics": diagnostics,
        }
    )
