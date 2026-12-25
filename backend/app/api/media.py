import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Annotated
from uuid import UUID, uuid4

import logging
import sqlite3
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile, status
from pydantic import BaseModel
from starlette.responses import StreamingResponse
from urllib.parse import quote

from app.core.config import get_settings
from app.db.database import get_db, get_media_repository
from app.db.models import MediaAsset
from app.services.content_analysis import (
    AnalysisError,
    AnalysisNotConfigured,
    AnalysisProviderError,
    ContentAnalysis,
)
from app.services.storage import StorageError, StorageNotFound
from app.services.media_repository import (
    MediaRepository,
    MediaRepositoryError,
    UserSupabaseMediaRepository,
)
from app.services.provider_manager import ProviderManager, CredentialStoreUnavailable
from app.api.shared_data import get_project_media_repository

router = APIRouter(prefix="/api/media", tags=["media"])
settings = get_settings()
logger = logging.getLogger(__name__)

ALLOWED_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-msvideo": ".avi",
    "video/avi": ".avi",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/ogg": ".ogg",
    "text/plain": ".txt",
}
ANALYZABLE_TYPES = {
    content_type
    for content_type in ALLOWED_TYPES
    if content_type.startswith(("image/", "video/"))
}
PREVIEW_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "video/mp4",
    "video/quicktime",
    "video/webm",
}


def valid_media_signature(content_type: str, header: bytes) -> bool:
    if content_type == "image/jpeg":
        return header.startswith(b"\xff\xd8\xff")
    if content_type == "image/png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if content_type == "image/webp":
        return header.startswith(b"RIFF") and header[8:12] == b"WEBP"
    if content_type == "image/gif":
        return header.startswith((b"GIF87a", b"GIF89a"))
    if content_type in {"video/mp4", "audio/mp4"}:
        return len(header) >= 12 and header[4:8] == b"ftyp"
    if content_type == "video/quicktime":
        return len(header) >= 12 and header[4:8] == b"ftyp"
    if content_type == "video/webm":
        return header.startswith(b"\x1a\x45\xdf\xa3")
    if content_type in {"video/x-msvideo", "video/avi"}:
        return header.startswith(b"RIFF") and header[8:12] == b"AVI "
    if content_type == "audio/mpeg":
        return header.startswith(b"ID3") or (
            len(header) >= 2 and header[0] == 0xFF and header[1] & 0xE0 == 0xE0
        )
    if content_type in {"audio/wav", "audio/x-wav"}:
        return header.startswith(b"RIFF") and header[8:12] == b"WAVE"
    if content_type == "audio/ogg":
        return header.startswith(b"OggS")
    if content_type == "text/plain":
        try:
            header.decode("utf-8-sig")
            return b"\x00" not in header
        except UnicodeDecodeError:
            return False
    return False


class MediaResponse(BaseModel):
    id: str
    original_filename: str
    content_type: str
    size_bytes: int
    created_at: str
    url: str


class MediaAnalysisResponse(BaseModel):
    media_id: str
    provider: str
    model: str
    analysis: ContentAnalysis
    analyzed_at: datetime


def serialize(asset: MediaAsset) -> MediaResponse:
    created_at = asset.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return MediaResponse(
        id=asset.id,
        original_filename=asset.original_filename,
        content_type=asset.content_type,
        size_bytes=asset.size_bytes,
        created_at=created_at.isoformat(),
        url=asset.asset_url or f"/api/media/{asset.id}/preview",
    )


def _request_repository(
    authorization: str | None,
    project_id: str | None,
    media_repository: MediaRepository | None,
    *,
    require_editor: bool = False,
) -> MediaRepository | None:
    if not isinstance(authorization, str):
        authorization = None
    if not isinstance(project_id, str):
        project_id = None
    if getattr(settings, "database_backend", "sqlite") != "supabase":
        if authorization and project_id:
            raise HTTPException(
                status_code=503,
                detail="Supabase media storage is not enabled on this backend",
            )
        return media_repository
    if media_repository is None:
        return media_repository
    if project_id is None:
        raise HTTPException(status_code=422, detail="A project_id is required for Supabase media")
    try:
        parsed_project_id = UUID(project_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="project_id must be a UUID") from exc
    return get_project_media_repository(
        authorization,
        parsed_project_id,
        require_editor=require_editor,
    )


def _open_asset(request: Request, asset: MediaAsset, repository: MediaRepository | None):
    storage = request.app.state.storage
    if isinstance(repository, UserSupabaseMediaRepository):
        return storage.open_as_user(asset.storage_key, repository.user_token)
    return storage.open(asset.storage_key)


