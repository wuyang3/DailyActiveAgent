from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field

from phone_agent.common.errors import AgentError
from phone_agent.common.models import Model, Rect

InputMode = Literal["sdk", "uhid", "aoa"]


class DeviceConfig(Model):
    serial: str | None = None
    adb: str = "adb"
    uiautomator_endpoint: str | None = None
    read_timeout_seconds: float = Field(default=5, gt=0, le=60)


class WindowInsets(Model):
    """Measured window decorations, in logical desktop points."""

    left: float = Field(default=0, ge=0, allow_inf_nan=False)
    top: float = Field(default=0, ge=0, allow_inf_nan=False)
    right: float = Field(default=0, ge=0, allow_inf_nan=False)
    bottom: float = Field(default=0, ge=0, allow_inf_nan=False)


class WindowCalibration(Model):
    """Evidence for a newly launched scrcpy's initial aspect-preserving size."""

    method: Literal["scrcpy_initial_aspect"] = "scrcpy_initial_aspect"
    insets: WindowInsets
    screenshot_width: int = Field(gt=0)
    screenshot_height: int = Field(gt=0)
    bounds_width: float = Field(gt=0, allow_inf_nan=False)
    bounds_height: float = Field(gt=0, allow_inf_nan=False)
    device_width: int = Field(gt=0)
    device_height: int = Field(gt=0)
    calibrated_at: float = Field(ge=0, allow_inf_nan=False)


class WindowConfig(Model):
    pid: int | None = Field(default=None, gt=0)
    window_id: int | None = Field(default=None, gt=0)
    content_rect: Rect | None = None
    borderless: bool = False
    content_calibration: WindowCalibration | None = None


class MirrorConfig(Model):
    executable: str = "scrcpy"
    mouse_mode: InputMode | None = None
    keyboard_mode: InputMode | None = None
    max_fps: int = Field(default=15, ge=1, le=60)
    window_x: int = 16
    window_y: int = 60
    window_height: int = Field(default=720, gt=0, le=65535)
    borderless: bool = False
    macos_input_compat: bool = False


class DriverConfig(Model):
    executable: str = "cua-driver"
    transport: Literal["mcp", "cli"] = "mcp"
    timeout_seconds: float = Field(default=20, gt=0, le=120)


class PerceptionConfig(Model):
    ocr_enabled: bool = True
    ocr_backend: Literal["rapidocr", "paddle", "macos_vision"] = "rapidocr"


class RuntimeConfig(Model):
    jitter_pixels: int = Field(default=3, ge=0, le=12)
    minimum_interval_ms: int = Field(default=80, ge=0, le=5000)
    hold_min_ms: int = Field(default=60, ge=50, le=500)
    hold_max_ms: int = Field(default=120, ge=50, le=1000)
    verification_poll_ms: int = Field(default=250, ge=50, le=5000)


class AppConfig(Model):
    schema_version: Literal["1.0"] = "1.0"
    knowledge_root: str = "knowledge"
    device: DeviceConfig = Field(default_factory=DeviceConfig)
    window: WindowConfig = Field(default_factory=WindowConfig)
    mirror: MirrorConfig = Field(default_factory=MirrorConfig)
    driver: DriverConfig = Field(default_factory=DriverConfig)
    perception: PerceptionConfig = Field(default_factory=PerceptionConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)


def load_config(path: Path) -> AppConfig:
    try:
        config = AppConfig.model_validate(yaml.safe_load(path.read_text()) or {})
        for field in ("mirror", "driver", "device"):
            group = getattr(config, field)
            name = "adb" if field == "device" else "executable"
            executable = getattr(group, name)
            if "/" in executable and not Path(executable).is_absolute():
                group = group.model_copy(update={name: str(path.resolve().parent / executable)})
                config = config.model_copy(update={field: group})
        return config
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise AgentError("E_CONFIG", str(exc), path=str(path)) from exc


def save_config(path: Path, config: AppConfig) -> None:
    from os import replace
    from tempfile import NamedTemporaryFile

    with NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        yaml.safe_dump(config.model_dump(mode="json"), stream, allow_unicode=True, sort_keys=False)
        temporary = stream.name
    replace(temporary, path)
