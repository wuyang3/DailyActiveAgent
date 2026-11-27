from __future__ import annotations

import re
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

Tier = Literal["T0", "T1", "T4"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Rect(Model):
    left: float
    top: float
    right: float
    bottom: float

    @model_validator(mode="after")
    def ordered(self):
        if self.right < self.left or self.bottom < self.top:
            raise ValueError("rectangle edges are reversed")
        return self

    @property
    def center(self) -> tuple[float, float]:
        return ((self.left + self.right) / 2, (self.top + self.bottom) / 2)


class NormalizedRegion(Rect):
    @model_validator(mode="after")
    def normalized(self):
        if not (0 <= self.left < self.right <= 1 and 0 <= self.top < self.bottom <= 1):
            raise ValueError("region must have positive normalized bounds within 0..1")
        return self


class Locator(Model):
    strategy: Literal["text", "resource_id", "content_desc", "ocr"]
    value: str = Field(min_length=1)
    region: NormalizedRegion | None = None
    relative_offset: tuple[float, float] | None = None
    text_match: Literal["exact", "contains", "regex"] = "exact"

    @field_validator("relative_offset", mode="before")
    @classmethod
    def json_offset(cls, value):
        # MCP/JSON represents the fixed pair as an array, including strict inputs.
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def matching_constraints(self):
        if self.strategy == "resource_id":
            if self.text_match != "exact":
                raise ValueError("resource_id locators require exact matching")
            if self.region is not None:
                raise ValueError("region is only valid for text, content_desc and OCR locators")
        if self.text_match != "exact" and not self.value.strip():
            raise ValueError("contains and regex require a nonempty text pattern")
        if self.text_match == "regex":
            _validate_regex(self.value)
        if self.relative_offset is not None and self.strategy != "ocr":
            raise ValueError("relative_offset is only valid for OCR locators")
        if self.relative_offset is not None and any(abs(value) > 10 for value in self.relative_offset):
            raise ValueError("relative_offset must be within ten anchor widths/heights")
        return self


def _validate_regex(pattern: str) -> None:
    try:
        re.compile(pattern)
    except (re.error, OverflowError) as exc:
        raise ValueError(f"invalid regular expression: {exc}") from exc


class ImageGuard(Model):
    region: NormalizedRegion
    sha256: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")
    purpose: Literal["page", "target"]


class LocatorConditions(Model):
    page_id: str
    page_fingerprint: str
    screen_width: int = Field(gt=0)
    screen_height: int = Field(gt=0)
    orientation: Literal["portrait", "landscape"] = "portrait"
    scroll_position: str | int | None = None
    keyboard_open: bool | None = None
    layout_signature: str | None = None
    guard: Literal["legacy", "structure", "image"] = "legacy"
    signature_source: Literal["T0", "T1"] | None = None
    image_guards: list[ImageGuard] = Field(default_factory=list)

    @model_validator(mode="after")
    def guard_requirements(self):
        if self.guard == "structure":
            if self.signature_source != "T0" or not (self.layout_signature or "").strip():
                raise ValueError(
                    "structure guard requires signature_source=T0 and a nonempty layout_signature"
                )
        elif self.guard == "image":
            page_regions = {
                (guard.region.left, guard.region.top, guard.region.right, guard.region.bottom)
                for guard in self.image_guards
                if guard.purpose == "page"
            }
            if (
                self.keyboard_open is None
                or len(page_regions) < 2
                or not any(guard.purpose == "target" for guard in self.image_guards)
            ):
                raise ValueError(
                    "image guard requires keyboard_open, two distinct page regions and a target region"
                )
        return self


class CachedCoordinate(Model):
    x: float
    y: float
    conditions: LocatorConditions
    verified_at: str
    stale: bool = False


class PageDetection(Model):
    key_elements: list[Locator] = Field(min_length=1)
    title_pattern: str | None = None
    priority: int = 0
    minimum_anchors: Literal[1, 2] = 2

    @model_validator(mode="after")
    def unshifted_anchors(self):
        if len(self.key_elements) < self.minimum_anchors:
            raise ValueError("minimum_anchors exceeds configured key_elements")
        if any(locator.relative_offset is not None for locator in self.key_elements):
            raise ValueError("page detection locators cannot use relative_offset")
        return self


class StateVerificationParams(Model):
    field: Literal["keyboard_open", "app_package"]


class T0VerificationParams(Model):
    pass


class T1VerificationParams(Model):
    region_ref: str | None = None

    @field_validator("region_ref")
    @classmethod
    def valid_reference(cls, value):
        return _verification_identifier(value) if value is not None else None


class ImageVerificationParams(Model):
    reference_ref: str

    @field_validator("reference_ref")
    @classmethod
    def valid_reference(cls, value):
        return _verification_identifier(value)


class AgentVisionVerificationParams(Model):
    pass


class StateVerificationSpec(Model):
    method: Literal["state"]
    params: StateVerificationParams


class T0VerificationSpec(Model):
    method: Literal["T0"]
    params: T0VerificationParams


class T1VerificationSpec(Model):
    method: Literal["T1"]
    params: T1VerificationParams


class PagePolicyVerificationSpec(Model):
    method: Literal["page_policy"]
    params: T1VerificationParams = Field(default_factory=T1VerificationParams)


class ImageVerificationSpec(Model):
    method: Literal["image"]
    params: ImageVerificationParams


class AgentVisionVerificationSpec(Model):
    method: Literal["agent_vision"]
    params: AgentVisionVerificationParams


class ImageChangeVerificationSpec(Model):
    """Pixel change evidence for exploration, without a page reference asset."""

    method: Literal["image_change"]
    params: T0VerificationParams = Field(default_factory=T0VerificationParams)


VerificationSpec = Annotated[
    StateVerificationSpec
    | T0VerificationSpec
    | T1VerificationSpec
    | PagePolicyVerificationSpec
    | ImageVerificationSpec
    | ImageChangeVerificationSpec
    | AgentVisionVerificationSpec,
    Field(discriminator="method"),
]


def _verification_identifier(value: str) -> str:
    if (
        not value
        or value != value.strip()
        or value in {".", ".."}
        or any(char in value for char in "/\\:")
        or any(ord(char) < 32 for char in value)
    ):
        raise ValueError("verification binding/reference must be a single nonempty identifier")
    return value


class VerificationConditions(Model):
    screen_width: int = Field(gt=0, strict=True)
    screen_height: int = Field(gt=0, strict=True)
    orientation: Literal["portrait", "landscape"]
    page_fingerprint: str = Field(min_length=1)
    keyboard_open: bool = Field(strict=True)
    layout_signature: str | None = None
    scroll_position: Annotated[str, Field(strict=True)] | Annotated[int, Field(strict=True)] | None = None

    @field_validator("page_fingerprint", "layout_signature", "scroll_position")
    @classmethod
    def nonempty_condition(cls, value):
        if isinstance(value, str) and not value.strip():
            raise ValueError("declared verification conditions must be nonempty")
        return value


VerificationBounds = tuple[
    Annotated[int, Field(strict=True, ge=0)],
    Annotated[int, Field(strict=True, ge=0)],
    Annotated[int, Field(strict=True, ge=0)],
    Annotated[int, Field(strict=True, ge=0)],
]


class VerificationPatch(Model):
    purpose: Literal["page", "target"]
    bounds: VerificationBounds
    sha256: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")

    @model_validator(mode="after")
    def positive_bounds(self):
        left, top, right, bottom = self.bounds
        if left >= right or top >= bottom:
            raise ValueError("verification patch must have positive pixel bounds")
        return self


class _VerificationAsset(Model):
    page_id: str
    element_id: str | None = None
    conditions: VerificationConditions
    evidence_refs: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)

    @field_validator("page_id", "element_id")
    @classmethod
    def valid_binding(cls, value):
        return _verification_identifier(value) if value is not None else None

    @field_validator("evidence_refs")
    @classmethod
    def nonempty_evidence(cls, values):
        if any(not value.strip() for value in values):
            raise ValueError("verification evidence references must be nonempty")
        return values

    def _check_bounds(self, bounds: VerificationBounds):
        left, top, right, bottom = bounds
        if not (
            0 <= left < right <= self.conditions.screen_width
            and 0 <= top < bottom <= self.conditions.screen_height
        ):
            raise ValueError("verification bounds must fit the declared screen dimensions")


