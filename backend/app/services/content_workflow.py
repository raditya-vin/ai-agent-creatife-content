import logging
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import SpooledTemporaryFile, TemporaryDirectory
from uuid import uuid4

from app.core.config import Settings
from app.db.models import MediaAsset
from app.services.content_analysis import AnalysisProviderError
from app.services.media_repository import MediaRepository, MediaRepositoryError
from app.services.provider_manager import ProviderManager
from app.services.poster_design import PosterDesign, PosterDesignError
from app.services.storage import StorageError
from app.services.workflow_agents import (
    AnimationGeneratorAgent,
    AudioSubtitleAgent,
    ContentPlannerAgent,
    CopywritingAgent,
    FFmpegVideoEditorAgent,
    GraphicDesignerAgent,
    QualityControlAgent,
    VideoEditResult,
    render_srt,
)
from app.services.workflow_models import (
    QualityCheck,
    WorkflowAsset,
    WorkflowModuleResult,
    WorkflowRequest,
    WorkflowRunResponse,
)


logger = logging.getLogger(__name__)
_MAX_GENERATED_FILE_BYTES = 500 * 1024 * 1024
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
_WORKFLOW_MEDIA_TYPES = set(_MIME_EXTENSIONS)


class WorkflowMediaNotFound(Exception):
    pass


@dataclass(frozen=True)
class GeneratedArtifact:
    filename: str
    content_type: str
    content: bytes | Path


def _read_stored_media(
    storage,
    asset: MediaAsset,
    max_bytes: int,
) -> bytes:
    chunks, stored_size = storage.open(asset.storage_key)
    if stored_size != asset.size_bytes or stored_size > max_bytes:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()
        raise StorageError("Stored media size does not match its metadata")

    content = bytearray()
    try:
        for chunk in chunks:
            content.extend(chunk)
            if len(content) > asset.size_bytes:
                raise StorageError("Stored media exceeded its recorded size")
    finally:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()
    if len(content) != asset.size_bytes:
        raise StorageError("Stored media ended before its recorded size")
    return bytes(content)


def _copy_stored_media(storage, asset: MediaAsset, target: Path) -> None:
    chunks, stored_size = storage.open(asset.storage_key)
    if stored_size != asset.size_bytes:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()
        raise StorageError("Stored media size does not match its metadata")

    written = 0
    try:
        with target.open("wb") as output:
            for chunk in chunks:
                written += len(chunk)
                if written > asset.size_bytes:
                    raise StorageError("Stored media exceeded its recorded size")
                output.write(chunk)
    finally:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()
    if written != asset.size_bytes:
        raise StorageError("Stored media ended before its recorded size")