class _UserScopedStorage:
    def __init__(self, storage, repository: MediaRepository | None):
        self.storage = storage
        self.repository = repository

    def open(self, key: str):
        if isinstance(self.repository, UserSupabaseMediaRepository):
            return self.storage.open_as_user(key, self.repository.user_token)
        return self.storage.open(key)


def _asset(
    db: sqlite3.Connection,
    media_id: str,
    media_repository: MediaRepository | None,
) -> MediaAsset | None:
    if media_repository is not None:
        try:
            return media_repository.get(media_id)
        except MediaRepositoryError as exc:
            raise HTTPException(
                status_code=500,
                detail="Supabase media metadata could not be read",
            ) from exc
    row = db.execute(
        "SELECT * FROM media_assets WHERE id = ?",
        (media_id,),
    ).fetchone()
    return MediaAsset.from_row(row) if row is not None else None


@router.post("", response_model=MediaResponse, status_code=status.HTTP_201_CREATED)
async def upload_media(
    request: Request,
    file: Annotated[UploadFile, File()],
    db: sqlite3.Connection = Depends(get_db),
    media_repository: Annotated[
        MediaRepository | None,
        Depends(get_media_repository),
    ] = None,
    project_id: Annotated[str | None, Form()] = None,
    authorization: Annotated[str | None, Header()] = None,
):
    media_repository = _request_repository(
        authorization,
        project_id,
        media_repository,
        require_editor=True,
    )
    content_type = (file.content_type or "").lower()
    extension = ALLOWED_TYPES.get(content_type)
    if extension is None:
        raise HTTPException(status_code=415, detail=f"Unsupported media type: {content_type or 'unknown'}")

    safe_filename = Path((file.filename or "upload").replace("\\", "/")).name[:255]
    storage_key = f"{uuid4()}{extension}"
    size = 0
    header = bytearray()

    try:
        with SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as staged:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > settings.max_upload_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds the {settings.max_upload_bytes}-byte upload limit",
                    )
                if len(header) < 16:
                    header.extend(chunk[: 16 - len(header)])
                staged.write(chunk)

            if size == 0:
                raise HTTPException(status_code=400, detail="Uploaded file is empty")
            if not valid_media_signature(content_type, bytes(header)):
                raise HTTPException(
                    status_code=415,
                    detail=f"File content does not match the declared media type: {content_type}",
                )

            storage = request.app.state.storage
            media_id = str(uuid4())
            asset = MediaAsset(
                id=media_id,
                original_filename=safe_filename,
                content_type=content_type,
                size_bytes=size,
                storage_key=storage_key,
                created_at=datetime.now(timezone.utc),
                asset_url=(
                    f"/api/media/{media_id}/preview?project_id={media_repository.project_id}"
                    if isinstance(media_repository, UserSupabaseMediaRepository)
                    else None
                ),
            )
            if isinstance(media_repository, UserSupabaseMediaRepository):
                media_repository.insert(asset)
                try:
                    storage.put_as_user(
                        staged,
                        storage_key,
                        content_type,
                        size,
                        media_repository.user_token,
                    )
                except StorageError:
                    try:
                        storage.delete_as_user(storage_key, media_repository.user_token)
                    except StorageError:
                        logger.exception("Could not clean up failed Supabase media upload: %s", storage_key)
                        raise
                    media_repository.delete(asset.id)
                    raise
            else:
                storage.put(staged, storage_key, content_type, size)
            if media_repository is None:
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
            elif not isinstance(media_repository, UserSupabaseMediaRepository):
                media_repository.insert(asset)
            return serialize(asset)
    except HTTPException:
        raise
    except StorageError as exc:
        db.rollback()
        cleanup_storage = getattr(request.app.state, "storage", None)
        if cleanup_storage is not None and not isinstance(
            media_repository, UserSupabaseMediaRepository
        ):
            try:
                cleanup_storage.delete(storage_key)
            except StorageError:
                logger.exception("Could not clean up failed media upload: %s", storage_key)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        db.rollback()
        logger.exception("Media metadata persistence failed for upload %s", storage_key)
        try:
            request.app.state.storage.delete(storage_key)
        except StorageError:
            logger.exception("Could not clean up media after database failure: %s", storage_key)
        raise HTTPException(status_code=500, detail="Media metadata could not be saved") from exc
    except MediaRepositoryError as exc:
        logger.exception("Supabase media metadata persistence failed for upload %s", storage_key)
        if not isinstance(media_repository, UserSupabaseMediaRepository):
            try:
                request.app.state.storage.delete(storage_key)
            except StorageError:
                logger.exception("Could not clean up media after Supabase failure: %s", storage_key)
        raise HTTPException(
            status_code=503,
            detail=str(exc),
        ) from exc
    finally:
        await file.close()


