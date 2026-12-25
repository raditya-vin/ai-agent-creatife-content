import ipaddress
import logging
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, model_validator

from app.api.media import MediaResponse, serialize
from app.core.config import get_settings
from app.db.database import get_db, get_media_repository
from app.db.models import MediaAsset
from app.services.content_workflow import (
    GeneratedArtifact,
    _copy_stored_media,
    _persist_artifacts,
    _read_stored_media,
)
from app.services.local_processing import (
    ImageFormat,
    LocalProcessingError,
    Platform,
    create_animation_text_overlay,
    process_image,
    render_poster,
)
from app.services.media_repository import MediaRepository, MediaRepositoryError
from app.services.storage import StorageError, StorageNotFound
from app.services.workflow_agents import FFmpegVideoEditorAgent


logger = logging.getLogger(__name__)
_RASTER_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
_VIDEO_TYPES = {
    "video/mp4",
    "video/quicktime",
    "video/webm",
    "video/x-msvideo",
    "video/avi",
}
_AUDIO_TYPES = {
    "audio/mpeg",
    "audio/mp4",
    "audio/wav",
    "audio/x-wav",
    "audio/ogg",
}
_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-msvideo": ".avi",
    "video/avi": ".avi",
}


def require_local_processing_access(request: Request) -> None:
    client = request.client
    try:
        is_loopback = client is not None and ipaddress.ip_address(client.host).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Local processing is available only from this machine.",
        )
    origin = request.headers.get("origin")
    if origin and origin not in get_settings().cors_origins:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Local processing request has an untrusted browser origin.",
        )


router = APIRouter(
    prefix="/api/local-processing",
    tags=["local processing"],
    dependencies=[Depends(require_local_processing_access)],
)


class ImageProcessRequest(BaseModel):
    media_id: str
    platform: Platform
    brightness: float = Field(default=1, ge=0.25, le=2)
    contrast: float = Field(default=1, ge=0.25, le=2)
    saturation: float = Field(default=1, ge=0, le=2)
    sharpness: float = Field(default=1, ge=0, le=3)
    output_format: ImageFormat = "png"


class PosterRequest(BaseModel):
    product_image_id: str
    logo_image_id: str | None = None
    platform: Platform
    headline: str = Field(min_length=1, max_length=100)
    subheadline: str = Field(default="", max_length=160)
    background_color: str = Field(default="#101020", pattern=r"^#[0-9A-Fa-f]{6}$")
    text_color: str = Field(default="#FFFFFF", pattern=r"^#[0-9A-Fa-f]{6}$")
    accent_color: str = Field(default="#A080FF", pattern=r"^#[0-9A-Fa-f]{6}$")


class AnimationRequest(BaseModel):
    media_id: str
    headline: str = Field(min_length=1, max_length=100)
    subheadline: str = Field(default="", max_length=160)
    text_color: str = Field(default="#FFFFFF", pattern=r"^#[0-9A-Fa-f]{6}$")
    accent_color: str = Field(default="#A080FF", pattern=r"^#[0-9A-Fa-f]{6}$")
    duration_seconds: float = Field(default=5, gt=1, le=10)


class VideoClipRequest(BaseModel):
    media_id: str
    start_seconds: float = Field(default=0, ge=0, le=600)
    duration_seconds: float = Field(default=3, ge=0.25, le=60)


class VideoExportRequest(BaseModel):
    clips: list[VideoClipRequest] = Field(min_length=1, max_length=4)
    transition: Literal["cut", "fade"] = "fade"
    audio_media_id: str | None = None
    subtitle_media_id: str | None = None

    @model_validator(mode="after")
    def validate_total_duration(self):
        if sum(clip.duration_seconds for clip in self.clips) > 180:
            raise ValueError("The combined video duration cannot exceed 180 seconds.")
        return self


class LocalOutputResponse(BaseModel):
    generated_asset: MediaResponse
    preview_url: str
    download_url: str
    processing: str


def _asset(
    db: sqlite3.Connection,
    media_id: str,
    media_repository: MediaRepository | None = None,
) -> MediaAsset:
    if media_repository is not None:
        try:
            asset = media_repository.get(media_id)
        except MediaRepositoryError as exc:
            raise HTTPException(
                status_code=500,
                detail="Supabase media metadata could not be read",
            ) from exc
    else:
        row = db.execute(
            "SELECT * FROM media_assets WHERE id = ?",
            (media_id,),
        ).fetchone()
        asset = MediaAsset.from_row(row) if row is not None else None
    if asset is None:
        raise HTTPException(status_code=404, detail="Source media was not found.")
    return asset