class VerificationRegion(_VerificationAsset):
    kind: Literal["ocr_region"]
    bounds: VerificationBounds

    @model_validator(mode="after")
    def bounded_region(self):
        self._check_bounds(self.bounds)
        return self


class ExactImageComparison(Model):
    mode: Literal["exact"] = "exact"


class StructureImageComparison(Model):
    mode: Literal["structure"] = "structure"
    algorithm: Literal["edge_runs_v2"]
    edge_threshold: float = Field(gt=0, le=1)
    min_edge_density: float = Field(gt=0, le=1)
    max_missing_edge_ratio: float = Field(ge=0, lt=1)
    max_extra_edge_ratio: float = Field(ge=0, lt=1)
    geometry_tolerance_px: int = Field(strict=True, ge=0)


ImageComparison = Annotated[ExactImageComparison | StructureImageComparison, Field(discriminator="mode")]


class VerificationImageReference(_VerificationAsset):
    kind: Literal["image_reference"]
    patches: list[VerificationPatch] = Field(min_length=2)
    comparison: ImageComparison = Field(default_factory=ExactImageComparison)

    @model_validator(mode="after")
    def bound_patches(self):
        for patch in self.patches:
            self._check_bounds(patch.bounds)
            if self.comparison.mode == "structure":
                left, top, right, bottom = patch.bounds
                if 2 * self.comparison.geometry_tolerance_px + 1 > min(right - left, bottom - top):
                    raise ValueError("edge tolerance must fit every reference patch")
        page_bounds = {patch.bounds for patch in self.patches if patch.purpose == "page"}
        if len(page_bounds) < 2:
            raise ValueError("image reference requires two distinct page patches")
        has_target = any(patch.purpose == "target" for patch in self.patches)
        if self.element_id is not None and not has_target:
            raise ValueError("element image reference requires a target patch")
        if self.element_id is None and has_target:
            raise ValueError("target patches require an explicit element binding")
        return self


