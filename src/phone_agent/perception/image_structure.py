"""Pure, same-grid image structure comparison; no observation or knowledge I/O.

Luminance is centred by its 3x3 neighbourhood mean and divided by the sum
of local and whole-patch ranges. The whole-patch term prevents flat areas
from amplifying tiny acquisition noise. Absolute forward gradients preserve
contrast inversions. There is no resizing, registration, OCR or translation.
"""

from __future__ import annotations

from dataclasses import dataclass

from PIL import Image, ImageFilter


@dataclass(frozen=True)
class ImageStructure:
    size: tuple[int, int]
    edge_mask: bytes
    edge_count: int
    edge_density: float


@dataclass(frozen=True)
class StructureComparison:
    matched: bool
    reference_edge_count: int
    current_edge_count: int
    reference_edge_density: float
    current_edge_density: float
    missing_edge_count: int
    extra_edge_count: int
    missing_edge_ratio: float
    extra_edge_ratio: float
    reason: str
    max_local_missing_edge_ratio: float = 0.0
    max_local_extra_edge_ratio: float = 0.0
    local_regions: tuple[dict, ...] = ()


def _occupied_runs(counts):
    """Maximal occupied intervals, determined entirely by reference content."""
    start = None
    for index, count in enumerate([*counts, 0]):
        if count and start is None:
            start = index
        elif not count and start is not None:
            yield start, index
            start = None


def _local_comparisons(reference, current, near_reference, near_current):
    width, height = reference.size
    # Project counts once. Each occupied run then needs only interval sums;
    # no image resizing, sliding search, fixed tiles or per-region pixel scan.
    columns = [[0] * width for _ in range(4)]
    rows = [[0] * height for _ in range(4)]
    for index, (ref, cur, near_ref, near_cur) in enumerate(
        zip(reference.edge_mask, current.edge_mask, near_reference, near_current, strict=True)
    ):
        x, y = index % width, index // width
        for column, row, count in zip(
            columns, rows, (ref, cur, ref and not near_cur, cur and not near_ref), strict=True
        ):
            column[x] += count
            row[y] += count
    result = []
    for axis, projections in (("x", columns), ("y", rows)):
        for start, end in _occupied_runs(projections[0]):
            ref, cur, missing, extra = (sum(counts[start:end]) for counts in projections)
            result.append(
                {
                    "axis": axis,
                    "start": start,
                    "end": end,
                    "reference_edge_count": ref,
                    "current_edge_count": cur,
                    "missing_edge_ratio": missing / ref,
                    "extra_edge_ratio": extra / cur if cur else 0.0,
                }
            )
    return tuple(result)


def _neighbourhood_sums(values: bytes, width: int, height: int, radius: int):
    """Summed-area rectangle queries with clipped (never wrapped) boundaries."""
    stride = width + 1
    integral = [0] * (stride * (height + 1))
    for y in range(height):
        row_sum = 0
        for x in range(width):
            row_sum += values[y * width + x]
            integral[(y + 1) * stride + x + 1] = integral[y * stride + x + 1] + row_sum
    for y in range(height):
        top, bottom = max(0, y - radius), min(height, y + radius + 1)
        for x in range(width):
            left, right = max(0, x - radius), min(width, x + radius + 1)
            total = (
                integral[bottom * stride + right]
                - integral[top * stride + right]
                - integral[bottom * stride + left]
                + integral[top * stride + left]
            )
            yield total, (bottom - top) * (right - left)