def _read_image(request: Request, asset: MediaAsset) -> bytes:
    if asset.content_type not in _RASTER_TYPES:
        raise HTTPException(
            status_code=415,
            detail="Local image processing accepts JPEG, PNG, WebP, or GIF files.",
        )
    try:
        return _read_stored_media(
            request.app.state.storage,
            asset,
            get_settings().max_upload_bytes,
        )
    except StorageNotFound as exc:
        raise HTTPException(status_code=404, detail="Source image is missing from storage.") from exc
    except StorageError as exc:
        raise HTTPException(status_code=502, detail="Source image could not be read.") from exc


def _save_output(
    request: Request,
    db: sqlite3.Connection,
    filename: str,
    content_type: str,
    content: bytes | Path,
    processing: str,
    media_repository: MediaRepository | None = None,
) -> LocalOutputResponse:
    try:
        asset = _persist_artifacts(
            db,
            request.app.state.storage,
            [GeneratedArtifact(filename, content_type, content)],
            media_repository,
        )[0]
    except StorageError as exc:
        logger.exception("Could not save local processing output")
        raise HTTPException(status_code=502, detail="Processed output could not be saved.") from exc
    except sqlite3.Error as exc:
        logger.exception("Could not save local processing output metadata")
        raise HTTPException(status_code=500, detail="Processed output metadata could not be saved.") from exc
    except MediaRepositoryError as exc:
        logger.exception("Could not save local processing output to Supabase")
        raise HTTPException(
            status_code=500,
            detail="Processed output metadata could not be saved.",
        ) from exc
    return LocalOutputResponse(
        generated_asset=serialize(asset),
        preview_url=f"/api/media/{asset.id}/preview",
        download_url=f"/api/media/{asset.id}/content",
        processing=processing,
    )


@router.post("/image", response_model=LocalOutputResponse)
def process_image_asset(
    payload: ImageProcessRequest,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
    media_repository: Annotated[
        MediaRepository | None,
        Depends(get_media_repository),
    ] = None,
):
    source = _asset(db, payload.media_id, media_repository)
    source_bytes = _read_image(request, source)
    try:
        output = process_image(
            source_bytes,
            payload.platform,
            payload.brightness,
            payload.contrast,
            payload.saturation,
            payload.sharpness,
            payload.output_format,
        )
    except LocalProcessingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    filename = f"local-image-{uuid4()}{output.extension}"
    return _save_output(
        request,
        db,
        filename,
        output.content_type,
        output.content,
        f"Local center crop and color adjustments; {output.width}x{output.height}.",
        media_repository,
    )


@router.post("/poster", response_model=LocalOutputResponse)
def create_local_poster(
    payload: PosterRequest,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
    media_repository: Annotated[
        MediaRepository | None,
        Depends(get_media_repository),
    ] = None,
):
    product = _asset(db, payload.product_image_id, media_repository)
    product_bytes = _read_image(request, product)
    logo_bytes = None
    if payload.logo_image_id:
        if payload.logo_image_id == payload.product_image_id:
            raise HTTPException(status_code=422, detail="Product image and logo must be different files.")
        logo = _asset(db, payload.logo_image_id, media_repository)
        logo_bytes = _read_image(request, logo)
    try:
        output = render_poster(
            product_bytes,
            logo_bytes,
            payload.platform,
            payload.headline.strip(),
            payload.subheadline.strip(),
            payload.background_color,
            payload.text_color,
            payload.accent_color,
        )
    except LocalProcessingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    filename = f"local-poster-{uuid4()}.png"
    return _save_output(
        request,
        db,
        filename,
        output.content_type,
        output.content,
        f"Local template poster; {output.width}x{output.height}.",
        media_repository,
    )


