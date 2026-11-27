"""Private, immutable OCR resources; public observations contain only their view."""

from dataclasses import dataclass

from phone_agent.common.locator_merge import resolve_t0_dump_mode, t0_read_allowed
from phone_agent.common.models import Observation, UiElement, UIFile


def ocr_hints(ui: UIFile) -> list[str]:
    """Collect literal hints in declaration order, retaining duplicates."""
    return [
        locator.value
        for page in ui.pages
        for locator in [
            *page.detection.key_elements,
            *[locator for element in page.elements for locator in element.locators],
        ]
        if locator.strategy in {"text", "ocr"} and locator.text_match != "regex"
    ]


def t0_resources_compatible(observation, override, page_id):
    diagnostics = observation.diagnostics
    attempted = diagnostics.get("t0_attempted") or any(e.source == "T0" for e in observation.elements)
    return not attempted or (
        diagnostics.get("t0_allowed", True) == t0_read_allowed(override, page_id)
        and diagnostics.get("t0_dump_mode", "normal") == resolve_t0_dump_mode(override, page_id)
    )


def ocr_binding(observation):
    diagnostics = observation.diagnostics
    scope = diagnostics.get("observation_scope", diagnostics.get("input_scope", {}))
    stamp = diagnostics.get("input_stamp") or {}
    return (
        tuple(scope.get(key) for key in ("session_id", "device_id", "app_id", "trial_id")),
        observation.device_generation,
        observation.screen_width,
        observation.screen_height,
        observation.orientation,
        observation.app_package,
        observation.keyboard_open,
        diagnostics.get("frame_sha256"),
        observation.image_hash,
        (stamp.get("epoch"), stamp.get("seq")),
    )


@dataclass(frozen=True)
class OCRResources:
    source_id: str
    screenshot_ref: str
    binding: tuple
    parameters: tuple
    full: tuple[UiElement, ...] | None
    crops: tuple[tuple[tuple, tuple[UiElement, ...]], ...]

    def matches(self, observation: Observation):
        if self.binding != ocr_binding(observation):
            return False
        if self.screenshot_ref == observation.screenshot_ref:
            return True
        reuse = observation.diagnostics.get("observation_reuse", {})
        return bool(
            reuse.get("method") == "exact_rgb_sha256"
            and reuse.get("from_observation_id") == self.source_id
            and observation.diagnostics.get("frame_sha256")
        )


def foreign_verification_package(observation, expected_package):
    package = observation.app_package
    if not package or not expected_package or package == expected_package:
        return None
    diagnostics = observation.diagnostics
    if diagnostics.get("app_package_source") == "dumpsys_window_mCurrentFocus":
        return package
    context = diagnostics.get("context_read", diagnostics)
    if (
        diagnostics.get("app_package_source") == "xml"
        and context.get("focus_package") == package
        and context.get("tree_package") == package
        and not context.get("context_unavailable_reason")
    ):
        return package
    return None
