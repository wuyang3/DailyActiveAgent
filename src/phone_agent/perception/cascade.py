"""Read-only T0/T1/T4 locating over an immutable runtime observation."""

from __future__ import annotations

import math

from phone_agent.common.errors import AgentError
from phone_agent.common.models import EffectiveLocators, LocatorConditions, Observation, Target
from phone_agent.perception.matching import locator_matches, matching_elements
from phone_agent.perception.ocr import OCRBackend


def condition_mismatches(conditions: LocatorConditions, observation: Observation) -> list[str]:
    """Compare only the declared guard's evidence, failing closed on missing data."""
    pairs = {
        "page_id": (conditions.page_id, observation.page_id),
        "page_fingerprint": (conditions.page_fingerprint, observation.diagnostics.get("page_fingerprint")),
        "screen_width": (conditions.screen_width, observation.screen_width),
        "screen_height": (conditions.screen_height, observation.screen_height),
        "orientation": (conditions.orientation, observation.orientation),
        "scroll_position": (conditions.scroll_position, observation.scroll_signature),
        "keyboard_open": (conditions.keyboard_open, observation.keyboard_open),
        "layout_signature": (conditions.layout_signature, observation.layout_signature),
    }
    if conditions.guard == "image":
        del pairs["scroll_position"], pairs["layout_signature"]
    elif conditions.guard == "structure":
        source = conditions.signature_source
        layouts = observation.diagnostics.get("layout_signatures", {})
        scrolls = observation.diagnostics.get("scroll_signatures", {})
        pairs["layout_signature"] = (
            conditions.layout_signature,
            layouts.get(source) if isinstance(layouts, dict) and source in {"T0", "T1"} else None,
        )
        pairs["scroll_position"] = (
            conditions.scroll_position,
            scrolls.get(source) if isinstance(scrolls, dict) and source in {"T0", "T1"} else None,
        )
    mismatches = [
        key
        for key, (cached, current) in pairs.items()
        if cached is None or current is None or cached == "" or current == "" or cached != current
    ]
    if conditions.guard == "image":
        digests = observation.diagnostics.get("image_guard_digests")
        guards = conditions.image_guards
        if (
            not guards
            or not isinstance(digests, list)
            or len(digests) != len(guards)
            or any(current != guard.sha256 for current, guard in zip(digests, guards))
        ):
            mismatches.append("image_guards")
    elif conditions.guard not in {"legacy", "structure"}:
        mismatches.append("guard")
    return mismatches


def _empty_ocr_detail(observation: Observation) -> dict:
    """Explain only supplied OCR facts; Runtime owns resource preparation."""
    facts = observation.diagnostics
    attempts = facts.get("ocr_attempts", [])
    attempts = (
        [attempt for attempt in attempts if isinstance(attempt, dict)] if isinstance(attempts, list) else []
    )
    last = attempts[-1] if attempts else {}
    attempt = {"status": last["status"]} if isinstance(last.get("status"), str) else {}
    region = last.get("region")
    if "region" in last and region is None:
        attempt["region"] = None
    elif (
        isinstance(region, (list, tuple))
        and len(region) == 4
        and all(type(value) in (int, float) and math.isfinite(value) for value in region)
    ):
        attempt["region"] = list(region)
    for key in ("raw_count", "retained_count"):
        value = last.get(key)
        if type(value) is int and value >= 0:
            attempt[key] = value
    detail = {"status": "not_prepared", "observation_id": observation.observation_id}
    if attempts:
        detail["last_attempt"] = attempt
    error = next(
        (facts[key] for key in ("T1_error", "T1", "verification_ocr_error") if facts.get(key)),
        last.get("error"),
    )
    if isinstance(error, dict):
        error = {key: error[key] for key in ("error", "code", "message", "reason") if error.get(key)}
    if error or last.get("status") == "error":
        code = error.get("error", error.get("code")) if isinstance(error, dict) else None
        detail["status"] = (
            "backend_unavailable" if code == "E_OCR_DEPENDENCY_UNAVAILABLE" else "backend_failed"
        )
        if error:
            detail["error"] = error
    elif last.get("status") == "ok":
        raw, retained = attempt.get("raw_count"), attempt.get("retained_count")
        if raw == 0 and retained in (None, 0):
            detail["status"] = "no_text"
        elif raw is not None and raw > 0 and retained == 0 and attempt.get("region") is not None:
            # Scene applies confidence filtering to ROI candidates. Full-frame
            # retained_count also excludes crop-owned geometry, so cannot prove it.
            detail["status"] = "confidence_filtered_empty"
        else:
            detail["status"] = "no_prepared_data"
    else:
        events = facts.get("resource_events") or []
        events = [event for event in events if isinstance(event, dict) and event.get("resource") == "T1"]
        if events and events[-1].get("status") == "unavailable":
            detail["status"] = "unavailable"
        elif facts.get("t1_attempted") is True or facts.get("ocr_complete") is True:
            detail["status"] = "no_prepared_data"
    return detail