@router.post("/video", response_model=LocalOutputResponse)
def export_local_video(
    payload: VideoExportRequest,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
    media_repository: Annotated[
        MediaRepository | None,
        Depends(get_media_repository),
    ] = None,
):
    sources = [
        _asset(db, clip.media_id, media_repository)
        for clip in payload.clips
    ]
    if any(source.content_type not in _RASTER_TYPES | _VIDEO_TYPES for source in sources):
        raise HTTPException(status_code=415, detail="Video clips must be supported images or videos.")
    if payload.audio_media_id and payload.audio_media_id in {clip.media_id for clip in payload.clips}:
        raise HTTPException(status_code=422, detail="An audio track cannot also be a video clip.")
    audio = (
        _asset(db, payload.audio_media_id, media_repository)
        if payload.audio_media_id
        else None
    )
    if audio and audio.content_type not in _AUDIO_TYPES:
        raise HTTPException(status_code=415, detail="The selected audio track is not a supported audio file.")
    subtitles = (
        _asset(db, payload.subtitle_media_id, media_repository)
        if payload.subtitle_media_id
        else None
    )
    if subtitles and (
        subtitles.content_type != "text/plain"
        or Path(subtitles.original_filename).suffix.lower() != ".srt"
    ):
        raise HTTPException(status_code=415, detail="Subtitles must be an uploaded .srt text file.")

    with TemporaryDirectory(prefix="local-video-") as directory:
        temp_root = Path(directory)
        inputs: list[tuple[Path, str, float, float]] = []
        for index, (source, clip) in enumerate(zip(sources, payload.clips)):
            path = temp_root / f"clip-{index}{_MIME_EXTENSIONS[source.content_type]}"
            try:
                _copy_stored_media(request.app.state.storage, source, path)
            except StorageNotFound as exc:
                raise HTTPException(status_code=404, detail="A selected clip is missing from storage.") from exc
            except StorageError as exc:
                raise HTTPException(status_code=502, detail="A selected clip could not be read.") from exc
            inputs.append(
                (path, source.content_type, clip.start_seconds, clip.duration_seconds)
            )

        audio_path = None
        if audio:
            audio_path = temp_root / f"audio{Path(audio.original_filename).suffix.lower()}"
            try:
                _copy_stored_media(request.app.state.storage, audio, audio_path)
            except (StorageNotFound, StorageError) as exc:
                raise HTTPException(status_code=502, detail="The selected audio could not be read.") from exc

        subtitle_path = None
        if subtitles:
            subtitle_path = temp_root / "subtitles.srt"
            try:
                _copy_stored_media(request.app.state.storage, subtitles, subtitle_path)
            except (StorageNotFound, StorageError) as exc:
                raise HTTPException(status_code=502, detail="The selected subtitle file could not be read.") from exc
            if subtitle_path.stat().st_size > 1_000_000:
                raise HTTPException(status_code=413, detail="Subtitle files cannot exceed 1 MB.")
            try:
                subtitle_text = subtitle_path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError as exc:
                raise HTTPException(status_code=422, detail="The selected SRT file is not valid UTF-8 text.") from exc
            if "\x00" in subtitle_text or "-->" not in subtitle_text:
                raise HTTPException(status_code=422, detail="The selected file is not valid SRT subtitle text.")

        output_path = temp_root / "local-export.mp4"
        result = FFmpegVideoEditorAgent().render(
            inputs,
            output_path,
            transition=payload.transition,
            audio_path=audio_path,
            subtitle_path=subtitle_path,
            output_size=(720, 1280),
        )
        if result.status != "completed" or result.output_path is None:
            code = 503 if result.status == "unavailable" else 422
            raise HTTPException(status_code=code, detail=result.summary)
        return _save_output(
            request,
            db,
            f"local-video-{uuid4()}.mp4",
            "video/mp4",
            result.output_path,
            result.summary,
            media_repository,
        )


@router.post("/animation", response_model=LocalOutputResponse)
def export_local_animation(
    payload: AnimationRequest,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
    media_repository: Annotated[
        MediaRepository | None,
        Depends(get_media_repository),
    ] = None,
):
    source = _asset(db, payload.media_id, media_repository)
    source_bytes = _read_image(request, source)
    try:
        still = process_image(
            source_bytes,
            "tiktok",
            1,
            1,
            1,
            1,
            "png",
        )
        overlay = create_animation_text_overlay(
            "tiktok",
            payload.headline.strip(),
            payload.subheadline.strip(),
            payload.text_color,
            payload.accent_color,
            size=(720, 1280),
        )
    except LocalProcessingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    with TemporaryDirectory(prefix="local-animation-") as directory:
        temp_root = Path(directory)
        still_path = temp_root / "still.png"
        overlay_path = temp_root / "text-overlay.png"
        output_path = temp_root / "animation.mp4"
        still_path.write_bytes(still.content)
        overlay_path.write_bytes(overlay)
        result = FFmpegVideoEditorAgent().render(
            [(still_path, "image/png", 0, payload.duration_seconds)],
            output_path,
            output_size=(720, 1280),
            animation=True,
            text_overlay_path=overlay_path,
            animation_duration=payload.duration_seconds,
        )
        if result.status != "completed" or result.output_path is None:
            code = 503 if result.status == "unavailable" else 422
            raise HTTPException(status_code=code, detail=result.summary)
        return _save_output(
            request,
            db,
            f"local-animation-{uuid4()}.mp4",
            "video/mp4",
            result.output_path,
            "Local FFmpeg zoom/pan, fade, and moving-text animation; not generative AI video.",
            media_repository,
        )
