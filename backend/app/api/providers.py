import ipaddress
import logging
import sqlite3
from datetime import datetime, timezone
from io import BytesIO
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, SecretStr, field_validator

from app.api.media import MediaResponse, serialize
from app.core.config import get_settings
from app.db.database import get_db
from app.db.models import MediaAsset
from app.services.content_analysis import AnalysisProviderError
from app.services.content_workflow import GeneratedArtifact, _persist_artifacts
from app.services.provider_manager import (
    PROVIDERS,
    CredentialStoreUnavailable,
    ProviderManager,
    ProviderModelUnavailable,
    ProviderNotConfigured,
)
from app.services.storage import StorageError
from app.services.workflow_models import WorkflowAsset


logger = logging.getLogger(__name__)


def _persist_user_generated_image(
    request: Request,
    repository,
    request_id,
    content: bytes,
    content_type: str,
    extension: str,
) -> MediaAsset:
    storage_key = f"generated/{repository.project_id}/{repository.user_id}/{request_id}"
    existing = repository.get_by_object_key(storage_key)
    if existing is not None:
        return existing

    asset_id = str(uuid4())
    asset = MediaAsset(
        id=asset_id,
        original_filename=f"provider-generated-{request_id}{extension}",
        content_type=content_type,
        size_bytes=len(content),
        storage_key=storage_key,
        created_at=datetime.now(timezone.utc),
        asset_url=f"/api/media/{asset_id}/preview?project_id={repository.project_id}",
    )

    repository.insert(asset)

    try:
        request.app.state.storage.put_as_user(
            BytesIO(content),
            storage_key,
            content_type,
            len(content),
            repository.user_token,
        )
    except (StorageError, OSError):
        try:
            repository.delete(asset.id)
        finally:
            request.app.state.storage.delete_as_user(storage_key, repository.user_token)
        raise
    return asset


def require_local_provider_access(request: Request) -> None:
    client = request.client
    try:
        is_loopback = client is not None and ipaddress.ip_address(client.host).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Provider settings are available only from this machine.",
        )
    origin = request.headers.get("origin")
    if origin and origin not in get_settings().cors_origins:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Provider settings request has an untrusted browser origin.",
        )


router = APIRouter(
    prefix="/api/providers",
    tags=["AI providers"],
    dependencies=[Depends(require_local_provider_access)],
)


