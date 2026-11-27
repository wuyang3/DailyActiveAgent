"""Lossless, detached observation display encoding; no device or storage access.

``compact_v1`` retains every element in its original order. Merge each element
over ``element_defaults`` to restore omitted fields; expand array bounds in
``left, top, right, bottom`` order. Defaults apply only to fields present on
every input element, so missing fields stay missing and explicit nulls survive.
Optional native fields use profitable, strictly typed defaults. Summary metadata is
folded only when a caller supplies an existing readable source for the view.
"""

from __future__ import annotations

import json
from collections import Counter
from copy import deepcopy
from math import isfinite
from typing import Any

from pydantic import ValidationError

from phone_agent.common.models import OCRSource

__all__ = ["compact_observation_view", "perception_summary", "summarize_observation_view"]

_ELEMENT_DEFAULTS = {
    "text": "",
    "resource_id": "",
    "content_desc": "",
    "clickable": False,
    "enabled": True,
    "focused": False,
    "scrollable": False,
}
_BOUND_KEYS = ("left", "top", "right", "bottom")
_OPTIONAL_DEFAULTS = {
    "checkable": (False, True, None),
    "checked": (False, True, None),
    "selected": (False, True, None),
    "visible": (False, True, None),
    "confidence": (1.0,),
}
_RESOURCE_NAMES = {"T0", "T1", "frame", "context", "state"}
_EVENT_FIELDS = {"phase", "tier", "resource", "reused", "purpose", "status"}
_DETECTION_FIELDS = {
    "app_id",
    "app_package",
    "expected_package",
    "package_match",
    "pages",
    "text_excerpt",
    "truncated",
    "observation_id",
    "screenshot_ref",
}
_PAGE_FIELDS = {
    "page_id",
    "priority",
    "two_distinct_nodes",
    "title_match",
    "matched",
    "keys",
    "interruption",
    "minimum_anchors",
}
_KEY_FIELDS = {"strategy", "value", "text_match", "region", "matched_node_indices"}
_PAGE_DIAGNOSTIC_FAILURES = ("error", "unknown_page", "ambiguous_page")
_NEAR_MATCH_LIMIT = 3


def perception_summary(diagnostics: dict[str, Any], sources: list[str]) -> dict[str, Any]:
    """Expose actual tier failures already recorded by Runtime; no new reads."""
    failures = {}
    for tier in ("T0", "T1"):
        error = diagnostics.get(tier + "_error")
        if not error:
            continue
        if isinstance(error, dict):
            entry = {key: error[key] for key in ("error", "message") if key in error}
            details = error.get("details")
            if isinstance(details, dict) and details.get("detail"):
                entry["detail"] = str(details["detail"])[:200]
            failures[tier] = entry
        else:
            failures[tier] = {"message": str(error)[:200]}
    return {
        "sources": sorted(set(sources)),
        "resource_reads": deepcopy(diagnostics.get("resource_reads", {})),
        "failures": failures,
    }


