"""Offline file OCR adapters.

API reference: PaddleOCR v3.3.0, pipeline_usage/OCR.html (predict, rec_boxes).
https://www.paddleocr.ai/v3.3.0/en/version3.x/pipeline_usage/OCR.html
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import math
import platform
import subprocess
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from phone_agent.common.errors import AgentError
from phone_agent.common.models import Rect, UiElement
from phone_agent.common.read_deadline import read_timeout
from phone_agent.common.timing import timed
from phone_agent.native_resources import resolve_resource
from phone_agent.perception.rapid import RapidOCRBackend

_VISION_METRICS_PREFIX = "PHONE_AGENT_OCR_METRICS "
_VISION_STAGE_FIELDS = (
    "image_decode_ms",
    "request_setup_ms",
    "language_support_ms",
    "vision_perform_ms",
    "candidate_hints_ms",
    "serialization_ms",
    "wall_ms",
)


def _vision_metrics(stderr: str) -> tuple[str, dict | None]:
    """Read optional per-process diagnostics without trusting them as OCR output."""
    lines = [
        line[len(_VISION_METRICS_PREFIX) :]
        for line in stderr.splitlines()
        if line.startswith(_VISION_METRICS_PREFIX)
    ]
    if not lines:
        return "missing", None
    if len(lines) != 1 or len(lines[0]) > 65536:
        return "invalid", None
    try:
        payload = json.loads(lines[0])
        if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int:
            raise ValueError("Invalid metrics schema")
        if payload["schema_version"] != 1:
            raise ValueError("Unsupported metrics schema")
        metrics = {"schema_version": 1}
        for field in (*_VISION_STAGE_FIELDS, "cpu_user_ms", "cpu_system_ms"):
            value = payload.get(field)
            if value is None and field.startswith("cpu_"):
                continue
            if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                raise ValueError("Invalid metrics duration")
            metrics[field] = value
        profile = payload["profile"]
        if (
            not isinstance(profile, dict)
            or type(profile.get("cpu_only")) is not bool
            or profile.get("recognition_level") != "accurate"
            or type(profile.get("request_revision")) is not int
            or profile["request_revision"] != 2
            or profile.get("recognition_languages") != ["zh-Hans", "en-US"]
            or profile.get("uses_language_correction") is not False
            or type(profile.get("minimum_text_height")) not in (int, float)
            # Vision exposes this setting as Float; accept its JSON precision.
            or not math.isclose(profile["minimum_text_height"], 0.005, rel_tol=0, abs_tol=1e-9)
        ):
            raise ValueError("Invalid metrics profile")
        metrics["profile"] = {
            key: profile[key]
            for key in (
                "cpu_only",
                "recognition_level",
                "request_revision",
                "recognition_languages",
                "uses_language_correction",
                "minimum_text_height",
            )
        }
        return "ok", metrics
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return "invalid", None


class OCRBackend(Protocol):
    def recognize(self, image_path: str) -> list[UiElement]: ...


def _vision_executable(*, cache_dir: Path | None = None) -> Path:
    return resolve_resource("vision_ocr", cache_dir=cache_dir)


class MacVisionOCRBackend:
    """Run bundled Apple Vision code over a local screenshot on macOS 12+.

    Construction and disabled calls do no I/O. Enabled calls only resolve a
    prepared helper; run ``phone-agent native-prepare vision_ocr`` to build it.
    The helper returns raw screenshot pixels with a top-left origin; no EXIF
    orientation or display scaling is applied to Android screenshot coordinates.
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        timeout_seconds: float = 180,
        min_confidence: float = 0.5,
        cpu_only: bool = True,
        cache_dir: Path | None = None,
    ):
        if type(cpu_only) is not bool:
            raise ValueError("cpu_only must be a bool")
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 300:
            raise ValueError("timeout_seconds must be positive and at most 300")
        if not 0 <= min_confidence <= 1:
            raise ValueError("min_confidence must be between zero and one")
        self.enabled = enabled
        self.timeout_seconds = timeout_seconds
        self.min_confidence = min_confidence
        self.cpu_only = cpu_only
        self.cache_dir = cache_dir

    def read_candidates(self, image_path: str) -> list[UiElement]:
        """Read lower-confidence candidates for explicit semantic review.

        The default locating threshold stays unchanged. Callers retain candidate
        confidence and bind any supplementary reading to the saved screenshot.
        """
        reader = copy.copy(self)
        reader.min_confidence = min(self.min_confidence, 0.25)
        return reader.recognize(image_path)

    def recognize_with_hints(self, image_path: str, hints: list[str]) -> list[UiElement]:
        reader = copy.copy(self)
        reader._token_hints = sorted({hint for hint in hints if 0 < len(hint) <= 128})[:256]
        return reader.recognize(image_path)

    def read_region_candidates(
        self, image_path: str, region, *, hints: list[str] | None = None
    ) -> list[UiElement]:
        """Read a crop at native pixel density and offset boxes to the screenshot."""
        if not self.enabled:
            return []
        from PIL import Image

        with Image.open(image_path) as original:
            width, height = original.size
            left, top = int(width * region.left), int(height * region.top)
            right, bottom = math.ceil(width * region.right), math.ceil(height * region.bottom)
            cropped = original.crop((left, top, right, bottom))
            with tempfile.TemporaryDirectory(prefix="phone-agent-ocr-region-") as directory:
                image = Path(directory) / "region.png"
                cropped.save(image)
                if hints is None:
                    elements = self.read_candidates(str(image))
                else:
                    reader = copy.copy(self)
                    reader.min_confidence = min(self.min_confidence, 0.25)
                    elements = reader.recognize_with_hints(str(image), hints)
        return [
            e.model_copy(
                update={
                    "bounds": Rect(
                        left=e.bounds.left + left,
                        top=e.bounds.top + top,
                        right=e.bounds.right + left,
                        bottom=e.bounds.bottom + top,
                    )
                }
            )
            for e in elements
        ]

    def recognize(self, image_path: str) -> list[UiElement]:
        if not self.enabled:
            return []
        if platform.system() != "Darwin":
            raise AgentError("E_OCR_DEPENDENCY_UNAVAILABLE", "Apple Vision OCR requires macOS 12 or later")
        image = Path(image_path).resolve()
        if not image.is_file():
            raise AgentError("E_OCR_IMAGE_UNAVAILABLE", "OCR requires a local image file", path=str(image))
        executable = (
            _vision_executable() if self.cache_dir is None else _vision_executable(cache_dir=self.cache_dir)
        )
        with timed("ocr.recognize"):
            return self._recognize(executable, image)

    def _recognize(self, executable: Path, image: Path) -> list[UiElement]:
        with timed("ocr.process") as span:
            details = None
            if span is not None:
                details = span["details"] = {
                    "binary_path": str(executable.resolve()),
                    "binary_sha256": None,
                    "requested_profile": {
                        "cpu_only": self.cpu_only,
                        "recognition_level": "accurate",
                        "request_revision": 2,
                        "recognition_languages": ["zh-Hans", "en-US"],
                        "uses_language_correction": False,
                        "minimum_text_height": 0.005,
                    },
                }
                try:
                    with executable.open("rb") as binary:
                        details["binary_sha256"] = hashlib.file_digest(binary, "sha256").hexdigest()
                except OSError:
                    pass  # Diagnostics must not prevent execution of a usable helper.
            return self._process(executable, image, details)

    def _process(self, executable: Path, image: Path, details: dict | None) -> list[UiElement]:
        try:
            command = [str(executable), str(image)]
            hints = getattr(self, "_token_hints", [])
            if hints or not self.cpu_only:
                command.append(json.dumps(hints, ensure_ascii=False))
            if not self.cpu_only:
                command.append(json.dumps({"cpu_only": False}))
            started = time.perf_counter()
            try:
                process = subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=read_timeout(self.timeout_seconds),
                    check=False,
                )
            finally:
                if details is not None:
                    details["subprocess_wall_ms"] = round((time.perf_counter() - started) * 1000, 3)
        except subprocess.TimeoutExpired as exc:
            raise AgentError(
                "E_OCR_TIMEOUT",
                "Apple Vision OCR exceeded its time limit",
                timeout_seconds=self.timeout_seconds,
            ) from exc
        except OSError as exc:
            raise AgentError(
                "E_OCR_DEPENDENCY_UNAVAILABLE", "Could not run Apple Vision OCR executable", reason=str(exc)
            ) from exc
        if process.returncode:
            code = "E_OCR_FAILED"
            try:
                failure = json.loads(process.stderr)
                if isinstance(failure, dict) and failure.get("error") in {
                    "E_OCR_DEPENDENCY_UNAVAILABLE",
                    "E_OCR_IMAGE_UNAVAILABLE",
                }:
                    code = failure["error"]
            except (ValueError, TypeError):
                pass
            raise AgentError(
                code,
                "Apple Vision OCR process failed",
                returncode=process.returncode,
                stderr=process.stderr[-4000:],
            )
        if details is not None:
            status, metrics = _vision_metrics(process.stderr)
            details["native_metrics_status"] = status
            if metrics is not None:
                details["native_metrics"] = metrics
        try:
            started = time.perf_counter()
            try:
                payload = json.loads(process.stdout)
            finally:
                if details is not None:
                    details["json_parse_ms"] = round((time.perf_counter() - started) * 1000, 3)
            if payload["coordinate_space"] != "image_px_top_left":
                raise ValueError("Unexpected OCR coordinate space")
            width, height = payload["image_width"], payload["image_height"]
            if (
                type(width) is not int
                or type(height) is not int
                or width <= 0
                or height <= 0
                or not isinstance(payload["observations"], list)
            ):
                raise ValueError("Invalid OCR image dimensions or observations")
            elements = []
            for record in payload["observations"]:
                text, score = record["text"], record["confidence"]
                box = record["bounds"]
                if (
                    not isinstance(text, str)
                    or not isinstance(box, list)
                    or len(box) != 4
                    or any(type(v) not in (int, float) or not math.isfinite(v) for v in [score, *box])
                    or not 0 <= score <= 1
                ):
                    raise ValueError("Invalid OCR text, confidence or bounds")
                left, top, right, bottom = box
                if not (0 <= left < right <= width and 0 <= top < bottom <= height):
                    raise ValueError("OCR bounds are outside the screenshot")
                if not text.strip() or score < self.min_confidence:
                    continue
                elements.append(
                    UiElement(
                        text=text,
                        bounds=Rect(left=left, top=top, right=right, bottom=bottom),
                        source="T1",
                        confidence=score,
                    )
                )
            return elements
        except (KeyError, TypeError, ValueError) as exc:
            raise AgentError(
                "E_OCR_RESULT_INVALID", "Invalid Apple Vision OCR result", reason=str(exc)
            ) from exc


