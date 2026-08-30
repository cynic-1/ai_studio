from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from h3_capabilities import (
    MAX_DURATION, MAX_REF_AUDIOS, MAX_REF_IMAGES, MAX_REF_VIDEOS, MIN_DURATION,
    validate_request,
)


ProjectKind = Literal["single_clip", "reference", "story", "continuation", "library"]
TaskStatus = Literal[
    "queued", "preparing", "needs_input", "waiting_engine", "running",
    "postprocessing", "paused", "succeeded", "failed", "cancel_requested", "cancelled",
]


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    kind: ProjectKind
    template: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("名称不能为空")
        return value


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    status: str | None = None
    config: dict[str, Any] | None = None
    document: dict[str, Any] | None = None

    @field_validator("name")
    @classmethod
    def strip_optional_name(cls, value: str | None) -> str | None:
        if value is None:
            return value
        value = value.strip()
        if not value:
            raise ValueError("名称不能为空")
        return value


class ProjectOut(BaseModel):
    id: str
    name: str
    kind: str
    status: str
    cover_asset_id: str | None = None
    legacy_type: str | None = None
    legacy_id: str | None = None
    config: dict[str, Any]
    document: dict[str, Any]
    created_at: float
    updated_at: float


class TimelinePatch(BaseModel):
    version: int = Field(ge=1)
    clips: list[dict[str, Any]]
    subtitle: dict[str, Any] = Field(default_factory=dict)
    bgm: dict[str, Any] = Field(default_factory=dict)
    export: dict[str, Any] = Field(default_factory=dict)


class PromptOptimizeInput(BaseModel):
    mode: Literal["t2v", "i2v", "i2v_ref", "l2v", "fl2v", "fl2v_ref", "r2v"] = "t2v"
    prompt: str = Field(min_length=1)
    duration: float = Field(default=7.3, ge=MIN_DURATION, le=MAX_DURATION)
    first_frame: bool = False
    last_frame: bool = False
    ref_images: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_REF_IMAGES)
    ref_videos: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_REF_VIDEOS)
    ref_audios: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_REF_AUDIOS)


class VideoGenerateInput(BaseModel):
    mode: Literal["t2v", "i2v", "i2v_ref", "l2v", "fl2v", "fl2v_ref", "r2v"] = "t2v"
    prompt: str = Field(min_length=1)
    width: int = Field(default=1152, ge=256, le=4096)
    height: int = Field(default=640, ge=256, le=4096)
    duration: float = Field(default=7.3, ge=MIN_DURATION, le=MAX_DURATION)
    steps: int = Field(default=12, ge=1, le=100)
    seed: int | Literal["random"] = "random"
    first_frame: str | None = None
    last_frame: str | None = None
    ref_images: list[str] = Field(default_factory=list, max_length=MAX_REF_IMAGES)
    ref_videos: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_REF_VIDEOS)
    ref_audios: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_REF_AUDIOS)
    ref_image_size: str = "match"

    @model_validator(mode="after")
    def validate_h3_inputs(self):
        result = validate_request(
            mode=self.mode, duration=self.duration,
            first_frame=bool(self.first_frame), last_frame=bool(self.last_frame),
            ref_images=len(self.ref_images), ref_videos=len(self.ref_videos),
            ref_audios=len(self.ref_audios),
        )
        if not result["valid"]:
            raise ValueError("；".join(item["message"] for item in result["errors"]))
        return self


class H3PromptValidateInput(BaseModel):
    mode: Literal["t2v", "i2v", "i2v_ref", "l2v", "fl2v", "fl2v_ref", "r2v"] = "t2v"
    prompt: str = Field(min_length=1, max_length=100000)
    duration: float = Field(default=7.3, ge=MIN_DURATION, le=MAX_DURATION)
    ref_images: int = Field(default=0, ge=0, le=MAX_REF_IMAGES)
    ref_videos: int = Field(default=0, ge=0, le=MAX_REF_VIDEOS)
    ref_audios: int = Field(default=0, ge=0, le=MAX_REF_AUDIOS)