class Cascade:
    """Match only the resources already prepared in the supplied observation.

    Runtime owns page correction, per-session handoff budgets and action validation.
    Its corrected page fingerprint is passed in observation.diagnostics.
    """

    def __init__(self, ocr_backend: OCRBackend | None = None):
        self.ocr_backend = ocr_backend

    def locate(
        self,
        target: Target,
        resolved: EffectiveLocators,
        observation: Observation,
    ) -> dict:
        diagnostics: list[dict] = []
        tried: list[str] = []
        t4_state = "not_tried"
        origin = {
            "observation_id": observation.observation_id,
            "device_generation": observation.device_generation,
        }

        def result(status: str, **values) -> dict:
            return {
                "status": status,
                "origin": origin,
                "tiers_tried": list(tried),
                "t4_state": t4_state,
                "diagnostics": list(diagnostics),
                **values,
            }

        def error(code: str, message: str, **details) -> dict:
            return result("error", error=code, message=message, details=details)

        if (
            not resolved.order
            or len(set(resolved.order)) != len(resolved.order)
            or any(layer not in {"T0", "T1", "T4"} for layer in resolved.order)
        ):
            return error("E_INVALID_POLICY", "A locator policy must contain unique T0/T1/T4 tiers")
        if target.element_id is None and not target.text:
            return error("E_INVALID_TARGET", "Locating requires an element_id or nonempty text")
        if target.page_id and observation.page_id and target.page_id != observation.page_id:
            return error(
                "E_PAGE_ID_MISMATCH",
                "Resolve locators again for the observed page before locating",
                requested_page_id=target.page_id,
                observed_page_id=observation.page_id,
            )
        for layer in resolved.order:
            tried.append(layer)
            if layer == "T4":
                cached = resolved.coordinate_fallback
                if target.relative_offset is not None:
                    reason = "relative_target_requires_structural_anchor"
                elif target.element_id is None:
                    reason = "parameterized_target"
                elif cached is None:
                    reason = "missing_coordinate"
                elif cached.stale or not cached.verified_at.strip():
                    reason = "stale_or_unverified"
                elif not target.page_id or target.page_id != cached.conditions.page_id:
                    reason = "target_page_mismatch"
                else:
                    mismatches = condition_mismatches(cached.conditions, observation)
                    if mismatches:
                        t4_state = "unavailable"
                        diagnostics.append(
                            {"layer": "T4", "reason": "conditions_mismatch", "fields": mismatches}
                        )
                        continue
                    if not (
                        math.isfinite(cached.x)
                        and math.isfinite(cached.y)
                        and 0 <= cached.x < observation.screen_width
                        and 0 <= cached.y < observation.screen_height
                    ):
                        reason = "coordinate_out_of_bounds"
                    else:
                        return result("located", coordinates=[cached.x, cached.y], element=None, layer="T4")
                t4_state = "unavailable"
                diagnostics.append({"layer": "T4", "reason": reason})
                continue

            if layer == "T0":
                elements = [e for e in observation.elements if e.source == "T0"]
                if not elements:
                    diagnostics.append({"layer": "T0", "reason": "empty_tree"})
            else:
                elements = [e for e in observation.elements if e.source == "T1"]
                if not elements:
                    diagnostics.append(
                        {
                            "layer": "T1",
                            "reason": "prepared_elements_unavailable",
                            "detail": _empty_ocr_detail(observation),
                        }
                    )
                    continue
            try:
                candidates = matching_elements(
                    elements,
                    target,
                    resolved.structural,
                    ocr=layer == "T1",
                    observation=observation,
                )
            except AgentError as exc:
                return error(exc.code, str(exc), **exc.details)
            if not candidates:
                diagnostics.append({"layer": layer, "reason": "target_missing"})
                continue
            if target.index is None and len(candidates) > 1:
                return error(
                    "E_AMBIGUOUS_TARGET",
                    "Multiple targets require an explicit zero-based index",
                    layer=layer,
                    candidates=[element.model_dump(mode="json") for element in candidates],
                )
            index = target.index if target.index is not None else 0
            if index >= len(candidates):
                return error(
                    "E_TARGET_INDEX_OUT_OF_RANGE",
                    "Target index exceeds visible candidate count",
                    index=index,
                    count=len(candidates),
                    layer=layer,
                )
            element = candidates[index]
            matched_locator = next(
                (
                    locator
                    for locator in resolved.structural
                    if target.element_id is not None
                    and locator_matches(element, locator, ocr=layer == "T1", observation=observation)
                ),
                None,
            )
            offset = matched_locator.relative_offset if matched_locator is not None else None
            if offset is None:
                offset = target.relative_offset
            if offset is not None:
                dx, dy = offset
                bounds = element.bounds
                x, y = bounds.center
                point = [x + dx * (bounds.right - bounds.left), y + dy * (bounds.bottom - bounds.top)]
                if not (
                    0 <= point[0] < observation.screen_width and 0 <= point[1] < observation.screen_height
                ):
                    return error("E_INVALID_TARGET", "Relative anchor point is outside the observed screen")
                return result(
                    "located",
                    coordinates=point,
                    element=None,
                    anchor_element=element.model_dump(mode="json"),
                    matched_locator=matched_locator.model_dump(mode="json") if matched_locator else None,
                    layer=layer,
                )
            return result("located", coordinates=list(element.bounds.center), element=element, layer=layer)
        return result("needs_agent_vision", screenshot_ref=observation.screenshot_ref)
