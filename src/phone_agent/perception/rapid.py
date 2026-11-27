"""Local CPU OCR for Android screenshots with bundled PP-OCRv6 tiny weights."""

from __future__ import annotations

import hashlib
import importlib
import math
import os
from pathlib import Path
from threading import Lock
from uuid import uuid4

from PIL import Image

from phone_agent.common.errors import AgentError
from phone_agent.common.models import NormalizedRegion, OCRSource, Rect, UiElement
from phone_agent.common.read_deadline import ReadDeadlineError, read_timeout
from phone_agent.common.timing import timed

_MODEL_HASHES = {
    "det": "f42c0fbd294d95eac1a550e131b277dac97462c8025fa4b6c3cec1b7894bd3d5",
    "rec": "e16e242de5937ad92609223f19bc2aff3727ee40b095f996907c24749bad251b",
}
_REVIEW_CONFIDENCE = 0.25
_READ_TIMEOUT_SECONDS = 180
_MAX_IMAGE_SIDE = 2000
_DETECTOR_LIMITS = {"full": ("min", 736), "region": ("max", _MAX_IMAGE_SIDE)}


def _bundled_models() -> dict[str, str]:
    models = {}
    for stage, digest in _MODEL_HASHES.items():
        path = Path(__file__).with_name("models") / f"PP-OCRv6_{stage}_tiny.onnx"
        try:
            with path.open("rb") as file:
                valid = hashlib.file_digest(file, "sha256").hexdigest() == digest
        except OSError:
            valid = False
        if not valid:
            raise AgentError(
                "E_OCR_DEPENDENCY_UNAVAILABLE", "Bundled OCR model is missing or damaged", path=str(path)
            )
        models[stage] = str(path)
    return models


def _rapid_modules():
    try:
        ort = importlib.import_module("onnxruntime")
        rapid = importlib.import_module("rapidocr")
    except (ImportError, OSError, AttributeError, RuntimeError) as exc:
        raise AgentError(
            "E_OCR_DEPENDENCY_UNAVAILABLE", "RapidOCR CPU dependencies could not be loaded", reason=str(exc)
        ) from exc
    if "CPUExecutionProvider" not in ort.get_available_providers():
        raise AgentError("E_OCR_DEPENDENCY_UNAVAILABLE", "ONNX Runtime CPU provider is unavailable")
    return rapid


def check_rapid_ocr_installation() -> None:
    _bundled_models()
    _rapid_modules()


def _text_element(text, score, polygon, image_size, offset, *, ocr_source=None):
    score = float(score)
    width, height = image_size
    points = [(float(x), float(y)) for x, y in polygon]
    if not points or not all(math.isfinite(value) for point in points for value in point):
        raise ValueError("OCR box contains invalid points")
    left, top = map(min, zip(*points, strict=True))
    right, bottom = map(max, zip(*points, strict=True))
    left, top = max(0, left), max(0, top)
    right, bottom = min(width, right), min(height, bottom)
    if not (text.strip() and 0 <= score <= 1 and left < right and top < bottom):
        return None
    dx, dy = offset
    return UiElement(
        text=text,
        confidence=score,
        source="T1",
        bounds=Rect(left=left + dx, top=top + dy, right=right + dx, bottom=bottom + dy),
        ocr_source=ocr_source,
    )


def _hint_elements(word_lines, hints, lines, image_size, offset):
    """Locate literal hints using observed character boxes and confidence."""
    for line_index, word_line in enumerate(word_lines):
        chars = [(text, score, box) for text, score, box in word_line if len(text) == 1 and text.strip()]
        observed = "".join(text for text, _, _ in chars)
        # RapidOCR 3.10.0 calc_word_boxes/filter_by_text_score can omit empty
        # character rows. Require aligned lengths, full text and character
        # centers in the indexed row before claiming a parent. Equal labels
        # elsewhere must never repair missing or inconsistent source identity.
        line = lines[line_index] if len(word_lines) == len(lines) else None
        source = line.ocr_source if line is not None and observed == "".join(line.text.split()) else None
        if source is not None:
            for text, score, polygon in chars:
                character = _text_element(text, score, polygon, image_size, offset)
                if character is None:
                    source = None
                    break
                x, y = character.bounds.center
                if not (
                    line.bounds.left <= x <= line.bounds.right and line.bounds.top <= y <= line.bounds.bottom
                ):
                    source = None
                    break
        for hint in hints:
            token = "".join(hint.split())
            if not token:
                continue
            start = observed.find(token)
            while start >= 0:
                end = start + len(token)
                segment = chars[start:end]
                element = _text_element(
                    hint,
                    min(score for _, score, _ in segment),
                    [point for _, _, box in segment for point in box],
                    image_size,
                    offset,
                    ocr_source=OCRSource(
                        recognition_id=source.recognition_id,
                        line_index=source.line_index,
                        char_indices=source.char_indices[start:end],
                        derived=True,
                    )
                    if source is not None
                    else None,
                )
                if element is not None:
                    yield element
                start = observed.find(token, start + 1)