def extract_image_structure(rgb: bytes, size: tuple[int, int], *, edge_threshold: float) -> ImageStructure:
    """Extract an immutable edge mask on the original pixel grid."""
    width, height = size
    if width <= 0 or height <= 0 or len(rgb) != width * height * 3:
        raise ValueError("RGB bytes must exactly cover a positive pixel grid")
    if not 0 < edge_threshold <= 1:
        raise ValueError("edge_threshold must be in (0, 1]")
    gray = Image.frombytes("RGB", size, rgb).convert("L")
    values = gray.tobytes()
    low, high = gray.getextrema()
    global_range = high - low
    if global_range == 0:
        return ImageStructure(size, bytes(width * height), 0, 0.0)
    minima = gray.filter(ImageFilter.MinFilter(3)).tobytes()
    maxima = gray.filter(ImageFilter.MaxFilter(3)).tobytes()
    normalized = tuple(
        (value - total / count) / (maximum - minimum + global_range)
        for value, minimum, maximum, (total, count) in zip(
            values, minima, maxima, _neighbourhood_sums(values, width, height, 1), strict=True
        )
    )
    edges = bytearray(width * height)
    for y in range(height):
        for x in range(width):
            index = y * width + x
            centre = normalized[index]
            dx = abs(normalized[index + 1] - centre) if x + 1 < width else 0.0
            dy = abs(normalized[index + width] - centre) if y + 1 < height else 0.0
            edges[index] = max(dx, dy) >= edge_threshold
    count = sum(edges)
    return ImageStructure(size, bytes(edges), count, count / (width * height))


def _expanded_mask(structure: ImageStructure, tolerance: int) -> bytes:
    if tolerance == 0:
        return structure.edge_mask
    width, height = structure.size
    return bytes(total > 0 for total, _ in _neighbourhood_sums(structure.edge_mask, width, height, tolerance))


def compare_image_structure(
    reference: ImageStructure,
    current: ImageStructure,
    *,
    min_edge_density: float,
    max_missing_edge_ratio: float,
    max_extra_edge_ratio: float,
    geometry_tolerance_px: int,
) -> StructureComparison:
    """Measure directional edge loss/addition; every patch must pass independently."""
    if reference.size != current.size:
        raise ValueError("Structure comparison requires the same pixel grid")
    if not 0 < min_edge_density <= 1:
        raise ValueError("min_edge_density must be in (0, 1]")
    if not 0 <= max_missing_edge_ratio < 1 or not 0 <= max_extra_edge_ratio < 1:
        raise ValueError("Edge mismatch limits must be in [0, 1)")
    if type(geometry_tolerance_px) is not int or geometry_tolerance_px < 0:
        raise ValueError("geometry_tolerance_px must be a nonnegative integer")
    near_current = _expanded_mask(current, geometry_tolerance_px)
    near_reference = _expanded_mask(reference, geometry_tolerance_px)
    missing = sum(a and not b for a, b in zip(reference.edge_mask, near_current, strict=True))
    extra = sum(a and not b for a, b in zip(current.edge_mask, near_reference, strict=True))
    missing_ratio = missing / reference.edge_count if reference.edge_count else 1.0
    extra_ratio = extra / current.edge_count if current.edge_count else 1.0
    regions = _local_comparisons(reference, current, near_reference, near_current)
    local_missing = max((item["missing_edge_ratio"] for item in regions), default=1.0)
    local_extra = max((item["extra_edge_ratio"] for item in regions), default=1.0)
    if reference.edge_density < min_edge_density or not reference.edge_count:
        reason = "reference_information_insufficient"
    elif current.edge_density < min_edge_density or not current.edge_count:
        reason = "current_information_insufficient"
    elif missing_ratio > max_missing_edge_ratio or extra_ratio > max_extra_edge_ratio:
        reason = "edges_mismatched"
    elif local_missing > max_missing_edge_ratio or local_extra > max_extra_edge_ratio:
        reason = "local_edges_mismatched"
    else:
        reason = "edges_matched"
    return StructureComparison(
        reason == "edges_matched",
        reference.edge_count,
        current.edge_count,
        reference.edge_density,
        current.edge_density,
        missing,
        extra,
        missing_ratio,
        extra_ratio,
        reason,
        local_missing,
        local_extra,
        regions,
    )
