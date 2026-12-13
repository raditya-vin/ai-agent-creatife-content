from typing import Literal

from pydantic import BaseModel, Field, model_validator


Platform = Literal["tiktok", "instagram"]


class WorkflowRequest(BaseModel):
    media_ids: list[str] = Field(min_length=1, max_length=4)
    platform: Platform
    brief: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def unique_media_ids(self):
        if len(set(self.media_ids)) != len(self.media_ids):
            raise ValueError("media_ids must not contain duplicates")
        return self


class GraphicBrief(BaseModel):
    headline: str = Field(min_length=1, max_length=100)
    subheadline: str = Field(default="", max_length=160)
    background_color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")
    text_color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")
    accent_color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")


class StoryboardScene(BaseModel):
    order: int = Field(ge=1)
    duration_seconds: int = Field(ge=1, le=60)
    visual_direction: str
    on_screen_text: str
    narration: str
    transition: str


class ContentPlan(BaseModel):
    concept: str
    target_audience: str
    theme: str
    platform: Platform
    format: str
    total_duration_seconds: int = Field(ge=1, le=180)
    scenes: list[StoryboardScene] = Field(min_length=1, max_length=8)
    graphic_brief: GraphicBrief

    @model_validator(mode="after")
    def validate_storyboard(self):
        if [scene.order for scene in self.scenes] != list(
            range(1, len(self.scenes) + 1)
        ):
            raise ValueError("Storyboard scene order must be sequential")
        if sum(scene.duration_seconds for scene in self.scenes) != self.total_duration_seconds:
            raise ValueError("Scene durations must add up to total_duration_seconds")
        return self


class CopywritingResult(BaseModel):
    title: str
    caption: str
    description: str
    call_to_action: str
    hashtags: list[str] = Field(min_length=1, max_length=30)


class SubtitleSegment(BaseModel):
    start_seconds: float = Field(ge=0)
    end_seconds: float = Field(gt=0)
    text: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_segment(self):
        if self.end_seconds <= self.start_seconds:
            raise ValueError("Subtitle end_seconds must be after start_seconds")
        return self


class AudioSubtitleResult(BaseModel):
    transcript: str
    transcript_kind: Literal["source_audio", "visual_voiceover"]
    voiceover_script: str
    subtitle_segments: list[SubtitleSegment] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_segment_order(self):
        previous_end = 0.0
        for segment in self.subtitle_segments:
            if segment.start_seconds < previous_end:
                raise ValueError("Subtitle segments must be ordered and non-overlapping")
            previous_end = segment.end_seconds
        return self

    def validate_duration(self, duration_seconds: int):
        if any(
            segment.end_seconds > duration_seconds
            for segment in self.subtitle_segments
        ):
            raise ValueError("Subtitle segments must fit within the content duration")
        return self


class QualityCheck(BaseModel):
    name: str
    status: Literal["passed", "needs_attention", "not_checked"]
    details: str


class QualityReport(BaseModel):
    overall_status: Literal["ready", "needs_revision"]
    checks: list[QualityCheck] = Field(min_length=1)
    recommendations: list[str]


class WorkflowModuleResult(BaseModel):
    module: str
    status: Literal["completed", "partial", "unavailable", "failed"]
    summary: str
    details: dict[str, object] = Field(default_factory=dict)
    generated_asset_ids: list[str] = Field(default_factory=list)


class WorkflowAsset(BaseModel):
    id: str
    original_filename: str
    content_type: str
    size_bytes: int
    created_at: str


class WorkflowRunResponse(BaseModel):
    workflow_id: str
    status: Literal["completed", "partial"]
    platform: Platform
    source_media_ids: list[str]
    modules: list[WorkflowModuleResult]
    generated_assets: list[WorkflowAsset]