def compact_observation_view(view: dict[str, Any]) -> dict[str, Any]:
    """Return a reversible JSON view without changing or aliasing ``view``.

    Existing encodings/defaults and unfamiliar element containers pass through
    intact. Bounds with extra or missing keys remain dictionaries, preserving
    future geometry fields. No values, types, metadata or origins are inferred.
    """
    output = deepcopy(view)
    elements = output.get("elements")
    if (
        "encoding" in output
        or "element_defaults" in output
        or not isinstance(elements, list)
        or not all(isinstance(element, dict) for element in elements)
    ):
        return output

    # A caller may share a node with an opaque payload. Field encoding owns a
    # separate dictionary for each node so that those other paths stay intact.
    elements = [dict(element) for element in elements]
    output["elements"] = elements
    defaults = {
        key: value
        for key, value in _ELEMENT_DEFAULTS.items()
        if elements and all(key in element for element in elements)
    }
    if elements and all("source" in element for element in elements):
        sources = Counter(element["source"] for element in elements if isinstance(element["source"], str))
        if sources:
            defaults["source"] = sources.most_common(1)[0][0]

    for element in elements:
        for key, default in defaults.items():
            if type(element[key]) is type(default) and element[key] == default:
                del element[key]
        bounds = element.get("bounds")
        if isinstance(bounds, dict) and bounds.keys() == set(_BOUND_KEYS):
            element["bounds"] = [bounds[key] for key in _BOUND_KEYS]

    for key, candidates in _OPTIONAL_DEFAULTS.items():
        if not elements or not all(key in element for element in elements):
            continue
        best_gain, best_default = 0, None
        # Strict types preserve bool/int/float distinctions in the JSON input.
        # Entry/comma costs account for dictionaries becoming empty, as well as
        # the first entry in an otherwise empty defaults object.
        for default in candidates:
            entry_size = len(json.dumps({key: default}, separators=(",", ":"))) - 2
            gain = sum(
                entry_size + (len(element) > 1)
                for element in elements
                if type(element[key]) is type(default) and element[key] == default
            ) - (entry_size + bool(defaults))
            if gain > best_gain:
                best_gain, best_default = gain, default
        if best_gain > 0:
            defaults[key] = best_default
            for element in elements:
                if type(element[key]) is type(best_default) and element[key] == best_default:
                    del element[key]

    output["encoding"] = "compact_v1"
    output["element_defaults"] = defaults
    return output