class StoryAnalyzeInput(BaseModel):
    novel: str = Field(min_length=1)
    style_preset: str = Field(min_length=1)
    style_string: str = ""
    content_mode: str = "normal"
    resolution: tuple[int, int] = (1152, 640)
    steps: int = Field(default=12, ge=1, le=100)
    speech_cps: float = Field(default=3.2, ge=2, le=5)

    @field_validator("resolution")
    @classmethod
    def validate_resolution(cls, value: tuple[int, int]) -> tuple[int, int]:
        if len(value) != 2 or any(not 256 <= int(side) <= 4096 for side in value):
            raise ValueError("分辨率宽高必须在 256–4096 像素之间")
        return int(value[0]), int(value[1])


class StoryOperationInput(BaseModel):
    shot_ids: list[str] = Field(default_factory=list)
    force: bool = False
    quality: Literal["draft", "final"] = "final"


class StoryQaRescanInput(BaseModel):
    include_shots: bool = True


class AssetGenerateInput(BaseModel):
    kind: Literal["character", "location", "prop", "all"] = "all"
    target_id: str | None = None
    kinds: list[str] = Field(default_factory=list)
    force: bool = False
    extra: str = ""
    prompt_override: str = Field(default="", max_length=50000)
    reference_ids: list[str] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def validate_target_id(self):
        if self.kind != "all" and not self.target_id:
            raise ValueError("单项资产生成需要 target_id")
        return self


class TimelineRenderInput(BaseModel):
    preview: bool = False


class ShotPromptAdjustInput(BaseModel):
    shot_id: str = Field(min_length=1, max_length=120)
    instruction: str = Field(min_length=1, max_length=4000)


class ShotRegenerateInput(BaseModel):
    shot_id: str = Field(min_length=1, max_length=120)
    prompt_zh: str = Field(min_length=1, max_length=50000)
    quality: Literal["draft", "final"] = "final"


class ShotKeyframeGenerateInput(BaseModel):
    shot_id: str = Field(min_length=1, max_length=120)
    force: bool = True


TaskInput = Annotated[
    PromptOptimizeInput | VideoGenerateInput | StoryAnalyzeInput | StoryOperationInput |
    TimelineRenderInput | ShotPromptAdjustInput | ShotRegenerateInput |
    ShotKeyframeGenerateInput | StoryQaRescanInput,
    Field(union_mode="left_to_right"),
]


class TaskCreate(BaseModel):
    operation: Literal[
        "prompt.optimize", "video.generate", "story.analyze", "shots.plan",
        "shots.generate", "shots.anchors", "asset.generate", "timeline.render",
        "shot.prompt.adjust", "shot.regenerate", "shot.keyframe.generate",
        "story.consistency.audit", "story.consistency.repair", "story.qa.rescan",
    ]
    inputs: dict[str, Any] = Field(default_factory=dict)
    config_overrides: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, max_length=128)

    @field_validator("inputs")
    @classmethod
    def validate_inputs(cls, value, info):
        operation = info.data.get("operation")
        model = {
            "prompt.optimize": PromptOptimizeInput,
            "video.generate": VideoGenerateInput,
            "story.analyze": StoryAnalyzeInput,
            "shots.plan": StoryOperationInput,
            "shots.generate": StoryOperationInput,
            "shots.anchors": StoryOperationInput,
            "asset.generate": AssetGenerateInput,
            "timeline.render": TimelineRenderInput,
            "shot.prompt.adjust": ShotPromptAdjustInput,
            "shot.regenerate": ShotRegenerateInput,
            "shot.keyframe.generate": ShotKeyframeGenerateInput,
            "story.consistency.audit": StoryOperationInput,
            "story.consistency.repair": StoryOperationInput,
            "story.qa.rescan": StoryQaRescanInput,
        }.get(operation)
        return model.model_validate(value).model_dump() if model else value


class ConfigProfilePut(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    scope: Literal["system", "user", "project", "preset"]
    project_id: str | None = None
    version: int | None = None
    config: dict[str, Any]
    # When true the payload is a partial patch and is deep-merged into the
    # stored profile instead of replacing it. The settings UI uses this so it
    # can submit only the keys the user actually touched, rather than baking the
    # whole effective config (system defaults included) into a personal copy.
    merge: bool = False
    # Dotted paths to REMOVE from the stored profile, e.g. ["export.crf"].
    # A patch alone can never express "stop overriding this, inherit again",
    # and ``null`` is a legitimate config value here (provider_id: null means
    # "use the active provider"), so unsetting needs its own channel.
    unset: list[str] = Field(default_factory=list, max_length=200)
