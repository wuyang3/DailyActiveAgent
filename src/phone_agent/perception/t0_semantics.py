"""Relevant native page and target features from already acquired observations."""

from phone_agent.common.models import Observation, Target, UIFile
from phone_agent.perception.fingerprints import identify_page, page_fingerprint
from phone_agent.perception.matching import locator_matches, matching_elements


def native_view(observation: Observation) -> Observation:
    return observation.model_copy(update={"elements": [e for e in observation.elements if e.source == "T0"]})


def _covers(element, point):
    b = element.bounds
    return b.left <= point[0] < b.right and b.top <= point[1] < b.bottom


def _relative_bounds(element, point):
    b = element.bounds
    return b.left - point[0], b.top - point[1], b.right - point[0], b.bottom - point[1]


def evaluate_t0_target(before: Observation, current: Observation, ui: UIFile, target: Target, locators):
    """Return evidence and current native target, without reading any resource."""
    proof = {
        "method": "t0_core_fields",
        "matched": False,
        "from": before.observation_id,
        "to": current.observation_id,
        "before_signature": before.layout_signature,
        "current_signature": current.layout_signature,
    }

    def failed(reason):
        return {**proof, "reason": reason}, None

    if (
        target.coordinates is not None
        or target.index is not None
        or target.relative_offset is not None
        or not (target.element_id or target.text)
        or not target.page_id
    ):
        return failed("semantic_target_required")
    context = (
        "screen_width",
        "screen_height",
        "orientation",
        "app_package",
        "page_id",
        "keyboard_open",
        "device_generation",
    )
    if (
        target.app_id != ui.app_id
        or not ui.app_package
        or before.app_package != ui.app_package
        or before.page_id != target.page_id
        or before.keyboard_open is None
        or any(getattr(before, k) != getattr(current, k) for k in context)
    ):
        return failed("context_mismatch")
    old, new = native_view(before), native_view(current)
    for observation in (old, new):
        d = observation.diagnostics
        error = d.get("T0")
        if (
            isinstance(error, str)
            and error in {"skipped_for_frame_probe", "skipped_by_policy"}
            and d.get("t0_attempted") is True
        ):
            error = None
        if (
            not observation.elements
            or d.get("t0_allowed") is False
            or d.get("tree_complete") is False
            or d.get("T0_error")
            or error
        ):
            return failed("native_evidence_unavailable")
        if identify_page(observation, ui) != target.page_id:
            return failed("native_page_features_unconfirmed")
    page = next(p for p in ui.pages if p.page_id == target.page_id)
    proof["page_fingerprint"] = page_fingerprint(page)
    matches = [
        matching_elements(o.elements, target, locators, ocr=False, require_enabled=True, observation=o)
        for o in (old, new)
    ]
    if any(len(nodes) != 1 for nodes in matches):
        return failed("target_missing_disabled_or_ambiguous")
    left, right = matches[0][0], matches[1][0]
    if target.element_id is not None:
        for node, observation in ((left, old), (right, new)):
            locator = next(
                (item for item in locators if locator_matches(node, item, observation=observation)), None
            )
            if locator is not None and locator.relative_offset is not None:
                return failed("semantic_target_required")
    identity = ("text", "resource_id", "content_desc", "clickable", "scrollable")
    if any(getattr(left, k) != getattr(right, k) for k in identity):
        return failed("target_identity_changed")
    # A newly overlapping interactive node is relevant to this target. Existing
    # ancestors may remain fixed or move together with the target.
    for node in new.elements:
        if node is right or not (
            node.visible and node.enabled and node.clickable and _covers(node, right.bounds.center)
        ):
            continue
        if not any(
            old_node is not left
            and old_node.visible
            and old_node.enabled
            and _covers(old_node, left.bounds.center)
            and all(getattr(old_node, k) == getattr(node, k) for k in identity)
            and (
                old_node.bounds == node.bounds
                or _relative_bounds(old_node, left.bounds.center)
                == _relative_bounds(node, right.bounds.center)
            )
            for old_node in old.elements
        ):
            return failed("new_interactive_node_overlaps_target")
    proof.update(
        matched=True,
        reason="core_target_matches",
        before_target=left.model_dump(mode="json"),
        current_target=right.model_dump(mode="json"),
    )
    return proof, right
