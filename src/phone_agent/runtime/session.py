from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from phone_agent.common.models import AppOverride, DeviceFile, Observation, UIFile
from phone_agent.runtime.observation_resources import OCRResources


@dataclass(frozen=True)
class SkillSnapshot:
    definition: dict
    function: Callable[[Any, dict], Awaitable[Any]] | None = None
    executable: Any = None


@dataclass
class Session:
    device_id: str
    device_config: DeviceFile
    session_id: str = field(default_factory=lambda: "session_" + uuid4().hex)
    generation: int = 1
    control_state: str = "agent_active"
    recording_active: bool = False
    app_identities: dict[str, str] = field(default_factory=dict)
    app_identity_diagnostics: list[dict] = field(default_factory=list)
    ui_cache: dict[str, UIFile] = field(default_factory=dict)
    observations: dict[str, Observation] = field(default_factory=dict)
    ocr_resources: dict[str, OCRResources] = field(default_factory=dict)
    effective_adjustments: dict[str, AppOverride] = field(default_factory=dict)
    persistence_dirty: dict[str, dict] = field(default_factory=dict)
    actions: dict[str, dict] = field(default_factory=dict)
    trial_overlays: dict[str, list[dict]] = field(default_factory=dict)
    verification_ui_adjustments: dict[str, UIFile] = field(default_factory=dict)
    verification_device_adjustments: dict[str, dict] = field(default_factory=dict)
    verification_persistence_dirty: dict[str, dict] = field(default_factory=dict)
    skill_cache: dict[str, SkillSnapshot] = field(default_factory=dict)
    skill_jobs: dict[str, Any] = field(default_factory=dict)