VerificationAsset = Annotated[VerificationRegion | VerificationImageReference, Field(discriminator="kind")]


class ElementSpec(Model):
    element_id: str
    description: str = ""
    locators: list[Locator]
    role: str | None = None
    coordinate_learning: Literal["off", "fixed", "repeat"] = "off"
    verification: VerificationSpec | None = None


class BackGuard(Model):
    screen_width: int = Field(gt=0)
    screen_height: int = Field(gt=0)
    orientation: Literal["portrait"] = "portrait"
    max_frame_probes: int = Field(default=1, ge=1, le=2)
    semantic_fallback: bool = False
    ignored_regions: list[NormalizedRegion] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def narrow_regions(self):
        regions = [
            tuple(Decimal(str(value)) for value in (r.left, r.top, r.right, r.bottom))
            for r in self.ignored_regions
        ]
        if len(set(regions)) != len(regions):
            raise ValueError("back_guard ignored_regions must be distinct")
        area = sum((right - left) * (bottom - top) for left, top, right, bottom in regions)
        if area > Decimal("0.10"):
            raise ValueError("back_guard ignored_regions total area must be at most 0.10")
        return self


class Page(Model):
    page_id: str
    detection: PageDetection
    elements: list[ElementSpec]
    back_guard: BackGuard | None = None
    verification: VerificationSpec | None = None
    interruption: Literal["overlay", "verification"] | None = None

    @model_validator(mode="after")
    def ordinary_page_anchors(self):
        if self.interruption is None and (
            self.detection.minimum_anchors != 2 or len(self.detection.key_elements) < 2
        ):
            raise ValueError("ordinary pages require minimum_anchors=2 and at least two key_elements")
        return self


class UIFile(Model):
    schema_version: str = "1.0"
    app_id: str
    app_package: str | None = None
    pages: list[Page] = Field(default_factory=list)


class AppOverride(Model):
    default_locator_policy: list[Tier] | None = None
    page_locator_policy: dict[str, list[Tier]] = Field(default_factory=dict)
    locator_policy: dict[str, dict[str, list[Tier]]] = Field(default_factory=dict)
    locator_overrides: dict[str, dict[str, list[Locator]]] = Field(default_factory=dict)
    coordinate_overrides: dict[str, dict[str, CachedCoordinate]] = Field(default_factory=dict)
    verification_assets: dict[str, VerificationAsset] = Field(default_factory=dict)
    default_t0_dump_mode: Literal["normal", "compressed"] = "normal"
    page_t0_dump_mode: dict[str, Literal["normal", "compressed"]] = Field(default_factory=dict)


class DeviceFile(Model):
    schema_version: str = "1.0"
    device_id: str
    device_info: dict[str, Any] = Field(default_factory=dict)
    installed_apps: list[dict[str, Any]] = Field(default_factory=list)
    desktop_entries: dict[str, Any] = Field(default_factory=dict)
    overrides: dict[str, AppOverride] = Field(default_factory=dict)


class EffectiveLocators(Model):
    structural: list[Locator] = Field(default_factory=list)
    coordinate_fallback: CachedCoordinate | None = None
    order: list[Tier] = Field(default_factory=lambda: ["T0", "T1", "T4"])