class PaddleOCRBackend:
    """Construction is cheap; imports/model loading occur on enabled first use."""

    def __init__(self, *, enabled: bool = False, lang: str = "ch", min_confidence: float = 0.5):
        if not 0 <= min_confidence <= 1:
            raise ValueError("min_confidence must be between zero and one")
        self.enabled = enabled
        self.lang = lang
        self.min_confidence = min_confidence
        self._engine = None
        self._load_error: AgentError | None = None

    def _load(self):
        if self._load_error is not None:
            raise self._load_error
        if self._engine is None:
            try:
                importlib.import_module("paddle")
                module = importlib.import_module("paddleocr")
            except (ImportError, OSError) as exc:
                self._load_error = AgentError(
                    "E_OCR_DEPENDENCY_UNAVAILABLE",
                    "Enabled OCR requires importable paddlepaddle and paddleocr packages",
                    platform=platform.system(),
                    architecture=platform.machine(),
                    reason=str(exc),
                )
                raise self._load_error from exc
            try:
                self._engine = module.PaddleOCR(
                    lang=self.lang,
                    device="cpu",
                    use_doc_orientation_classify=False,
                    use_doc_unwarping=False,
                    use_textline_orientation=False,
                )
            except Exception as exc:
                self._load_error = AgentError("E_OCR_INITIALIZATION_FAILED", str(exc))
                raise self._load_error from exc
        return self._engine

    def recognize(self, image_path: str) -> list[UiElement]:
        if not self.enabled:
            return []
        image = Path(image_path)
        if not image.is_file():
            raise AgentError("E_OCR_IMAGE_UNAVAILABLE", "OCR requires a local image file", path=str(image))
        engine = self._load()
        elements: list[UiElement] = []
        try:
            for result in engine.predict(str(image)):
                payload = result
                if not isinstance(payload, Mapping):
                    payload = payload.json
                if "res" in payload:
                    payload = payload["res"]
                texts = payload.get("rec_texts", [])
                scores = payload.get("rec_scores", [])
                boxes = payload.get("rec_boxes")
                if boxes is None:
                    polygons = payload.get("rec_polys", [])
                    boxes = [
                        [
                            min(p[0] for p in polygon),
                            min(p[1] for p in polygon),
                            max(p[0] for p in polygon),
                            max(p[1] for p in polygon),
                        ]
                        for polygon in polygons
                    ]
                if len(texts) != len(scores) or len(texts) != len(boxes):
                    raise ValueError("OCR text, score and box counts differ")
                for text, score, box in zip(texts, scores, boxes, strict=True):
                    score = float(score)
                    left, top, right, bottom = map(float, box)
                    if (
                        not text
                        or not math.isfinite(score)
                        or not self.min_confidence <= score <= 1
                        or not all(math.isfinite(v) for v in (left, top, right, bottom))
                        or right <= left
                        or bottom <= top
                    ):
                        continue
                    elements.append(
                        UiElement(
                            text=str(text),
                            bounds=Rect(left=left, top=top, right=right, bottom=bottom),
                            source="T1",
                            confidence=score,
                        )
                    )
        except AgentError:
            raise
        except Exception as exc:
            raise AgentError("E_OCR_FAILED", "OCR prediction failed", reason=str(exc)) from exc
        return elements


def create_ocr_backend(name: str) -> OCRBackend:
    backend = {"rapidocr": RapidOCRBackend, "macos_vision": MacVisionOCRBackend, "paddle": PaddleOCRBackend}
    return backend[name](enabled=True)
