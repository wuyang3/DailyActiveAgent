"""Whole-scene node comparison using existing observations and archived PNGs."""

from __future__ import annotations

import math
from collections.abc import Sequence

from PIL import Image, ImageChops, ImageDraw

from phone_agent.common.models import NormalizedRegion, Observation


def evaluate_scene_semantics(
    before: Observation,
    current: Observation,
    tier: str,
    *,
    ignored_regions: Sequence[NormalizedRegion] = (),
) -> dict:
    """Compare every visible node; reconcile OCR only with exact informative pixels.

    Callers own action eligibility and context checks. This function reads only
    the supplied records and, when OCR differs, their existing archived PNGs.
    """
    result = {"matched": False, "reason": "semantic_evidence_unavailable", "tier": tier}
    if tier not in {"T0", "T1"}:
        return result
    if current.page_id != before.page_id:
        return {**result, "reason": "semantic_page_mismatch"}

    def contained(element, region, observation):
        b = element.bounds
        return (
            region.left * observation.screen_width
            <= b.left
            <= b.right
            <= region.right * observation.screen_width
            and region.top * observation.screen_height
            <= b.top
            <= b.bottom
            <= region.bottom * observation.screen_height
        )

    def groups(observation):
        grouped = {}
        for element in observation.elements:
            if element.source != tier or not element.visible:
                continue
            if any(contained(element, region, observation) for region in ignored_regions):
                continue
            identity = (
                element.text,
                element.resource_id,
                element.content_desc,
                element.clickable,
                element.enabled,
                element.visible,
                element.focused,
                element.scrollable,
            )
            grouped.setdefault(identity, []).append(element.bounds)
        return grouped

    left, right = groups(before), groups(current)
    result.update(
        before_node_count=sum(map(len, left.values())), current_node_count=sum(map(len, right.values()))
    )
    if not left or not right or not any(any(key[:3]) for key in left):
        return result
    supplements = []
    tolerance = 1.0 if tier == "T1" else 0.0
    if tier == "T1" and (
        left.keys() != right.keys() or any(len(left[key]) != len(right.get(key, [])) for key in left)
    ):
        # OCR may omit an unchanged label beside a blinking caret. Reconcile
        # only with exact, non-uniform pixels at that same node's location.
        try:
            images = []
            region_mask = None
            for observation in (before, current):
                with Image.open(observation.screenshot_ref) as source:
                    if source.format != "PNG" or source.size != (
                        observation.screen_width,
                        observation.screen_height,
                    ):
                        return {**result, "reason": "semantic_patch_unavailable"}
                    image = source.convert("RGB")
                if region_mask is None:
                    region_mask = Image.new("L", image.size, 0)
                mask_draw = ImageDraw.Draw(region_mask)
                draw = ImageDraw.Draw(image)
                for region in ignored_regions:
                    left_edge = math.ceil(region.left * image.width)
                    top_edge = math.ceil(region.top * image.height)
                    right_edge = math.floor(region.right * image.width)
                    bottom_edge = math.floor(region.bottom * image.height)
                    if left_edge < right_edge and top_edge < bottom_edge:
                        draw.rectangle((left_edge, top_edge, right_edge - 1, bottom_edge - 1), fill=(0, 0, 0))
                        mask_draw.rectangle((left_edge, top_edge, right_edge - 1, bottom_edge - 1), fill=255)
                images.append(image)
            for key in sorted(left.keys() | right.keys()):
                first, second = left.get(key, []), right.get(key, [])
                excess = abs(len(first) - len(second))
                larger = first if len(first) > len(second) else second
                smaller = second if len(first) > len(second) else first
                for box in list(larger):
                    if not excess:
                        break
                    if any(
                        max(
                            abs(getattr(box, field) - getattr(other, field))
                            for field in ("left", "top", "right", "bottom")
                        )
                        <= tolerance
                        for other in smaller
                    ):
                        continue
                    bounds = (
                        math.floor(box.left),
                        math.floor(box.top),
                        math.ceil(box.right),
                        math.ceil(box.bottom),
                    )
                    if not (
                        0 <= bounds[0] < bounds[2] <= images[0].width
                        and 0 <= bounds[1] < bounds[3] <= images[0].height
                    ):
                        return {**result, "reason": "semantic_patch_unavailable"}
                    crops = [image.crop(bounds) for image in images]
                    visible = region_mask.crop(bounds)

                    def informative(crop):
                        pixels = crop.tobytes()
                        colors = (
                            pixels[index * 3 : index * 3 + 3]
                            for index, excluded in enumerate(visible.tobytes())
                            if not excluded
                        )
                        first_color = next(colors, None)
                        return first_color is not None and any(color != first_color for color in colors)

                    if (
                        any(key[:3])
                        and all(informative(crop) for crop in crops)
                        and ImageChops.difference(*crops).getbbox() is None
                    ):
                        larger.remove(box)
                        supplements.append({"identity": list(key), "bounds": box.model_dump()})
                        excess -= 1
                if not first:
                    left.pop(key, None)
                if not second:
                    right.pop(key, None)
        except (OSError, ValueError, TypeError, SyntaxError, Image.DecompressionBombError):
            return {**result, "reason": "semantic_patch_unavailable"}
    if left.keys() != right.keys() or any(len(left[key]) != len(right[key]) for key in left):
        return {**result, "reason": "semantic_nodes_changed"}
    max_delta = 0.0
    for key, boxes in left.items():
        remaining = list(right[key])
        for box in boxes:
            candidates = []
            for index, other in enumerate(remaining):
                delta = max(
                    abs(getattr(box, field) - getattr(other, field))
                    for field in ("left", "top", "right", "bottom")
                )
                if delta <= tolerance:
                    candidates.append((index, delta))
            if len(candidates) != 1:
                return {**result, "reason": "semantic_geometry_changed_or_ambiguous"}
            index, delta = candidates[0]
            remaining.pop(index)
            max_delta = max(max_delta, delta)
    return {
        **result,
        "matched": True,
        "reason": "semantic_scene_matched",
        "node_count": sum(len(boxes) for boxes in left.values()),
        "geometry_tolerance_pixels": tolerance,
        "max_geometry_delta": max_delta,
        "unchanged_patch_ocr_supplements": supplements,
    }
