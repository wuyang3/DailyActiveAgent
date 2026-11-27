"""Shared literal/parameterized matching for locating and postconditions."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence

from phone_agent.common.errors import AgentError
from phone_agent.common.models import Locator, NormalizedRegion, Observation, Target, UiElement


def text_matches(value: str, pattern: str, mode: str = "exact") -> bool:
    return next(_text_spans(value, pattern, mode), None) is not None


def _text_spans(value: str, pattern: str, mode: str):
    """Use the same matching semantics for predicates and OCR occurrence IDs."""
    if mode == "exact":
        if value == pattern:
            yield (0, len(value))
        return
    if mode == "contains":
        start = value.find(pattern)
        while start >= 0:
            yield (start, start + len(pattern))
            start = value.find(pattern, start + 1)
        return
    if mode != "regex":
        raise AgentError("E_INVALID_TARGET", "Unsupported text matching mode", mode=mode)
    try:
        for match in re.finditer(pattern, value):
            yield match.span()
    except (re.error, OverflowError) as exc:
        raise AgentError("E_INVALID_TARGET", "Invalid target regular expression", reason=str(exc)) from exc


def _in_region(element: UiElement, region: NormalizedRegion, observation: Observation | None) -> bool:
    if observation is None:
        raise AgentError("E_INVALID_TARGET", "A normalized region requires observation dimensions")
    x, y = element.bounds.center
    return (
        region.left <= x / observation.screen_width < region.right
        and region.top <= y / observation.screen_height < region.bottom
    )


def locator_matches(
    element: UiElement,
    locator: Locator,
    *,
    ocr: bool = False,
    observation: Observation | None = None,
) -> bool:
    if locator.region is not None and not _in_region(element, locator.region, observation):
        return False
    if ocr and element.source != "T1":
        return False
    if element.source == "T1":
        return locator.strategy in {"text", "ocr"} and text_matches(
            element.text, locator.value, locator.text_match
        )
    if locator.strategy == "ocr":
        return False
    value = getattr(element, locator.strategy)
    if locator.strategy == "resource_id":
        return value == locator.value
    return text_matches(value, locator.value, locator.text_match)


def on_screen(element: UiElement, observation: Observation) -> bool:
    bounds = element.bounds
    x, y = bounds.center
    return (
        element.visible
        and all(math.isfinite(v) for v in (bounds.left, bounds.top, bounds.right, bounds.bottom))
        and bounds.right > bounds.left
        and bounds.bottom > bounds.top
        and 0 <= x < observation.screen_width
        and 0 <= y < observation.screen_height
    )


def _ocr_occurrences(element: UiElement, target: Target, locators, *, observation, ocr):
    source = element.ocr_source
    if element.source != "T1" or source is None:
        return set()
    patterns = (
        [(target.text, target.text_match)]
        if target.text is not None
        else [
            (locator.value, locator.text_match)
            for locator in locators
            if locator_matches(element, locator, ocr=ocr, observation=observation)
        ]
    )
    # Hints may normalize spaces. Offsets always address the original line's
    # characters, so repeated/overlapping words retain distinct identities.
    offsets = [0]
    for char in element.text:
        offsets.append(offsets[-1] + (not char.isspace()))
    if offsets[-1] != len(source.char_indices):
        return set()
    occurrences = set()
    for pattern, mode in patterns:
        for start, end in _text_spans(element.text, pattern, mode):
            indices = source.char_indices[offsets[start] : offsets[end]]
            if not indices:
                # Zero-width/whitespace matches do not identify visible glyphs.
                return set()
            occurrences.add((source.recognition_id, source.line_index, indices))
    return occurrences


def _distinct_ocr_occurrences(elements, target, locators, *, observation, ocr):
    """Choose precise representatives only for proven identical occurrences.

    A row with any uncovered occurrence remains a candidate. Independent OCR
    reads, rows, and legacy elements never merge through text or geometry.
    """
    selected = set()
    best = {}
    for index, element in enumerate(elements):
        occurrences = _ocr_occurrences(element, target, locators, observation=observation, ocr=ocr)
        if not occurrences:
            selected.add(index)
            continue
        source = element.ocr_source
        rank = (len(source.char_indices), not source.derived, -element.confidence, index)
        for occurrence in occurrences:
            if occurrence not in best or rank < best[occurrence][0]:
                best[occurrence] = (rank, index)
    selected.update(index for _, index in best.values())
    return [element for index, element in enumerate(elements) if index in selected]


def matching_elements(
    elements: Sequence[UiElement],
    target: Target,
    locators: Sequence[Locator],
    *,
    ocr: bool = False,
    require_enabled: bool = True,
    observation: Observation | None = None,
) -> list[UiElement]:
    """Locator alternatives form a union; text, when supplied, is a constraint.

    Index order is visual reading order, independent of XML serialization order.
    Parameterized text targets do not inherit a named element's locators.
    OCR line/hint duplicates share a recognition, original row and matched
    character range; retain the most precise representative of each occurrence.
    """
    if target.text is not None:
        text_matches("", target.text, target.text_match)  # Validate even an empty observation.
    if observation is None and (target.region is not None or any(locator.region for locator in locators)):
        raise AgentError("E_INVALID_TARGET", "A normalized region requires observation dimensions")
    found = []
    for element in elements:
        if not element.visible or (require_enabled and not element.enabled):
            continue
        if observation is not None and not on_screen(element, observation):
            continue
        if target.region is not None and not _in_region(element, target.region, observation):
            continue
        if target.element_id is not None and not any(
            locator_matches(element, locator, ocr=ocr, observation=observation) for locator in locators
        ):
            continue
        if target.text is not None:
            values = (element.text,) if ocr else (element.text, element.content_desc)
            if not any(text_matches(value, target.text, target.text_match) for value in values):
                continue
        elif target.element_id is None:
            continue
        found.append(element)
    return sorted(
        _distinct_ocr_occurrences(found, target, locators, observation=observation, ocr=ocr),
        key=lambda e: (
            e.bounds.top,
            e.bounds.left,
            e.bounds.bottom,
            e.bounds.right,
            e.resource_id,
            e.text,
            e.content_desc,
        ),
    )
