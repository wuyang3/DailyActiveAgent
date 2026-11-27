"""Parse Android hierarchy dumps into values; no device access happens here."""

from __future__ import annotations

import re
from xml.etree import ElementTree as ET

from phone_agent.common.errors import AgentError
from phone_agent.common.models import Rect, UiElement

_BOUNDS = re.compile(r"\[\s*(-?\d+)\s*,\s*(-?\d+)\s*\]\[\s*(-?\d+)\s*,\s*(-?\d+)\s*\]")


def _root(xml: str) -> ET.Element | None:
    if not xml.strip():
        return None
    try:
        return ET.fromstring(xml)
    except ET.ParseError as exc:
        raise AgentError("E_INVALID_HIERARCHY", "Invalid hierarchy XML", reason=str(exc)) from exc


def extract_package(xml: str) -> str | None:
    """Prefer the root package, then the first nonempty descendant package."""
    return _package(_root(xml))


def _package(root: ET.Element | None) -> str | None:
    if root is not None:
        for node in root.iter():
            package = node.get("package", "").strip()
            if package:
                return package
    return None


package_from_hierarchy = extract_package


def _optional_bool(node: ET.Element, attribute: str) -> bool | None:
    value = node.get(attribute, "").strip().lower()
    return {"true": True, "false": False}.get(value)


def parse_hierarchy(xml: str) -> list[UiElement]:
    """Read standard uiautomator XML, keeping DOM order and inherited visibility.

    Bounds-less containers are traversed; malformed individual bounds are skipped.
    A malformed document raises E_INVALID_HIERARCHY for the collector to record.
    """
    return _elements(_root(xml))


def parse_hierarchy_with_package(xml: str) -> tuple[list[UiElement], str | None]:
    """Parse one XML document for both native elements and the preferred package."""
    root = _root(xml)
    return _elements(root), _package(root)


def _elements(root: ET.Element | None) -> list[UiElement]:
    if root is None:
        return []
    elements: list[UiElement] = []
    stack = [(root, True, True)]
    while stack:
        node, parent_visible, parent_enabled = stack.pop()
        visible = parent_visible and all(
            node.get(key, "true").lower() != "false" for key in ("visible", "visible-to-user", "displayed")
        )
        enabled = parent_enabled and node.get("enabled", "true").lower() != "false"
        stack.extend((child, visible, enabled) for child in reversed(list(node)))
        match = _BOUNDS.fullmatch(node.get("bounds", "").strip())
        if match is None:
            continue
        left, top, right, bottom = map(int, match.groups())
        if right < left or bottom < top:
            continue
        elements.append(
            UiElement(
                text=node.get("text", ""),
                resource_id=node.get("resource-id", ""),
                content_desc=node.get("content-desc", ""),
                bounds=Rect(left=left, top=top, right=right, bottom=bottom),
                clickable=node.get("clickable", "false").lower() == "true",
                enabled=enabled,
                visible=visible and right > left and bottom > top,
                focused=node.get("focused", "false").lower() == "true",
                scrollable=node.get("scrollable", "false").lower() == "true",
                checkable=_optional_bool(node, "checkable"),
                checked=_optional_bool(node, "checked"),
                selected=_optional_bool(node, "selected"),
            )
        )
    return elements