class ConnectProviderRequest(BaseModel):
    api_key: SecretStr = Field(min_length=1, max_length=1024)

    @field_validator("api_key")
    @classmethod
    def reject_blank_key(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("API key must not be empty.")
        return value


class ProviderPreferencesRequest(BaseModel):
    capability: Literal["text", "image_generation", "video_generation"]
    primary_provider: str
    fallback_provider: str | None = None
    allow_fallback: bool = False


class GenerationTestRequest(BaseModel):
    capability: Literal["text", "image_generation", "video_generation"]
    prompt: str = Field(min_length=1, max_length=4000)

    @field_validator("prompt")
    @classmethod
    def reject_blank_prompt(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Generation test prompt must not be empty.")
        return value.strip()


class ProviderGenerationResponse(BaseModel):
    provider_id: str
    capability: str
    model: str
    generation_status: str
    text: str | None = None
    generated_asset: MediaResponse | WorkflowAsset | None = None


def _manager() -> ProviderManager:
    return ProviderManager(get_settings())


def _provider_http_exception(exc: AnalysisProviderError) -> HTTPException:
    if exc.status_code == 429:
        code = status.HTTP_429_TOO_MANY_REQUESTS
    elif exc.status_code == 503:
        code = status.HTTP_503_SERVICE_UNAVAILABLE
    else:
        code = status.HTTP_502_BAD_GATEWAY
    return HTTPException(status_code=code, detail=str(exc))


@router.get("")
def get_provider_status(
    db: sqlite3.Connection = Depends(get_db),
):
    return _manager().provider_status(db)


@router.post("/{provider_id}/key")
def connect_provider(
    provider_id: str,
    payload: ConnectProviderRequest,
    db: sqlite3.Connection = Depends(get_db),
):
    manager = _manager()
    if provider_id not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Unknown AI provider.")
    try:
        manager.store_api_key(provider_id, payload.api_key.get_secret_value())
        manager.reset_status(db, provider_id)
        return manager.connect_status(provider_id)
    except CredentialStoreUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/{provider_id}/key")
def disconnect_provider(
    provider_id: str,
    db: sqlite3.Connection = Depends(get_db),
):
    manager = _manager()
    if provider_id not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Unknown AI provider.")
    try:
        message = manager.disconnect(provider_id)
        manager.reset_status(db, provider_id)
        return {
            "provider_id": provider_id,
            "key_status": manager.connect_status(provider_id)["key_status"],
            "message": message,
        }
    except CredentialStoreUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/{provider_id}/test-connection")
def test_provider_connection(
    provider_id: str,
    db: sqlite3.Connection = Depends(get_db),
):
    if provider_id not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Unknown AI provider.")
    try:
        return _manager().test_connection(db, provider_id)
    except ProviderNotConfigured as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CredentialStoreUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except AnalysisProviderError as exc:
        raise _provider_http_exception(exc) from exc


@router.put("/preferences")
def update_provider_preferences(
    payload: ProviderPreferencesRequest,
    db: sqlite3.Connection = Depends(get_db),
):
    manager = _manager()
    allowed = {
        "text": {"gemini", "groq"},
        "image_generation": {"gemini"},
        "video_generation": {"gemini"},
    }
    if payload.primary_provider not in allowed[payload.capability]:
        raise HTTPException(
            status_code=422,
            detail="The selected primary provider does not support this capability.",
        )
    if payload.fallback_provider is not None:
        if payload.fallback_provider not in allowed[payload.capability]:
            raise HTTPException(
                status_code=422,
                detail="The selected fallback provider does not support this capability.",
            )
        if payload.fallback_provider == payload.primary_provider:
            raise HTTPException(
                status_code=422,
                detail="Primary and fallback providers must be different.",
            )
    if payload.capability != "text" and payload.allow_fallback:
        raise HTTPException(
            status_code=422,
            detail="Automatic fallback is not available for this capability.",
        )

    db.execute(
        """
        INSERT INTO provider_preferences (
            capability, primary_provider, fallback_provider, allow_fallback
        ) VALUES (?, ?, ?, ?)
        ON CONFLICT(capability) DO UPDATE SET
            primary_provider=excluded.primary_provider,
            fallback_provider=excluded.fallback_provider,
            allow_fallback=excluded.allow_fallback
        """,
        (
            payload.capability,
            payload.primary_provider,
            payload.fallback_provider,
            int(payload.allow_fallback),
        ),
    )
    db.commit()
    return manager.provider_status(db)["preferences"]


@router.post("/{provider_id}/generation-test", response_model=ProviderGenerationResponse)
def test_provider_generation(
    provider_id: str,
    payload: GenerationTestRequest,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
):
    if provider_id not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Unknown AI provider.")
    manager = _manager()
    try:
        result = manager.test_generation(
            db,
            provider_id,
            payload.capability,
            payload.prompt,
        )
    except ProviderNotConfigured as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ProviderModelUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CredentialStoreUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except AnalysisProviderError as exc:
        raise _provider_http_exception(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if payload.capability == "text":
        return ProviderGenerationResponse(
            provider_id=provider_id,
            capability=payload.capability,
            model=str(result["model"]),
            generation_status="Tested",
            text=str(result["text"]),
        )

    content = result["content"]
    extension = str(result["extension"])
    content_type = str(result["content_type"])
    filename = f"provider-test-{provider_id}-{uuid4()}{extension}"
    try:
        saved = _persist_artifacts(
            db,
            request.app.state.storage,
            [GeneratedArtifact(filename, content_type, content)],
        )[0]
    except (sqlite3.Error, StorageError) as exc:
        logger.exception("Could not save provider generation test output")
        raise HTTPException(
            status_code=502 if isinstance(exc, StorageError) else 500,
            detail=(
                "Generated test output could not be saved."
                if isinstance(exc, StorageError)
                else "Generated test output metadata could not be saved."
            ),
        ) from exc
    return ProviderGenerationResponse(
        provider_id=provider_id,
        capability=payload.capability,
        model=str(result["model"]),
        generation_status="Tested",
        generated_asset=serialize(saved),
    )
