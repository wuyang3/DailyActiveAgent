"""Fixed local image verification of a complete, newly acquired phone screenshot.

Only the supplied screenshot is read. No knowledge, device, tree, OCR, or page
recognition is invoked. Matching establishes the bound page from the reference;
Observation.page_id may still contain an unknown or previous page identity.
"""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from PIL import Image

from phone_agent.common.models import (
    ExpectedChange,
    Observation,
    Page,
    VerificationConditions,
    VerificationImageReference,
)
from phone_agent.perception.fingerprints import page_fingerprint
from phone_agent.perception.image_structure import (
    ImageStructure,
    compare_image_structure,
    extract_image_structure,
)
from phone_agent.perception.verify import Verification


@dataclass(frozen=True)
class ImageVerificationResult:
    verification: Verification
    reason: str
    patch_hashes: tuple[str, ...] = ()
    patch_diagnostics: tuple[dict, ...] = ()
    timing_ms: dict[str, float] | None = None


@dataclass(frozen=True)
class PreparedImagePatch:
    purpose: str
    bounds: tuple[int, int, int, int]
    sha256: str
    rgb: bytes
    structure: ImageStructure | None


@dataclass(frozen=True)
class PreparedVerificationImageReference:
    asset_hash: str
    reference_png_sha256: str
    size: tuple[int, int]
    patches: tuple[PreparedImagePatch, ...]
    preparation_ms: float


class ImageReferencePreparationError(ValueError):
    """An explicit reference could not be prepared for this immutable snapshot."""

    def __init__(self, reason: str, *, patch_index: int | None = None):
        self.reason = reason
        self.patch_index = patch_index
        super().__init__(reason if patch_index is None else f"{reason}: patch {patch_index}")