@router.get("", response_model=list[MediaResponse])
def list_media(
    db: sqlite3.Connection = Depends(get_db),
    media_repository: Annotated[
        MediaRepository | None,
        Depends(get_media_repository),
    ] = None,
    project_id: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    media_repository = _request_repository(authorization, project_id, media_repository)
    if media_repository is not None:
        try:
            assets = media_repository.list()
        except MediaRepositoryError as exc:
            raise HTTPException(
                status_code=503,
                detail=str(exc),
            ) from exc
    else:
        rows = db.execute(
            "SELECT * FROM media_assets ORDER BY created_at DESC"
        ).fetchall()
        assets = [MediaAsset.from_row(row) for row in rows]
    return [serialize(asset) for asset in assets]


@router.get("/{asset_id}/content")
def get_media_content(
    asset_id: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
    media_repository: Annotated[
        MediaRepository | None,
        Depends(get_media_repository),
    ] = None,
    project_id: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    media_repository = _request_repository(authorization, project_id, media_repository)
    asset = _asset(db, asset_id, media_repository)
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found")
    try:
        content, size = _open_asset(request, asset, media_repository)
    except StorageNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return StreamingResponse(
        content,
        media_type=asset.content_type,
        headers={
            "Content-Length": str(size),
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(asset.original_filename)}",
        },
    )


@router.get("/{asset_id}/preview")
def get_media_preview(
    asset_id: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
    media_repository: Annotated[
        MediaRepository | None,
        Depends(get_media_repository),
    ] = None,
    project_id: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    media_repository = _request_repository(authorization, project_id, media_repository)
    asset = _asset(db, asset_id, media_repository)
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found")
    if asset.content_type not in PREVIEW_TYPES:
        raise HTTPException(
            status_code=415,
            detail="Preview is available for raster images and common video formats only.",
        )
    try:
        content, size = _open_asset(request, asset, media_repository)
    except StorageNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return StreamingResponse(
        content,
        media_type=asset.content_type,
        headers={
            "Content-Length": str(size),
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(asset.original_filename)}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


def _read_media(storage, storage_key: str, expected_size: int, maximum_size: int) -> bytes:
    content, stored_size = storage.open(storage_key)
    if stored_size != expected_size or stored_size > maximum_size:
        close = getattr(content, "close", None)
        if close is not None:
            close()
        raise StorageError("Stored media size does not match its metadata")

    data = bytearray()
    try:
        for chunk in content:
            data.extend(chunk)
            if len(data) > expected_size:
                raise StorageError("Stored media exceeded its recorded size")
    finally:
        close = getattr(content, "close", None)
        if close is not None:
            close()
    if len(data) != expected_size:
        raise StorageError("Stored media ended before its recorded size")
    return bytes(data)


@router.post("/{asset_id}/analyze", response_model=MediaAnalysisResponse)
async def analyze_media(
    asset_id: str,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
    media_repository: Annotated[
        MediaRepository | None,
        Depends(get_media_repository),
    ] = None,
    project_id: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    media_repository = _request_repository(authorization, project_id, media_repository)
    asset = _asset(db, asset_id, media_repository)
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found")
    if asset.content_type not in ANALYZABLE_TYPES:
        raise HTTPException(
            status_code=415,
            detail="AI content analysis supports image and video files only",
        )

    try:
        agent = ProviderManager(settings).gemini_agent()
    except AnalysisNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CredentialStoreUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    try:
        media = await asyncio.to_thread(
            _read_media,
            _UserScopedStorage(request.app.state.storage, media_repository),
            asset.storage_key,
            asset.size_bytes,
            settings.max_upload_bytes,
        )
        analysis = await asyncio.to_thread(
            agent.analyze,
            media,
            asset.content_type,
            asset.original_filename,
        )
    except StorageNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StorageError as exc:
        logger.exception("Could not read media asset %s for analysis", asset.id)
        raise HTTPException(status_code=502, detail="Stored media could not be read") from exc
    except AnalysisError as exc:
        logger.exception("AI content analysis failed for media asset %s", asset.id)
        code = (
            429
            if isinstance(exc, AnalysisProviderError) and exc.status_code == 429
            else 503
            if isinstance(exc, AnalysisProviderError) and exc.status_code == 503
            else 502
        )
        raise HTTPException(status_code=code, detail=str(exc)) from exc

    return MediaAnalysisResponse(
        media_id=asset.id,
        provider="gemini",
        model=settings.gemini_model,
        analysis=analysis,
        analyzed_at=datetime.now(timezone.utc),
    )
