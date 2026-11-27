"""Narrow Back freshness guard over two archived PNGs; no device or OCR I/O."""

from __future__ import annotations

import hashlib
import math

from PIL import Image, ImageChops, ImageDraw

from phone_agent.common.models import NormalizedRegion, Observation, Page, UiElement
from phone_agent.perception.fingerprints import _title_matches
from phone_agent.perception.image_guards import _node_region, _uniform
from phone_agent.perception.matching import locator_matches
from phone_agent.perception.scene_semantics import evaluate_scene_semantics


def _overlaps(first: NormalizedRegion, second: NormalizedRegion) -> bool:
    return (
        first.left < second.right
        and second.left < first.right
        and first.top < second.bottom
        and second.top < first.bottom
    )


def _anchors(observation: Observation, page: Page, images: list[Image.Image]) -> dict:
    """Bind observed nodes to corresponding patches in both frames, without OCR."""
    regions = page.back_guard.ignored_regions
    candidates: list[tuple[UiElement, NormalizedRegion]] = []
    for element in observation.elements:
        region = _node_region(element, observation)
        if region is None or any(_overlaps(region, ignored) for ignored in regions):
            continue
        # Crop the original bbox inwards: a normalized float roundtrip can
        # otherwise include a neighbouring row in an actually uniform anchor.
        bounds = element.bounds
        left, top = math.ceil(bounds.left), math.ceil(bounds.top)
        right, bottom = math.floor(bounds.right), math.floor(bounds.bottom)
        if (
            left < right
            and top < bottom
            and all(not _uniform(image.crop((left, top, right, bottom))) for image in images)
        ):
            candidates.append((element, region))
    # Locator aliases and T0/T1 copies cannot manufacture independent anchors.
    keys = {key.model_dump_json(): key for key in page.detection.key_elements}.values()
    matches = [
        [region for element, region in candidates if locator_matches(element, key, observation=observation)]
        for key in keys
    ]
    pair = next(
        (
            [first, second]
            for index, first_matches in enumerate(matches)
            for second_matches in matches[index + 1 :]
            for first in first_matches
            for second in second_matches
            if not _overlaps(first, second)
        ),
        [],
    )
    title_matched = _title_matches(page.detection.title_pattern, [e for e, _ in candidates])
    return {
        "matched": bool(pair) and title_matched,
        "key_regions": [region.model_dump(mode="json") for region in pair],
        "title_matched": title_matched,
        "eligible_nodes": len(candidates),
        "observation_id": observation.observation_id,
        "patch_frames": ["before", "current"],
    }


def evaluate_back_guard(before: Observation, current: Observation, page: Page) -> dict:
    """Return stable matched/reason diagnostics, never an Observation for reuse.

    The explicit portrait profile binds mask geometry. Only existing observed
    before nodes establish identity in both PNGs; current may be a pixel-only
    frame. Every unmasked RGB byte must remain identical.
    Runtime owns action eligibility, focus identity and postcondition gating.
    """
    guard = page.back_guard
    result = {
        "matched": False,
        "reason": "back_guard_not_configured",
        "ignored_regions": []
        if guard is None
        else [r.model_dump(mode="json") for r in guard.ignored_regions],
    }
    if guard is None:
        return result
    result["profile"] = {
        "screen_width": guard.screen_width,
        "screen_height": guard.screen_height,
        "orientation": guard.orientation,
    }
    mismatches = []
    for name in ("screen_width", "screen_height", "orientation"):
        if getattr(before, name) != getattr(guard, name) or getattr(current, name) != getattr(guard, name):
            mismatches.append(name)
    if before.page_id != page.page_id or current.page_id not in {None, page.page_id}:
        mismatches.append("page_id")
    if not before.app_package or before.app_package != current.app_package:
        mismatches.append("app_package")
    if before.keyboard_open is None or before.keyboard_open != current.keyboard_open:
        mismatches.append("keyboard_open")
    if before.device_generation != current.device_generation:
        mismatches.append("device_generation")
    if mismatches:
        return {**result, "reason": "context_mismatch", "mismatches": mismatches}

    images = []
    for name, observation in (("before", before), ("current", current)):
        if not observation.screenshot_ref:
            return {**result, "reason": "screenshot_unavailable", "frame": name}
        try:
            with Image.open(observation.screenshot_ref) as source:
                if source.format != "PNG":
                    return {**result, "reason": "screenshot_not_png", "frame": name}
                if source.size != (observation.screen_width, observation.screen_height):
                    return {
                        **result,
                        "reason": "image_size_mismatch",
                        "frame": name,
                        "image_size": list(source.size),
                    }
                image = source.convert("RGB")
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            return {**result, "reason": "screenshot_unavailable", "frame": name}
        if _uniform(image):
            return {**result, "reason": "uniform_image", "frame": name}
        images.append(image)

    anchors = _anchors(before, page, images)
    result["before_anchors"] = anchors
    if not anchors["matched"]:
        return {**result, "reason": "insufficient_anchors"}

    width, height = images[0].size
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)
    bounds = []
    for region in guard.ignored_regions:
        left, top = math.ceil(region.left * width), math.ceil(region.top * height)
        right, bottom = math.floor(region.right * width), math.floor(region.bottom * height)
        bounds.append([left, top, right, bottom])
        if left < right and top < bottom:
            draw.rectangle((left, top, right - 1, bottom - 1), fill=255)
    masked = [Image.composite(Image.new("RGB", image.size), image, mask) for image in images]
    difference = ImageChops.difference(*masked)
    red, green, blue = difference.split()
    changed = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    histogram = changed.histogram()
    changed_pixels = width * height - histogram[0]
    ignored_pixels = width * height - mask.histogram()[0]
    return {
        **result,
        "matched": changed_pixels == 0,
        "reason": "matched" if changed_pixels == 0 else "outside_regions_changed",
        "ignored_pixel_bounds": bounds,
        "ignored_pixels": ignored_pixels,
        "compared_pixels": width * height - ignored_pixels,
        "changed_pixels": changed_pixels,
        "changed_bbox": changed.getbbox(),
        "before_rgb_sha256": hashlib.sha256(masked[0].tobytes()).hexdigest(),
        "current_rgb_sha256": hashlib.sha256(masked[1].tobytes()).hexdigest(),
    }


def evaluate_back_semantics(before: Observation, current: Observation, page: Page, tier: str) -> dict:
    """Keep the page's explicit Back policy around the shared scene comparison."""
    guard = page.back_guard
    result = {"matched": False, "reason": "semantic_evidence_unavailable", "tier": tier}
    if guard is None or not guard.semantic_fallback or tier not in {"T0", "T1"}:
        return result
    if current.page_id != before.page_id or current.page_id != page.page_id:
        return {**result, "reason": "semantic_page_mismatch"}
    return evaluate_scene_semantics(before, current, tier, ignored_regions=guard.ignored_regions)