def _asset_hash(asset: VerificationImageReference) -> str:
    serialized = json.dumps(asset.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(serialized.encode()).hexdigest()


def prepare_verification_image_reference(
    asset: VerificationImageReference, reference_png: str | Path
) -> PreparedVerificationImageReference:
    """Read one explicit PNG, validate old RGB hashes, then freeze all patch data.

    The caller resolves evidence paths and checks device/App provenance. This
    function opens only its explicit path; it never resolves evidence_refs.
    """
    started = perf_counter()
    try:
        png_bytes = Path(reference_png).read_bytes()
        with Image.open(io.BytesIO(png_bytes)) as source:
            if source.format != "PNG":
                raise ImageReferencePreparationError("reference_not_png")
            image = source.convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        if isinstance(exc, ImageReferencePreparationError):
            raise
        raise ImageReferencePreparationError("reference_unreadable") from exc
    expected_size = (asset.conditions.screen_width, asset.conditions.screen_height)
    if image.size != expected_size:
        raise ImageReferencePreparationError("reference_dimensions_mismatch")
    comparison = asset.comparison
    structural = comparison.mode == "structure"
    patches = []
    for index, patch in enumerate(asset.patches):
        try:
            cropped = _crop(image, patch.bounds)
        except ValueError as exc:
            raise ImageReferencePreparationError("reference_bounds_mismatch", patch_index=index) from exc
        rgb = cropped.tobytes()
        digest = hashlib.sha256(rgb).hexdigest()
        if digest != patch.sha256.lower():
            raise ImageReferencePreparationError("reference_patch_hash_mismatch", patch_index=index)
        if patch.purpose == "page" and all(low == high for low, high in cropped.getextrema()):
            raise ImageReferencePreparationError("uniform_page_patch", patch_index=index)
        structure = None
        if structural:
            structure = extract_image_structure(rgb, cropped.size, edge_threshold=comparison.edge_threshold)
            if not structure.edge_count or structure.edge_density < comparison.min_edge_density:
                raise ImageReferencePreparationError("reference_information_insufficient", patch_index=index)
        patches.append(PreparedImagePatch(patch.purpose, patch.bounds, digest, rgb, structure))
    return PreparedVerificationImageReference(
        _asset_hash(asset),
        hashlib.sha256(png_bytes).hexdigest(),
        image.size,
        tuple(patches),
        (perf_counter() - started) * 1000,
    )


def _crop(image: Image.Image, bounds: tuple[int, int, int, int]) -> Image.Image:
    left, top, right, bottom = bounds
    width, height = image.size
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        raise ValueError("Verification patch is outside the complete screenshot")
    return image.crop(bounds)


def verification_patch_digest(screenshot: str | Path, bounds: tuple[int, int, int, int]) -> str:
    """Hash exact RGB crop bytes, without resizing, padding, or quantization."""
    with Image.open(screenshot) as image:
        return hashlib.sha256(_crop(image.convert("RGB"), bounds).tobytes()).hexdigest()


def verification_conditions_match(
    conditions: VerificationConditions,
    after: Observation,
    page: Page,
    *,
    app_package: str | None = None,
    device_id: str | None = None,
) -> bool:
    """Check an asset's after conditions without trusting an existing page label."""
    if conditions.orientation != "portrait" or after.orientation != conditions.orientation:
        return False
    if (after.screen_width, after.screen_height) != (conditions.screen_width, conditions.screen_height):
        return False
    if conditions.page_fingerprint != page_fingerprint(page):
        return False
    if after.keyboard_open != conditions.keyboard_open:
        return False
    if app_package is not None and after.app_package != app_package:
        return False
    observed_device = after.diagnostics.get("device_id")
    if device_id is not None and observed_device is not None and observed_device != device_id:
        return False
    if conditions.layout_signature is not None and after.layout_signature != conditions.layout_signature:
        return False
    if conditions.scroll_position is not None and after.scroll_signature != conditions.scroll_position:
        return False
    return True


def evaluate_verification_image(
    expected: ExpectedChange,
    after: Observation,
    asset: VerificationImageReference,
    *,
    app_id: str,
    page: Page,
    element_id: str | None = None,
    app_package: str | None = None,
    device_id: str | None = None,
    prepared_reference: PreparedVerificationImageReference | None = None,
) -> ImageVerificationResult:
    """Judge one reference once; unsupported or incomplete evidence stays unknown."""

    started = perf_counter()
    timings = {}

    def result(verification, reason, hashes=(), diagnostics=()):
        timings["total"] = (perf_counter() - started) * 1000
        return ImageVerificationResult(verification, reason, tuple(hashes), tuple(diagnostics), dict(timings))

    def unknown(reason):
        return result("unverifiable", reason)

    if expected.type not in {"page_id", "element_present"}:
        return unknown("unsupported_postcondition")
    if asset.kind != "image_reference" or asset.page_id != page.page_id:
        return unknown("asset_scope_mismatch")
    target = expected.target
    if target is not None and (
        target.app_id != app_id or (target.page_id is not None and target.page_id != page.page_id)
    ):
        return unknown("target_scope_mismatch")
    if expected.type == "page_id":
        if expected.value != page.page_id or asset.element_id is not None or element_id is not None:
            return unknown("page_binding_mismatch")
    else:
        if element_id is None or asset.element_id != element_id:
            return unknown("element_binding_mismatch")
        if target is not None and target.element_id != element_id:
            return unknown("element_binding_mismatch")
        if not any(element.element_id == element_id for element in page.elements):
            return unknown("element_binding_missing")
        # Pixel equality cannot establish an extra dynamic text/position predicate.
        if target is not None and (
            target.text is not None
            or target.coordinates is not None
            or target.index is not None
            or target.relative_offset is not None
            or target.region is not None
        ):
            return unknown("unsupported_target_constraint")
    page_bounds = {patch.bounds for patch in asset.patches if patch.purpose == "page"}
    if len(page_bounds) < 2 or not asset.evidence_refs:
        return unknown("reference_incomplete")
    if expected.type == "element_present" and not any(p.purpose == "target" for p in asset.patches):
        return unknown("reference_incomplete")
    if not verification_conditions_match(
        asset.conditions, after, page, app_package=app_package, device_id=device_id
    ):
        return unknown("conditions_mismatch")
    if not after.screenshot_ref:
        return unknown("screenshot_missing")
    comparison = asset.comparison
    structural = comparison.mode == "structure"
    if prepared_reference is not None:
        if (
            prepared_reference.asset_hash != _asset_hash(asset)
            or prepared_reference.size != (asset.conditions.screen_width, asset.conditions.screen_height)
            or len(prepared_reference.patches) != len(asset.patches)
            or any(
                (cached.purpose, cached.bounds, cached.sha256)
                != (patch.purpose, patch.bounds, patch.sha256.lower())
                for cached, patch in zip(prepared_reference.patches, asset.patches, strict=True)
            )
        ):
            return unknown("prepared_reference_mismatch")
    if structural and prepared_reference is None:
        return unknown("prepared_reference_missing")
    try:
        # One full RGB frame is opened per call; no per-patch reads or rescaling.
        decoded = perf_counter()
        with Image.open(after.screenshot_ref) as screenshot:
            image = screenshot.convert("RGB")
        timings["decode"] = (perf_counter() - decoded) * 1000
        if image.size != (after.screen_width, after.screen_height):
            return unknown("screenshot_dimensions_mismatch")
        hashes = []
        diagnostics = []
        all_matched = True
        for index, patch in enumerate(asset.patches):
            cropped_at = perf_counter()
            cropped = _crop(image, patch.bounds)
            if patch.purpose == "page" and all(low == high for low, high in cropped.getextrema()):
                return unknown("uniform_page_patch")
            rgb = cropped.tobytes()
            digest = hashlib.sha256(rgb).hexdigest()
            hashes.append(digest)
            timings["crop_hash"] = timings.get("crop_hash", 0) + (perf_counter() - cropped_at) * 1000
            matched = digest == patch.sha256.lower()
            detail = {
                "patch_index": index,
                "purpose": patch.purpose,
                "bounds": patch.bounds,
                "sha_equal": matched,
                "matched": matched,
                "comparison": "exact",
            }
            if structural and not matched:
                feature_at = perf_counter()
                reference_structure = prepared_reference.patches[index].structure
                if reference_structure is None:
                    return unknown("prepared_reference_mismatch")
                current_structure = extract_image_structure(
                    rgb, cropped.size, edge_threshold=comparison.edge_threshold
                )
                timings["features"] = timings.get("features", 0) + (perf_counter() - feature_at) * 1000
                compared_at = perf_counter()
                edge_result = compare_image_structure(
                    reference_structure,
                    current_structure,
                    min_edge_density=comparison.min_edge_density,
                    max_missing_edge_ratio=comparison.max_missing_edge_ratio,
                    max_extra_edge_ratio=comparison.max_extra_edge_ratio,
                    geometry_tolerance_px=comparison.geometry_tolerance_px,
                )
                timings["compare"] = timings.get("compare", 0) + (perf_counter() - compared_at) * 1000
                matched = edge_result.matched
                detail.update(vars(edge_result), comparison="structure")
            diagnostics.append(detail)
            all_matched = all_matched and matched
    except (OSError, ValueError, Image.DecompressionBombError):
        return unknown("screenshot_unreadable")
    return result(
        "confirmed" if all_matched else "unverifiable",
        "patches_matched" if all_matched else "reference_mismatch",
        hashes,
        diagnostics,
    )
