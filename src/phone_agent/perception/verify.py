"""Single-observation-pair semantic verification; no retries, waits or I/O."""

from __future__ import annotations

from typing import Literal

from phone_agent.common.errors import AgentError
from phone_agent.common.models import ActionRequest, ExpectedChange, Observation, Target, UiElement, UIFile
from phone_agent.perception.fingerprints import identify_page, matching_pages
from phone_agent.perception.matching import matching_elements, on_screen

Verification = Literal["confirmed", "suspected_noop", "unverifiable"]


def _visible(observation: Observation) -> list[UiElement]:
    return [element for element in observation.elements if on_screen(element, observation)]


def _scope_matches(target: Target, obs: Observation, ui: UIFile) -> bool:
    if target.app_id != ui.app_id:
        return False
    return target.page_id is None or identify_page(obs, ui) == target.page_id


def _field(target: Target, obs: Observation, ui: UIFile) -> list[UiElement] | None:
    if (
        target.app_id != ui.app_id
        or (target.element_id is None and not (target.text or "").strip())
        or target.coordinates is not None
    ):
        return None
    candidates = matching_pages(obs, ui)
    if (
        len(candidates) > 1
        and (candidates[0].interruption is not None) == (candidates[1].interruption is not None)
        and candidates[0].detection.priority == candidates[1].detection.priority
    ):
        return None
    # Legacy fixed-method/ROI fields retain their existing page binding.
    actual_page = identify_page(obs, ui) or obs.page_id
    if target.page_id and actual_page and target.page_id != actual_page:
        return None
    locators = []
    if target.element_id is not None:
        page_id = actual_page or target.page_id
        pages = [page for page in ui.pages if page.page_id == page_id]
        if len(pages) != 1:
            return None
        specs = [element for element in pages[0].elements if element.element_id == target.element_id]
        if len(specs) != 1:
            return None
        locators = specs[0].locators
        if not locators:
            return None
    try:
        matches = matching_elements(
            obs.elements,
            target,
            locators,
            require_enabled=False,
            observation=obs,
        )
    except AgentError:
        return None
    if target.index is not None:
        return matches[target.index : target.index + 1]
    return matches


def read_mismatched_text_field(
    expected: ExpectedChange, target: Target, before: Observation, after: Observation, ui: UIFile
) -> UiElement | None:
    """Return positive field evidence for an already evaluated mismatch."""
    if (
        expected.type not in {"text_equals", "text_present"}
        or not expected.has_field_target
        and expected.type == "text_present"
        or target.page_id is None
        or target.index is not None
        or before.page_id != target.page_id
        or after.page_id != target.page_id
        or not ui.app_package
        or before.app_package != ui.app_package
        or after.app_package != ui.app_package
    ):
        return None
    fields = _field(target, after, ui)
    if not fields or len(fields) != 1:
        return None
    field = fields[0]
    values = (field.text,) if expected.type == "text_equals" else (field.text, field.content_desc)
    if any(value.replace(target.text or "", "", 1).strip(" :：") for value in values):
        return field
    return None


def _phone_state(obs: Observation, *, geometry: bool) -> list[tuple]:
    # Focus and keyboard changes alone cannot establish the requested phone effect.
    return sorted(
        (
            e.text,
            e.resource_id,
            e.content_desc,
            e.enabled,
            e.scrollable,
            *((e.bounds.left, e.bounds.top, e.bounds.right, e.bounds.bottom) if geometry else ()),
        )
        for e in _visible(obs)
    )