class OCRSource(Model):
    """Identity and character offsets within one original OCR output line.

    ``char_indices`` maps each non-whitespace character of the element text to
    its zero-based codepoint offset in that original line, before hint spacing
    normalization. A fresh recognition ID separates independent reads/crops.
    """

    recognition_id: str = Field(min_length=1)
    line_index: int = Field(ge=0)
    char_indices: tuple[int, ...] = Field(min_length=1)
    derived: bool = False

    @field_validator("char_indices")
    @classmethod
    def ordered_characters(cls, value):
        if value[0] < 0 or any(left >= right for left, right in zip(value, value[1:])):
            raise ValueError("OCR character indices must be nonnegative and strictly increasing")
        return value


class UiElement(Model):
    text: str = ""
    resource_id: str = ""
    content_desc: str = ""
    bounds: Rect
    clickable: bool = False
    enabled: bool = True
    visible: bool = True
    focused: bool = False
    scrollable: bool = False
    checkable: bool | None = None
    checked: bool | None = None
    selected: bool | None = None
    source: Tier = "T0"
    confidence: float = 1.0
    ocr_source: OCRSource | None = None

    @model_validator(mode="after")
    def ocr_character_mapping(self):
        if self.ocr_source is not None and (
            self.source != "T1"
            or len(self.ocr_source.char_indices) != sum(not char.isspace() for char in self.text)
        ):
            raise ValueError("OCR source must map every non-whitespace character of a T1 element")
        return self

    @model_serializer(mode="wrap")
    def native_state_fields(self, handler):
        data = handler(self)
        for field in ("checkable", "checked", "selected", "ocr_source"):
            if data.get(field) is None:
                data.pop(field, None)
        return data


class Observation(Model):
    observation_id: str
    captured_at: float
    screen_width: int = Field(gt=0)
    screen_height: int = Field(gt=0)
    app_package: str | None = None
    orientation: Literal["portrait", "landscape"] = "portrait"
    elements: list[UiElement] = Field(default_factory=list)
    screenshot_ref: str | None = None
    xml_ref: str | None = None
    keyboard_open: bool | None = None
    scroll_signature: str | None = None
    layout_signature: str
    image_hash: str | None = None
    page_id: str | None = None
    device_generation: int = 1
    diagnostics: dict[str, Any] = Field(default_factory=dict)


class Target(Model):
    app_id: str
    page_id: str | None = None
    element_id: str | None = None
    text: str | None = None
    text_match: Literal["exact", "contains", "regex"] = "exact"
    index: int | None = Field(default=None, ge=0)
    coordinates: tuple[float, float] | None = None
    region: NormalizedRegion | None = None
    relative_offset: tuple[float, float] | None = None

    @model_validator(mode="after")
    def relative_anchor(self):
        if self.text is not None and self.text_match == "regex":
            _validate_regex(self.text)
        if self.relative_offset is not None:
            if self.coordinates is not None or not (self.element_id or self.text):
                raise ValueError("relative_offset requires a semantic anchor and no direct coordinates")
            if any(abs(value) > 10 for value in self.relative_offset):
                raise ValueError("relative_offset must be within ten anchor widths/heights")
        return self


class DesktopApproach(Model):
    page_anchors: list[str] = Field(min_length=2)
    direction: Literal["left", "right"]
    verified_action: str

    @model_validator(mode="after")
    def structural_anchors(self):
        anchors = {anchor.strip() for anchor in self.page_anchors}
        if (
            "" in anchors
            or len(anchors) != len(self.page_anchors)
            or any(anchor != anchor.strip() for anchor in self.page_anchors)
            or not self.verified_action.strip()
        ):
            raise ValueError("Desktop approach requires distinct anchors and a verified action reference")
        return self


class DesktopEntry(Model):
    schema_version: Literal["1.0"] = "1.0"
    app_package: str = Field(min_length=1)
    launcher_app_id: str = Field(min_length=1)
    launcher_page_id: str = Field(min_length=1)
    page_anchors: list[str]
    folder_target: Target | None = None
    folder_page_id: str | None = None
    icon_target: Target
    verified_actions: dict[str, str]
    approaches: list[DesktopApproach] = Field(default_factory=list)

    @model_validator(mode="after")
    def structural_route(self):
        labels = [self.app_package, self.launcher_app_id, self.launcher_page_id, *self.page_anchors]
        if self.folder_page_id is not None:
            labels.append(self.folder_page_id)
        if any(not value.strip() for value in labels):
            raise ValueError("Desktop entry identifiers and anchors must be nonempty")
        if (self.folder_target is None) != (self.folder_page_id is None):
            raise ValueError("folder_target and folder_page_id must be supplied together")
        for target, page_id in (
            (self.folder_target, self.launcher_page_id),
            (self.icon_target, self.folder_page_id or self.launcher_page_id),
        ):
            if target is None:
                continue
            if target.coordinates is not None:
                raise ValueError("Desktop entry targets must use structural locators")
            if target.app_id != self.launcher_app_id or target.page_id != page_id:
                raise ValueError("Desktop entry target must address its declared launcher page")
            if not (
                (target.element_id and target.element_id.strip()) or (target.text and target.text.strip())
            ):
                raise ValueError("Desktop entry target requires element_id or text")
        if any(not key.strip() or not value.strip() for key, value in self.verified_actions.items()):
            raise ValueError("verified_actions must contain nonempty action and evidence references")
        return self