class RapidOCRBackend:
    """Reuse local engines and return geometry in original screenshot pixels."""

    def __init__(self, *, enabled: bool = False, min_confidence: float = 0.5):
        if not 0 <= min_confidence <= 1:
            raise ValueError("min_confidence must be between zero and one")
        self.enabled = enabled
        self.min_confidence = min_confidence
        self._engines = {}
        self._lock = Lock()

    def _load(self, scope):
        if scope not in self._engines:
            models = _bundled_models()
            rapid = _rapid_modules()
            limit_type, limit_side = _DETECTOR_LIMITS[scope]
            self._engines[scope] = rapid.RapidOCR(
                params={
                    "Global.use_cls": False,
                    "Global.log_level": "warning",
                    "Global.max_side_len": _MAX_IMAGE_SIDE,
                    "Det.model_type": rapid.ModelType.TINY,
                    "Det.model_path": models["det"],
                    "Det.limit_type": limit_type,
                    "Det.limit_side_len": limit_side,
                    "Rec.model_type": rapid.ModelType.TINY,
                    "Rec.model_path": models["rec"],
                    "EngineConfig.onnxruntime.intra_op_num_threads": min(2, os.cpu_count() or 1),
                    "EngineConfig.onnxruntime.inter_op_num_threads": 1,
                }
            )
        return self._engines[scope]

    def recognize(self, image_path: str) -> list[UiElement]:
        return self.recognize_with_hints(image_path, [])

    def recognize_with_hints(self, image_path: str, hints: list[str]) -> list[UiElement]:
        return self._read(image_path, hints, self.min_confidence)

    def read_candidates(self, image_path: str) -> list[UiElement]:
        return self._read(image_path, (), min(self.min_confidence, _REVIEW_CONFIDENCE))

    def read_region_candidates(
        self, image_path: str, region: NormalizedRegion, *, hints: list[str] | None = None
    ) -> list[UiElement]:
        return self._read(image_path, hints or (), min(self.min_confidence, _REVIEW_CONFIDENCE), region)

    def _read(self, image_path, hints, threshold, region=None):
        if not self.enabled:
            return []
        hints = sorted({hint for hint in hints if 0 < len(hint) <= 128})[:256]
        if not self._lock.acquire(timeout=read_timeout(_READ_TIMEOUT_SECONDS)):
            raise ReadDeadlineError
        try:
            return self._recognize(Path(image_path), hints, threshold, region)
        finally:
            self._lock.release()

    def _recognize(self, path, hints, threshold, region):
        if not path.is_file():
            raise AgentError("E_OCR_IMAGE_UNAVAILABLE", "OCR requires a local image file", path=str(path))
        try:
            with timed("ocr.recognize"):
                read_timeout(_READ_TIMEOUT_SECONDS)
                scope = "region" if region is not None else "full"
                engine = self._load(scope)
                with Image.open(path) as original:
                    offset = (0, 0)
                    image = original
                    if region is not None:
                        width, height = original.size
                        offset = (int(width * region.left), int(height * region.top))
                        image = original.crop(
                            (*offset, math.ceil(width * region.right), math.ceil(height * region.bottom))
                        )
                    read_timeout(_READ_TIMEOUT_SECONDS)
                    with timed("ocr.process") as span:
                        output = engine(
                            image,
                            text_score=threshold,
                            return_word_box=bool(hints),
                            return_single_char_box=bool(hints),
                        )
                        if span is not None:
                            limit_type, limit_side = _DETECTOR_LIMITS[scope]
                            span["details"] = {
                                "model": "PP-OCRv6 tiny",
                                "engine": "onnxruntime",
                                "image_size": list(image.size),
                                "detector_limit_type": limit_type,
                                "detector_limit_side_px": limit_side,
                                "stage_seconds": output.elapse_list,
                            }
                    read_timeout(_READ_TIMEOUT_SECONDS)
                    if not output.txts:
                        return []
                    recognition_id = uuid4().hex
                    lines = []
                    for line_index, (text, score, poly) in enumerate(
                        zip(output.txts, output.scores, output.boxes, strict=True)
                    ):
                        indices = tuple(index for index, char in enumerate(text) if not char.isspace())
                        source = (
                            OCRSource(
                                recognition_id=recognition_id, line_index=line_index, char_indices=indices
                            )
                            if indices
                            else None
                        )
                        # Retain empty slots until hints have been linked by
                        # the engine's original line index.
                        lines.append(_text_element(text, score, poly, image.size, offset, ocr_source=source))
                    elements = [item for item in lines if item is not None]
                    if hints:
                        elements += list(
                            _hint_elements(output.word_results, hints, lines, image.size, offset)
                        )
                    return [item for item in elements if item.confidence >= threshold]
        except (AgentError, ReadDeadlineError):
            raise
        except Exception as exc:
            raise AgentError("E_OCR_FAILED", "RapidOCR prediction failed", reason=str(exc)) from exc