def _number(value: Any) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def _known_input_stamp(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    return (
        (
            value.keys() == {"epoch", "seq"}
            or (
                value.keys() == {"epoch", "seq", "ready", "input_active"}
                and value["ready"] is True
                and value["input_active"] is False
            )
        )
        and isinstance(value.get("epoch"), str)
        and bool(value["epoch"])
        and type(value.get("seq")) is int
        and value["seq"] >= 0
    )


def _known_resource_detail(key: str, value: Any) -> bool:
    if key == "resource_reads":
        return (
            isinstance(value, dict)
            and value.keys() <= _RESOURCE_NAMES
            and all(type(count) is int and count >= 0 for count in value.values())
        )
    if key == "resource_events":
        return isinstance(value, list) and all(
            isinstance(event, dict)
            and event.keys() == _EVENT_FIELDS
            and event["status"] == "ok"
            and type(event["reused"]) is bool
            and all(isinstance(event[field], str) for field in _EVENT_FIELDS - {"reused"})
            for event in value
        )
    return False


def _known_capture_metadata(name: str, value: Any) -> bool:
    if not isinstance(value, dict) or not _number(value.get("captured_at")):
        return False
    if name == "window":
        return value.keys() == {"app_package", "window_current_focus", "captured_at"} and all(
            isinstance(value[key], str) and bool(value[key])
            for key in ("app_package", "window_current_focus")
        )
    evidence = value.get("diagnostics")
    return (
        value.keys() == {"keyboard_open", "captured_at", "diagnostics"}
        and type(value["keyboard_open"]) is bool
        and isinstance(evidence, dict)
        and evidence.keys()
        == {"keyboard_source", "keyboard_scope", "keyboard_input_method", "keyboard_read_at"}
        and evidence["keyboard_source"] == "dumpsys_input_method"
        and all(
            isinstance(evidence[key], str) and bool(evidence[key])
            for key in ("keyboard_scope", "keyboard_input_method")
        )
        and evidence["keyboard_read_at"] == value["captured_at"]
    )


def _fold_capture_metadata(details: dict[str, Any]) -> bool:
    """Fold successful internal snapshots, preserving unknown values and failure evidence."""
    context = details.get("context_read")
    if isinstance(context, dict):
        context = dict(context)
        details["context_read"] = context
    containers = [details, context] if isinstance(context, dict) else [details]
    known = {
        name: next(
            (
                container[name + "_metadata"]
                for container in containers
                if _known_capture_metadata(name, container.get(name + "_metadata"))
            ),
            None,
        )
        for name in ("window", "keyboard")
    }
    folded = False
    reuse = details.get("metadata_reuse")
    if (
        isinstance(reuse, dict)
        and reuse
        and reuse.keys() <= known.keys()
        and _known_input_stamp(details.get("input_stamp"))
        and all(
            known[name] is not None and value == {"captured_at": known[name]["captured_at"]}
            for name, value in reuse.items()
        )
    ):
        del details["metadata_reuse"]
        folded = True
    for container in containers:
        for name in known:
            failed = (
                container.get("window_focus_error")
                if name == "window"
                else container.get("keyboard_error") or container.get("keyboard")
            )
            if failed:
                continue
            key = name + "_metadata"
            value = container.get(key)
            if _known_capture_metadata(name, value):
                del container[key]
                folded = True
            stamp = name + "_read_at"
            if known[name] is not None and container.get(stamp) == known[name]["captured_at"]:
                del container[stamp]
                folded = True
    return folded


def _summarize_unmatched_pages(value: dict[str, Any]) -> dict[str, Any]:
    """Show partial anchor evidence from a successful, unidentified observation."""
    if (
        type(value.get("package_match")) is not bool
        or ("text_excerpt" in value and not isinstance(value["text_excerpt"], str))
        or ("truncated" in value and type(value["truncated"]) is not bool)
    ):
        return value
    near_matches = []
    for page in value["pages"]:
        if (
            page.get("matched") is not False
            or not isinstance(page.get("page_id"), str)
            or not page["page_id"]
            or type(page.get("two_distinct_nodes")) is not bool
            or type(page.get("title_match")) is not bool
            or ("priority" in page and type(page["priority"]) is not int)
            or ("interruption" in page and not isinstance(page["interruption"], str))
            or ("minimum_anchors" in page and type(page["minimum_anchors"]) is not int)
        ):
            return value
        matched_count = sum(bool(key["matched_node_indices"]) for key in page["keys"])
        if matched_count:
            near_matches.append(
                {
                    **{
                        key: page[key]
                        for key in (
                            "page_id",
                            "two_distinct_nodes",
                            "title_match",
                            "interruption",
                            "minimum_anchors",
                        )
                        if key in page
                    },
                    "matched_anchor_count": matched_count,
                    "anchor_count": len(page["keys"]),
                }
            )
    # A true title_match may mean no title is configured. Rank pages with
    # anchor evidence only, retaining diagnostic order for ties.
    near_matches.sort(
        key=lambda page: (page["two_distinct_nodes"], page["matched_anchor_count"], page["title_match"]),
        reverse=True,
    )
    return {
        **{key: item for key, item in value.items() if key not in {"pages", "text_excerpt", "truncated"}},
        "candidate_count": len(value["pages"]),
        "near_matches": near_matches[:_NEAR_MATCH_LIMIT],
    }


def _summarize_page_detail(value: Any, page_id: Any) -> Any:
    """Fold known traces, trusting Runtime's page and match results.

    Container allowlists protect unfamiliar details without re-running detection.
    Return a new projection only when a trace can be folded.
    """
    if (
        not isinstance(value, dict)
        or not value.keys() <= _DETECTION_FIELDS
        or not isinstance(value.get("pages"), list)
    ):
        return value
    if page_id is not None and (
        not isinstance(page_id, str) or not page_id or value.get("package_match") is not True
    ):
        return value
    for page in value["pages"]:
        if (
            not isinstance(page, dict)
            or not page.keys() <= _PAGE_FIELDS
            or not isinstance(page.get("keys"), list)
        ):
            return value
        for key in page["keys"]:
            if (
                not isinstance(key, dict)
                or key.keys() != _KEY_FIELDS
                or not all(isinstance(key[name], str) for name in ("strategy", "value", "text_match"))
                or not isinstance(key["matched_node_indices"], list)
                or not all(type(index) is int and index >= 0 for index in key["matched_node_indices"])
            ):
                return value
            region = key["region"]
            if region is not None and not (
                isinstance(region, dict)
                and region.keys() == set(_BOUND_KEYS)
                and all(_number(coordinate) for coordinate in region.values())
            ):
                return value
    if page_id is None:
        return _summarize_unmatched_pages(value)
    if not value["pages"] and not isinstance(value.get("text_excerpt"), str):
        return value
    projected = {
        **value,
        "pages": [{key: item for key, item in page.items() if key != "keys"} for page in value["pages"]],
    }
    if isinstance(value.get("text_excerpt"), str):
        del projected["text_excerpt"]
    return projected


def summarize_observation_view(view: dict[str, Any], *, result_ref: str | None = None) -> dict[str, Any]:
    """Return detached compact nodes and source-backed observation metadata.

    A matching existing ``get_observation`` reference authorizes projection.
    Otherwise ``result_ref`` must already address this observation in an archived
    result, including its JSON Pointer when nested; no reference is registered or
    resolved here. It is exposed once as ``diagnostic_ref`` when content is folded.
    Without either source, only reversible node encoding is applied.

    Only listed fields at the observation/perception/diagnostics boundary are
    considered. Unknown fields, malformed details, failures, business payloads
    and node contents survive; outer session ``input_state`` stays intact.
    Known internal OCR provenance is folded only with an original source ref.
    """
    output = compact_observation_view(view)
    observation_id, reference = output.get("observation_id"), output.get("observation_ref")
    has_observation_ref = (
        isinstance(observation_id, str)
        and bool(observation_id)
        and isinstance(reference, dict)
        and reference.get("tool") == "get_observation"
        and reference.get("observation_id") == observation_id
    )
    has_result_ref = isinstance(result_ref, str) and bool(result_ref.strip())
    if not has_observation_ref and not has_result_ref:
        return output

    folded = False
    elements = output.get("elements")
    if isinstance(elements, list):
        elements = list(elements)
        output["elements"] = elements
        for index, element in enumerate(elements):
            if not isinstance(element, dict) or "ocr_source" not in element:
                continue
            try:
                OCRSource.model_validate(element["ocr_source"])
            except (ValidationError, ValueError, TypeError):
                continue
            elements[index] = {key: value for key, value in element.items() if key != "ocr_source"}
            folded = True
    for key in (
        "captured_at",
        "xml_ref",
        "image_hash",
        "layout_signature",
        "scroll_signature",
        "input_stamp",
    ):
        if key not in output:
            continue
        value = output[key]
        known = (
            _number(value)
            if key == "captured_at"
            else _known_input_stamp(value)
            if key == "input_stamp"
            else value is None or isinstance(value, str)
        )
        if known:
            del output[key]
            folded = True

    for section in ("perception", "diagnostics"):
        details = output.get(section)
        if not isinstance(details, dict):
            continue
        details = dict(details)
        output[section] = details
        if section == "diagnostics":
            folded = _fold_capture_metadata(details) or folded
        for key in list(details):
            value = details[key]
            if key == "page_detection" and section == "diagnostics":
                if (
                    "page_id" in output
                    and output.get("status") in (None, "success")
                    and not any(details.get(name) or output.get(name) for name in _PAGE_DIAGNOSTIC_FAILURES)
                ):
                    projected = _summarize_page_detail(value, output["page_id"])
                    if projected is not value:
                        details[key] = projected
                        folded = True
                continue
            if (
                (section == "diagnostics" or key == "resource_reads") and _known_resource_detail(key, value)
            ) or (section == "diagnostics" and key == "input_stamp" and _known_input_stamp(value)):
                del details[key]
                folded = True
    if folded and not has_observation_ref and has_result_ref:
        output.setdefault("diagnostic_ref", result_ref)
    return output