class Origin(Model):
    observation_id: str
    device_generation: int
    action_type: str = "tap"


class ExpectedChange(Model):
    type: Literal[
        "text_present",
        "element_present",
        "element_absent",
        "element_focused",
        "element_state",
        "page_id",
        "app_package",
        "text_equals",
        "changed",
        "any_of",
        "number_delta",
        "keyboard_state",
    ]
    value: str | None = None
    target: Target | None = None
    state: Literal["checked", "selected"] | None = None
    timeout_ms: int = Field(default=3000, ge=0, le=30000)
    alternatives: list[ExpectedChange] = Field(default_factory=list, max_length=8)

    @model_serializer(mode="wrap")
    def optional_state_field(self, handler):
        data = handler(self)
        if self.state is None:
            data.pop("state", None)
        return data

    @model_validator(mode="after")
    def bounded_conditions(self):
        if self.type == "any_of":
            if len(self.alternatives) < 2:
                raise ValueError("any_of requires at least two alternatives")
        elif self.alternatives:
            raise ValueError("alternatives are only valid for any_of")
        if self.type == "number_delta":
            if self.target is None or re.fullmatch(r"[+-]?[0-9]+", self.value or "") is None:
                raise ValueError("number_delta requires a target and an ASCII decimal integer value")
        if self.type == "keyboard_state" and self.value not in {"open", "closed"}:
            raise ValueError("keyboard_state requires value=open or value=closed")
        if self.type == "element_state":
            if self.target is None or self.state is None or self.value not in {"true", "false"}:
                raise ValueError(
                    "element_state requires a target, state=checked|selected and value=true|false"
                )
        elif self.state is not None:
            raise ValueError("state is only valid for element_state")
        return self

    @property
    def has_field_target(self) -> bool:
        return self.target is not None and (
            self.target.element_id is not None or self.target.text is not None
        )


class ActionRequest(Model):
    """Device coordinates and explicit gesture end require a same-source origin."""

    action_type: Literal["tap", "long_press", "swipe", "scroll", "type_text", "press_key"]
    target: Target
    origin: Origin | None = Field(
        default=None,
        description="Required when target.coordinates or end is supplied; action_type must match the "
        "actual action (scroll for the swipe convenience tool). Existing origins remain subject to "
        "Runtime source validity checks.",
    )
    expected_change: ExpectedChange | None = None
    text: str | None = None
    clear_first: bool = False
    focus_first: bool = True
    key: str | None = None
    direction: Literal["up", "down", "left", "right"] | None = Field(
        default=None, description="Direction for a proportional gesture. Explicit coordinates require end."
    )
    end: tuple[float, float] | None = Field(
        default=None, description="Explicit device-pixel gesture endpoint; requires origin."
    )
    duration_ms: int | None = Field(default=None, ge=50, le=10000)
    session_id: str | None = None
    session_generation: int | None = None
    trial_id: str | None = None
    step_id: str | None = None

    @model_validator(mode="after")
    def relative_action(self):
        from phone_agent.common.action_validation import require_action_origin, require_gesture_end

        require_gesture_end(self.target, self.action_type, self.end)
        require_action_origin(self)
        if self.target.relative_offset is not None and self.action_type not in {
            "tap",
            "long_press",
            "type_text",
        }:
            raise ValueError("relative_offset is only valid for tap, long_press and type_text")
        return self


class ActionBatchRequest(Model):
    actions: list[ActionRequest] = Field(min_length=1, max_length=10, strict=True)

    @field_validator("actions", mode="before")
    @classmethod
    def revalidate_requests(cls, value):
        if isinstance(value, list):
            return [action.model_dump() if isinstance(action, ActionRequest) else action for action in value]
        return value

    @model_validator(mode="after")
    def required_postconditions(self):
        for index, action in enumerate(self.actions):
            if action.expected_change is None:
                raise ValueError(f"actions[{index}] requires expected_change")
        return self


class LearningUpdate(Model):
    action_id: str
    app_id: str
    page_id: str
    element_id: str
    coordinate: CachedCoordinate | None = None
    order: list[Tier] | None = None
    stale: bool | None = None