def verify(
    expected: ExpectedChange,
    before: Observation,
    after: Observation,
    request: ActionRequest,
    ui: UIFile,
) -> Verification:
    """Check a postcondition once using phone semantics, including expected jumps.

    Runtime owns observation timing. Empty/foreign/ambiguous field evidence is
    unverifiable; readable evidence failing the requested predicate is suspected_noop.
    """
    if expected.type == "any_of":
        results = [verify(clause, before, after, request, ui) for clause in expected.alternatives]
        if "confirmed" in results:
            return "confirmed"
        return "suspected_noop" if all(result == "suspected_noop" for result in results) else "unverifiable"
    if request.target.app_id != ui.app_id:
        return "unverifiable"
    # Explicit package postconditions allow cross-app jumps without element evidence.
    if expected.type == "app_package":
        if not (expected.value or "").strip() or not (after.app_package or "").strip():
            return "unverifiable"
        return "confirmed" if after.app_package == expected.value else "suspected_noop"
    if ui.app_package and after.app_package and ui.app_package != after.app_package:
        return "unverifiable"
    if expected.type == "keyboard_state":
        if ui.app_package and before.app_package and ui.app_package != before.app_package:
            return "unverifiable"
        if expected.value not in {"open", "closed"}:
            return "unverifiable"
        if before.keyboard_open is None or after.keyboard_open is None:
            return "unverifiable"
        wanted = expected.value == "open"
        if before.keyboard_open == wanted:
            return "suspected_noop"
        return "confirmed" if after.keyboard_open == wanted else "suspected_noop"
    after_elements = _visible(after)
    if not any(e.text or e.resource_id or e.content_desc for e in after_elements):
        return "unverifiable"

    if expected.type == "number_delta":
        if ui.app_package and before.app_package and ui.app_package != before.app_package:
            return "unverifiable"
        if expected.target is None:
            return "unverifiable"
        before_fields = _field(expected.target, before, ui)
        after_fields = _field(expected.target, after, ui)
        if before_fields is None or after_fields is None or len(before_fields) != 1 or len(after_fields) != 1:
            return "unverifiable"
        texts = [before_fields[0].text, after_fields[0].text]
        if any(not text.isascii() or not text.isdigit() for text in texts):
            return "unverifiable"
        try:
            delta = int(texts[1]) - int(texts[0])
            wanted = int(expected.value)
        except (TypeError, ValueError):
            return "unverifiable"
        return "confirmed" if delta == wanted else "suspected_noop"

    if expected.type == "page_id":
        if not expected.value:
            return "unverifiable"
        actual = identify_page(after, ui)
        if actual is None:
            return "unverifiable"
        return "confirmed" if actual == expected.value else "suspected_noop"

    if expected.type == "text_present":
        if not expected.value:
            return "unverifiable"
        if expected.target is not None and not _scope_matches(expected.target, after, ui):
            return "unverifiable"
        if expected.has_field_target:
            fields = _field(expected.target, after, ui)
            if fields is None or len(fields) != 1:
                return "unverifiable"
        else:
            fields = after_elements
        present = any(expected.value in e.text or expected.value in e.content_desc for e in fields)
        return "confirmed" if present else "suspected_noop"

    if expected.type in {
        "element_present",
        "element_absent",
        "element_focused",
        "element_state",
        "text_equals",
    }:
        target = expected.target or request.target
        fields = _field(target, after, ui)
        if fields is None:
            return "unverifiable"
        if expected.type == "element_present":
            return "confirmed" if fields else "suspected_noop"
        if expected.type == "element_absent":
            return "suspected_noop" if fields else "confirmed"
        if expected.type == "element_focused":
            if len(fields) != 1 or fields[0].source != "T0":
                return "unverifiable"
            return "confirmed" if fields[0].focused else "suspected_noop"
        if expected.type == "element_state":
            if not _scope_matches(target, after, ui) or len(fields) != 1 or fields[0].source != "T0":
                return "unverifiable"
            field = fields[0]
            if expected.state == "checked" and field.checkable is True:
                actual = field.checked
            elif expected.state == "selected":
                actual = field.selected
            else:
                return "unverifiable"
            if actual is None or expected.value not in {"true", "false"}:
                return "unverifiable"
            return "confirmed" if actual == (expected.value == "true") else "suspected_noop"
        value = expected.value
        if value is None and request.action_type == "type_text":
            value = request.text
        if value is None or len(fields) != 1:
            return "unverifiable"
        return "confirmed" if fields[0].text == value else "suspected_noop"

    # Inspect the intended input field even for a generic change. Appending text
    # can retain existing content; clear_first establishes an exact final value.
    if request.action_type == "type_text":
        field_target = expected.target or request.target
        after_fields = _field(field_target, after, ui)
        if after_fields is None or len(after_fields) != 1 or request.text is None:
            return "unverifiable"
        if request.clear_first:
            return "confirmed" if after_fields[0].text == request.text else "suspected_noop"
        before_fields = _field(field_target, before, ui)
        if before_fields is None or len(before_fields) != 1:
            return "unverifiable"
        changed = after_fields[0].text != before_fields[0].text
        inserted = bool(request.text) and request.text in after_fields[0].text
        return "confirmed" if changed and inserted else "suspected_noop"
    if not _visible(before):
        return "unverifiable"
    before_page, after_page = identify_page(before, ui), identify_page(after, ui)
    if before_page and after_page and before_page != after_page:
        return "confirmed"
    # Opening an IME may resize the entire viewport. Require content changes then.
    geometry = before.keyboard_open == after.keyboard_open
    return (
        "confirmed"
        if _phone_state(before, geometry=geometry) != _phone_state(after, geometry=geometry)
        else ("suspected_noop")
    )