def _persist_artifacts(
    db: sqlite3.Connection,
    storage,
    artifacts: list[GeneratedArtifact],
    media_repository: MediaRepository | None = None,
) -> list[MediaAsset]:
    stored_keys: list[str] = []
    assets: list[MediaAsset] = []
    try:
        for artifact in artifacts:
            extension = Path(artifact.filename).suffix or ".bin"
            storage_key = f"outputs/{uuid4()}{extension}"
            with SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as source:
                if isinstance(artifact.content, bytes):
                    source.write(artifact.content)
                else:
                    with artifact.content.open("rb") as generated_file:
                        shutil.copyfileobj(generated_file, source)
                size = source.tell()
                if size == 0 or size > _MAX_GENERATED_FILE_BYTES:
                    raise StorageError("Generated output is empty or exceeds the storage limit")
                storage.put(source, storage_key, artifact.content_type, size)
                stored_keys.append(storage_key)

            asset = MediaAsset(
                id=str(uuid4()),
                original_filename=artifact.filename,
                content_type=artifact.content_type,
                size_bytes=size,
                storage_key=storage_key,
                created_at=datetime.now(timezone.utc),
            )
            assets.append(asset)

        # Save all object bytes before writing SQLite metadata. The metadata
        # transaction would otherwise hold SQLite's writer lock while the next
        # artifact tries to store its BLOB on a separate connection.
        if media_repository is None:
            for asset in assets:
                db.execute(
                    """
                    INSERT INTO media_assets (
                        id, original_filename, content_type, size_bytes, storage_key, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        asset.id,
                        asset.original_filename,
                        asset.content_type,
                        asset.size_bytes,
                        asset.storage_key,
                        asset.created_at.isoformat(),
                    ),
                )
            db.commit()
        else:
            for asset in assets:
                media_repository.insert(asset)
        return assets
    except (OSError, sqlite3.Error, StorageError, MediaRepositoryError):
        if media_repository is None:
            db.rollback()
        for key in stored_keys:
            try:
                storage.delete(key)
            except StorageError:
                logger.exception("Could not clean up generated workflow output: %s", key)
        raise


def _workflow_asset(asset: MediaAsset) -> WorkflowAsset:
    created_at = asset.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return WorkflowAsset(
        id=asset.id,
        original_filename=asset.original_filename,
        content_type=asset.content_type,
        size_bytes=asset.size_bytes,
        created_at=created_at.isoformat(),
    )


def _module_result(
    module: str,
    status: str,
    summary: str,
    details: dict[str, object] | None = None,
    generated_asset_ids: list[str] | None = None,
) -> WorkflowModuleResult:
    return WorkflowModuleResult(
        module=module,
        status=status,
        summary=summary,
        details=details or {},
        generated_asset_ids=generated_asset_ids or [],
    )


def run_content_workflow(
    request: WorkflowRequest,
    db: sqlite3.Connection,
    storage,
    settings: Settings,
    media_repository: MediaRepository | None = None,
) -> WorkflowRunResponse:
    providers = ProviderManager(settings)
    gemini = providers.gemini_agent()

    if media_repository is None:
        placeholders = ",".join("?" for _ in request.media_ids)
        rows = db.execute(
            f"SELECT * FROM media_assets WHERE id IN ({placeholders})",
            tuple(request.media_ids),
        ).fetchall()
        media_assets = [MediaAsset.from_row(row) for row in rows]
    else:
        media_assets = media_repository.list_by_ids(request.media_ids)
    by_id = {asset.id: asset for asset in media_assets}
    if len(by_id) != len(request.media_ids):
        raise WorkflowMediaNotFound("One or more selected media assets do not exist")
    assets = [by_id[asset_id] for asset_id in request.media_ids]
    if any(asset.content_type not in _WORKFLOW_MEDIA_TYPES for asset in assets):
        raise ValueError("The workflow accepts image and video assets only")

    primary = assets[0]
    primary_bytes = _read_stored_media(storage, primary, settings.max_upload_bytes)
    media_input, remote_file_name = gemini.prepare_media(
        primary_bytes,
        primary.content_type,
        primary.original_filename,
    )

    workflow_id = str(uuid4())
    video_result = VideoEditResult(
        "unavailable",
        "FFmpeg was not found on the backend PATH.",
    )
    generated_artifacts: list[GeneratedArtifact] = []
    try:
        planner = ContentPlannerAgent()
        plan = planner.run(
            gemini,
            media_input,
            request.platform,
            request.brief,
        )
        if plan.platform != request.platform:
            raise AnalysisProviderError(
                "Gemini returned a plan for a different platform"
            )

        copywriting = CopywritingAgent().run(
            gemini,
            plan,
            provider_manager=providers,
            db=db,
        )
        audio = AudioSubtitleAgent().run(gemini, media_input, plan, copywriting)
        try:
            audio.validate_duration(plan.total_duration_seconds)
        except ValueError as exc:
            raise AnalysisProviderError(
                "Gemini returned subtitle timestamps outside the content duration"
            ) from exc

        designer = GraphicDesignerAgent()
        poster_design: PosterDesign | None = None
        poster_error: str | None = None
        try:
            poster_design = designer.render_poster(
                plan.graphic_brief,
                request.platform,
                primary_bytes,
                primary.content_type,
                workflow_id,
            )
        except PosterDesignError as exc:
            poster_error = str(exc)
            logger.warning(
                "Poster design unavailable for %s: %s",
                primary.original_filename,
                exc,
            )
        animation = AnimationGeneratorAgent().render_animated_title(plan.graphic_brief)

        with TemporaryDirectory(prefix="content-workflow-") as temp_dir:
            temp_root = Path(temp_dir)
            editor = FFmpegVideoEditorAgent()
            if editor.executable:
                input_paths: dict[str, Path] = {}
                for index, asset in enumerate(assets):
                    extension = _MIME_EXTENSIONS.get(asset.content_type)
                    if extension is None:
                        continue
                    input_path = temp_root / f"source-{index}{extension}"
                    _copy_stored_media(storage, asset, input_path)
                    input_paths[asset.id] = input_path

                editor_inputs: list[tuple[Path, str, int, int]] = []
                source_offsets = {asset.id: 0 for asset in assets}
                for index, scene in enumerate(plan.scenes):
                    asset = assets[index % len(assets)]
                    start = source_offsets[asset.id]
                    source_offsets[asset.id] += scene.duration_seconds
                    editor_inputs.append(
                        (
                            input_paths[asset.id],
                            asset.content_type,
                            start,
                            scene.duration_seconds,
                        )
                    )
                video_result = editor.render(
                    editor_inputs,
                    temp_root / f"{workflow_id}.mp4",
                )
            else:
                video_result = editor.render([], temp_root / f"{workflow_id}.mp4")

            report = QualityControlAgent().run(
                gemini,
                media_input,
                plan,
                copywriting,
                audio,
                video_result.status,
                video_result.summary,
            )
            report.checks.append(
                QualityCheck(
                    name="Final video technical properties",
                    status="not_checked",
                    details=(
                        f"{video_result.summary} Metadata and stream validation "
                        "with ffprobe was not run."
                    ),
                )
            )
            report.checks.append(
                QualityCheck(
                    name="Text-to-speech and licensed background music",
                    status="not_checked",
                    details="No TTS or licensed-music provider is configured.",
                )
            )
            if poster_design is not None:
                generated_artifacts.append(
                    GeneratedArtifact(
                        f"workflow-{workflow_id}-poster.png",
                        "image/png",
                        poster_design.content,
                    )
                )
            generated_artifacts.extend(
                [
                    GeneratedArtifact(
                        f"workflow-{workflow_id}-animated-title.svg",
                        "image/svg+xml",
                        animation,
                    ),
                    GeneratedArtifact(
                        f"workflow-{workflow_id}-subtitles.srt",
                        "text/plain",
                        render_srt(audio),
                    ),
                ]
            )
            if video_result.status == "completed" and video_result.output_path is not None:
                generated_artifacts.append(
                    GeneratedArtifact(
                        f"workflow-{workflow_id}-edited-video.mp4",
                        "video/mp4",
                        video_result.output_path,
                    )
                )

        saved_assets = _persist_artifacts(
            db,
            storage,
            generated_artifacts,
            media_repository,
        )
    finally:
        gemini.release_media(remote_file_name)

    assets_by_filename = {asset.original_filename: asset for asset in saved_assets}
    poster_asset = assets_by_filename.get(f"workflow-{workflow_id}-poster.png")
    animation_asset = assets_by_filename[f"workflow-{workflow_id}-animated-title.svg"]
    subtitle_asset = assets_by_filename[f"workflow-{workflow_id}-subtitles.srt"]
    video_asset = assets_by_filename.get(f"workflow-{workflow_id}-edited-video.mp4")

    modules = [
        _module_result(
            "content_planner",
            "completed",
            "Generated an audience, theme, concept, and timed storyboard with Gemini.",
            {
                **plan.model_dump(mode="json"),
                "provider": "gemini",
                "model": settings.gemini_model,
            },
        ),
        _module_result(
            "graphic_designer",
            "completed" if poster_asset else "unavailable",
            (
                "Rendered a photo-led poster using the approved creative brief."
                if poster_asset
                else poster_error or "The poster could not be rendered from the source media."
            ),
            (
                {
                    "format": "PNG",
                    "provider": "local Pillow composition renderer",
                    "method": (
                        "Uploaded source photo or extracted video frame with a brief-guided "
                        "layout; no AI image generation is used."
                    ),
                    "layout": poster_design.layout,
                    "dimensions": f"{poster_design.width}x{poster_design.height}",
                    "source_media": primary.original_filename,
                }
                if poster_asset and poster_design
                else {
                    "provider": "local composition renderer",
                    "source_media": primary.original_filename,
                }
            ),
            [poster_asset.id] if poster_asset else [],
        ),
        _module_result(
            "video_editor",
            video_result.status,
            video_result.summary,
            {
                "audio_included": False,
                "provider": "local FFmpeg",
                "editing": "vertical crop, normalization, and clip concatenation",
            },
            [video_asset.id] if video_asset else [],
        ),
        _module_result(
            "animation_generator",
            "partial",
            "Generated an animated SVG title card; local MP4 animation is available in Local Processing.",
            {
                "format": "animated SVG",
                "provider": "local SVG renderer",
                "video_export": "available_in_local_processing",
            },
            [animation_asset.id],
        ),
        _module_result(
            "audio_subtitle",
            "partial",
            "Generated structured transcript/voiceover and subtitle data; audio rendering is unavailable.",
            {
                "transcript": audio.transcript,
                "transcript_kind": audio.transcript_kind,
                "voiceover_script": audio.voiceover_script,
                "provider": "gemini",
                "model": settings.gemini_model,
                "text_to_speech": "not_configured",
                "licensed_music": "not_configured",
            },
            [subtitle_asset.id],
        ),
        _module_result(
            "copywriting",
            "completed",
            "Generated platform-specific title, caption, description, CTA, and hashtags.",
            {
                **copywriting.model_dump(mode="json"),
                "provider": providers.last_provider_id or "gemini",
                "model": providers.last_model or settings.gemini_model,
            },
        ),
        _module_result(
            "quality_control",
            "completed",
            "Reviewed source alignment and creative outputs; technical items remain explicitly unverified.",
            {
                **report.model_dump(mode="json"),
                "provider": "gemini",
                "model": settings.gemini_model,
            },
        ),
    ]
    partial = (
        any(module.status != "completed" for module in modules)
        or report.overall_status != "ready"
    )
    return WorkflowRunResponse(
        workflow_id=workflow_id,
        status="partial" if partial else "completed",
        platform=request.platform,
        source_media_ids=request.media_ids,
        modules=modules,
        generated_assets=[_workflow_asset(asset) for asset in saved_assets],
    )


def workflow_capabilities(settings: Settings) -> dict[str, object]:
    gemini_ready = bool(ProviderManager(settings).api_key("gemini")[0])
    ffmpeg_path = shutil.which("ffmpeg")
    gemini_status = "ready" if gemini_ready else "needs_configuration"
    return {
        "modules": [
            {
                "id": "content_planner",
                "status": gemini_status,
                "message": (
                    "Gemini storyboard planning is configured."
                    if gemini_ready
                    else "Set GEMINI_API_KEY on the backend."
                ),
            },
            {
                "id": "graphic_designer",
                "status": gemini_status,
                "message": (
                    "Gemini creates the design brief; the backend composes a photo-led "
                    "PNG poster locally without image-generation AI."
                ),
            },
            {
                "id": "video_editor",
                "status": "detected" if ffmpeg_path else "unavailable",
                "message": (
                    "FFmpeg is detected on the backend PATH; OS execution policy can still block it."
                    if ffmpeg_path
                    else "FFmpeg is not on the backend PATH."
                ),
            },
            {
                "id": "animation_generator",
                "status": "partial",
                "message": "The workflow returns animated SVG; export a local motion MP4 in Local Processing.",
            },
            {
                "id": "audio_subtitle",
                "status": "partial" if gemini_ready else "needs_configuration",
                "message": (
                    "Gemini transcription/subtitles are available; TTS and licensed music need separate providers."
                    if gemini_ready
                    else "Set GEMINI_API_KEY; TTS and licensed music providers are not configured."
                ),
            },
            {
                "id": "copywriting",
                "status": gemini_status,
                "message": (
                    "Gemini copywriting is configured."
                    if gemini_ready
                    else "Set GEMINI_API_KEY on the backend."
                ),
            },
            {
                "id": "quality_control",
                "status": gemini_status,
                "message": (
                    "Gemini creative review is configured; final audio/video technical checks require render outputs."
                    if gemini_ready
                    else "Set GEMINI_API_KEY on the backend."
                ),
            },
        ]
    }
