"""Deterministic layout digests and conservative page recognition."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property

from phone_agent.common.models import Locator, Observation, Page, UiElement, UIFile
from phone_agent.perception.matching import locator_matches, on_screen


def _digest(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(data.encode("utf-8")).hexdigest()


def layout_signature(elements: Iterable[UiElement]) -> str:
    """Hash positions, text and visible/focus/scroll state, ignoring DOM order.

    Confidence is excluded: OCR score fluctuations do not change phone layout.
    The Observation's keyboard and scroll signatures remain separate conditions.
    """
    records = [
        (
            e.text,
            e.resource_id,
            e.content_desc,
            e.bounds.left,
            e.bounds.top,
            e.bounds.right,
            e.bounds.bottom,
            e.clickable,
            e.enabled,
            e.visible,
            e.focused,
            e.scrollable,
        )
        for e in elements
    ]
    return _digest(sorted(records))


def page_fingerprint(page: Page) -> str:
    """Preserve default hashes; bind explicit interruption and anchor semantics."""
    keys = page.detection.key_elements
    if all(key.text_match == "exact" and (key.region is None or key.strategy == "ocr") for key in keys):
        fingerprint = _digest(sorted({(key.strategy, key.value) for key in keys}))
    else:
        identities = {_key_identity(key) for key in keys}
        fingerprint = _digest({"version": 2, "keys": sorted(identities, key=repr)})
    if page.detection.minimum_anchors == 2 and page.interruption is None:
        return fingerprint
    return _digest(
        {
            "version": 3,
            "base_fingerprint": fingerprint,
            "minimum_anchors": page.detection.minimum_anchors,
            "interruption": page.interruption,
        }
    )


def _key_identity(key):
    region = key.region
    return (
        key.strategy,
        key.value,
        key.text_match,
        (region.left, region.top, region.right, region.bottom) if region is not None else None,
    )


def _key_matches(page, elements, observation):
    keys = {_key_identity(key): key for key in page.detection.key_elements}.values()
    return [
        (
            key,
            {
                i
                for i, element in enumerate(elements)
                if locator_matches(element, key, observation=observation)
            },
        )
        for key in keys
    ]


def _same_anchor(first: UiElement, second: UiElement) -> bool:
    """Cross-source reads of the exact same bbox provide one physical anchor.

    Within one source, semantic fields distinguish nodes sharing a bbox. Across
    sources, OCR cannot supply native IDs or necessarily the same text field.
    """
    return first.bounds == second.bounds and (
        first.source != second.source
        or (first.text, first.resource_id, first.content_desc)
        == (second.text, second.resource_id, second.content_desc)
    )


def _distinct_pair(matches, elements: list[UiElement]):
    return any(
        not _same_anchor(elements[left], elements[right])
        for index, (_, first) in enumerate(matches)
        for _, second in matches[index + 1 :]
        for left in first
        for right in second
    )


def _title_matches(pattern: str | None, elements: list[UiElement]) -> bool:
    if pattern is None:
        return True
    texts = [value for e in elements for value in (e.text, e.content_desc) if value]
    # Literal and shell-style wildcard titles are supported, as are regex titles.
    for text in texts:
        if text == pattern or fnmatch.fnmatchcase(text, pattern):
            return True
    try:
        compiled = re.compile(pattern)
    except re.error:
        return False
    return any(compiled.fullmatch(text) is not None for text in texts)


@dataclass(frozen=True)
class _PageMatch:
    page: Page
    keys: list[tuple[Locator, set[int]]]
    two_distinct_nodes: bool
    title_match: bool

    @property
    def matched(self) -> bool:
        anchors_match = (
            any(indices for _, indices in self.keys)
            if self.page.detection.minimum_anchors == 1
            else self.two_distinct_nodes
        )
        return anchors_match and self.title_match


class PageRecognition:
    """One recognition call shares anchor results across selection and diagnostics.

    Keep this object local to the call: observations and trial knowledge can change
    between calls. It never collects device data or trusts observation.page_id.
    """

    def __init__(self, observation: Observation, ui: UIFile):
        self.observation = observation
        self.ui = ui
        self.package_match = not (
            ui.app_package and observation.app_package and ui.app_package != observation.app_package
        )

    @cached_property
    def elements(self) -> list[UiElement]:
        return [e for e in self.observation.elements if on_screen(e, self.observation)]

    @cached_property
    def _evaluations(self) -> list[_PageMatch]:
        evaluations = []
        for page in self.ui.pages:
            keys = _key_matches(page, self.elements, self.observation)
            evaluations.append(
                _PageMatch(
                    page,
                    keys,
                    _distinct_pair(keys, self.elements),
                    _title_matches(page.detection.title_pattern, self.elements),
                )
            )
        return evaluations

    @cached_property
    def matches(self) -> list[Page]:
        """Return interruptions first, then priority/id within each class."""
        if not self.package_match:
            return []
        return sorted(
            (item.page for item in self._evaluations if item.matched),
            key=lambda page: (page.interruption is None, -page.detection.priority, page.page_id),
        )

    @property
    def page_id(self) -> str | None:
        if not self.matches:
            return None
        first = self.matches[0]
        winners = [
            page
            for page in self.matches
            if (page.interruption is not None) == (first.interruption is not None)
            and page.detection.priority == first.detection.priority
        ]
        return first.page_id if len(winners) == 1 else None

    def explain(self, *, max_text_chars: int = 400) -> dict:
        pages = []
        for item in sorted(self._evaluations, key=lambda e: (-e.page.detection.priority, e.page.page_id)):
            page = item.page
            pages.append(
                {
                    "page_id": page.page_id,
                    "priority": page.detection.priority,
                    "two_distinct_nodes": item.two_distinct_nodes,
                    "title_match": item.title_match,
                    "matched": self.package_match and item.matched,
                    **(
                        {
                            "interruption": page.interruption,
                            "minimum_anchors": page.detection.minimum_anchors,
                        }
                        if page.interruption is not None
                        else {}
                    ),
                    "keys": [
                        {
                            "strategy": key.strategy,
                            "value": key.value,
                            "text_match": key.text_match,
                            "region": key.region.model_dump(mode="json") if key.region else None,
                            "matched_node_indices": sorted(indices),
                        }
                        for key, indices in item.keys
                    ],
                }
            )
        text = "\n".join(
            dict.fromkeys(e.text or e.content_desc for e in self.elements if e.text or e.content_desc)
        )
        return {
            "app_id": self.ui.app_id,
            "app_package": self.observation.app_package,
            "expected_package": self.ui.app_package,
            "package_match": self.package_match,
            "pages": pages,
            "text_excerpt": text[:max_text_chars],
            "truncated": len(text) > max_text_chars,
            "observation_id": self.observation.observation_id,
            "screenshot_ref": self.observation.screenshot_ref,
        }


def explain_page_detection(obs: Observation, ui: UIFile, *, max_text_chars: int = 400) -> dict:
    """Explain already collected nodes. This function performs no collection."""
    return PageRecognition(obs, ui).explain(max_text_chars=max_text_chars)


def matching_pages(obs: Observation, ui: UIFile) -> list[Page]:
    return PageRecognition(obs, ui).matches


def matching_interruptions(obs: Observation, ui: UIFile) -> list[Page]:
    """Match explicit interruption templates using only already collected nodes."""
    templates = [page for page in ui.pages if page.interruption is not None]
    return matching_pages(obs, ui.model_copy(update={"pages": templates})) if templates else []


def identify_page(obs: Observation, ui: UIFile) -> str | None:
    """Require configured anchors, a matching title, and a unique top class/priority.

    An unknown package may use the session's UI library. A known foreign package
    cannot identify a page in that library. This function never trusts obs.page_id.
    """
    return PageRecognition(obs, ui).page_id
