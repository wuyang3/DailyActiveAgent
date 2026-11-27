"""Exact RGB guards over archived observation images; no device or OCR I/O."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from pathlib import Path

from PIL import Image

from phone_agent.common.errors import AgentError
from phone_agent.common.models import ImageGuard, NormalizedRegion, Observation, Page, UiElement
from phone_agent.perception.matching import locator_matches, on_screen


def _image(image_path: str | Path | None) -> Image.Image:
    if not image_path:
        raise AgentError("E_IMAGE_GUARD_UNAVAILABLE", "An archived screenshot is required for image guards")
    try:
        with Image.open(image_path) as image:
            return image.convert("RGB")
    except (OSError, ValueError) as exc:
        raise AgentError(
            "E_IMAGE_GUARD_UNAVAILABLE", "Cannot read the archived screenshot", reason=str(exc)
        ) from exc


def _observation_image(observation: Observation) -> Image.Image:
    image = _image(observation.screenshot_ref)
    if image.size != (observation.screen_width, observation.screen_height):
        raise AgentError(
            "E_IMAGE_GUARD_UNAVAILABLE", "Screenshot dimensions differ from the observation dimensions"
        )
    return image


def _patch(image: Image.Image, region: NormalizedRegion) -> Image.Image:
    # Round outwards: every actual pixel intersecting the declared region counts.
    width, height = image.size
    bounds = (
        math.floor(region.left * width),
        math.floor(region.top * height),
        math.ceil(region.right * width),
        math.ceil(region.bottom * height),
    )
    left, top, right, bottom = bounds
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        raise AgentError("E_IMAGE_GUARD_INVALID", "Image guard region is outside the screenshot")
    return image.crop(bounds)


def _digest(image: Image.Image, region: NormalizedRegion) -> str:
    return hashlib.sha256(_patch(image, region).tobytes()).hexdigest()


def _uniform(image: Image.Image) -> bool:
    return all(low == high for low, high in image.getextrema())


def evaluate_image_guards(observation: Observation, guards: Sequence[ImageGuard]) -> list[str]:
    """Return fresh patch digests in guard order, using one archived image read."""
    image = _observation_image(observation)
    return [_digest(image, guard.region) for guard in guards]


def _node_region(element: UiElement, observation: Observation) -> NormalizedRegion | None:
    bounds = element.bounds
    if not (
        on_screen(element, observation)
        and 0 <= bounds.left < bounds.right <= observation.screen_width
        and 0 <= bounds.top < bounds.bottom <= observation.screen_height
    ):
        return None
    return NormalizedRegion(
        left=bounds.left / observation.screen_width,
        top=bounds.top / observation.screen_height,
        right=bounds.right / observation.screen_width,
        bottom=bounds.bottom / observation.screen_height,
    )


def _page_regions(observation: Observation, page: Page) -> list[NormalizedRegion]:
    keys = list(dict.fromkeys(key.model_dump_json() for key in page.detection.key_elements))
    locators = {key.model_dump_json(): key for key in page.detection.key_elements}
    matches: list[list[NormalizedRegion]] = []
    for key in keys:
        regions = []
        for element in observation.elements:
            region = _node_region(element, observation)
            if region is not None and locator_matches(
                element, locators[key], ocr=element.source == "T1", observation=observation
            ):
                regions.append(region)
        matches.append(regions)
    # Different keys must bind different actual nodes. T0/T1 copies of the same
    # bbox cannot manufacture two independent page anchors.
    for index, first in enumerate(matches):
        for second in matches[index + 1 :]:
            for left in first:
                for right in second:
                    if left != right:
                        return [left, right]
    raise AgentError(
        "E_IMAGE_GUARD_UNAVAILABLE",
        "Two distinct observed page anchor nodes are required",
        page_id=page.page_id,
    )


def build_image_guards(
    observation: Observation, page: Page, point: tuple[float, float] | list[float]
) -> list[ImageGuard]:
    """Bind two exact page-node bboxes and an approximately 24 by 24 target patch."""
    image = _observation_image(observation)
    if _uniform(image):
        raise AgentError(
            "E_IMAGE_GUARD_UNAVAILABLE", "Uniform screenshots cannot establish image guards", purpose="frame"
        )
    if observation.page_id != page.page_id:
        raise AgentError("E_IMAGE_GUARD_UNAVAILABLE", "Observed page does not match the requested guard page")
    if len(point) != 2 or not all(math.isfinite(value) for value in point):
        raise AgentError("E_IMAGE_GUARD_INVALID", "Target guard requires a finite phone point")
    x, y = point
    width, height = image.size
    if not (0 <= x < width and 0 <= y < height):
        raise AgentError("E_IMAGE_GUARD_INVALID", "Target guard point is outside the screenshot")
    regions = _page_regions(observation, page)
    target = NormalizedRegion(
        left=max(0, x - 12) / width,
        top=max(0, y - 12) / height,
        right=min(width, x + 12) / width,
        bottom=min(height, y + 12) / height,
    )
    guards = []
    for region, purpose in [(region, "page") for region in regions] + [(target, "target")]:
        patch = _patch(image, region)
        # Page anchors establish identity; a valid input target can be blank.
        if purpose == "page" and _uniform(patch):
            raise AgentError(
                "E_IMAGE_GUARD_UNAVAILABLE",
                "Uniform page regions cannot establish an image guard",
                purpose=purpose,
            )
        guards.append(
            ImageGuard(region=region, sha256=hashlib.sha256(patch.tobytes()).hexdigest(), purpose=purpose)
        )
    return guards
