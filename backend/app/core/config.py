import warnings
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "development"
    database_backend: str = "sqlite"
    database_url: str = "sqlite:///./data/content_creator.db"
    storage_backend: str = "local"
    local_storage_path: str = "./data/media"
    max_upload_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    cors_origins: list[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://frontend-pi-virid-14.vercel.app",
    ]
    supabase_url: str | None = None
    supabase_anon_key: SecretStr | None = None
    supabase_service_role_key: SecretStr | None = None
    supabase_project_id: str | None = None
    supabase_db_url: SecretStr | None = None
    supabase_storage_bucket: str = "media"
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_image_model: str = "gemini-nano-banana-3"
    gemini_video_model: str = "gemini-omni-1.2-flash"
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-20b"
    gemini_request_timeout_seconds: int = Field(default=120, gt=0, le=600)
    gemini_file_processing_timeout_seconds: int = Field(default=300, gt=0, le=1800)

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        env_file_encoding="utf-8",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


def validate_environment(settings: Settings) -> None:
    if settings.database_backend not in {"sqlite", "supabase"}:
        raise ValueError("DATABASE_BACKEND must be sqlite or supabase")
    if settings.storage_backend not in {"local", "supabase"}:
        raise ValueError("STORAGE_BACKEND must be local or supabase")

    if settings.supabase_url:
        parsed = urlsplit(settings.supabase_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("SUPABASE_URL must be an absolute HTTP(S) URL")

    if settings.supabase_db_url:
        parsed = urlsplit(settings.supabase_db_url.get_secret_value())
        if parsed.scheme not in {"postgres", "postgresql"} or not parsed.netloc:
            raise ValueError(
                "SUPABASE_DB_URL must be a PostgreSQL connection URL"
            )

    if settings.database_backend == "supabase":
        if not settings.supabase_url:
            raise ValueError(
                "SUPABASE_URL is required when DATABASE_BACKEND=supabase"
            )
        if not settings.supabase_service_role_key:
            raise ValueError(
                "SUPABASE_SERVICE_ROLE_KEY is required "
                "when DATABASE_BACKEND=supabase"
            )
        if settings.supabase_project_id:
            try:
                UUID(settings.supabase_project_id)
            except ValueError as exc:
                url_project_ref = (
                    urlsplit(settings.supabase_url).hostname or ""
                ).split(".")[0]
                if settings.supabase_project_id != url_project_ref:
                    raise ValueError(
                        "SUPABASE_PROJECT_ID must be the UUID of an existing "
                        "public.projects.id, not the Supabase project reference"
                    ) from exc
                warnings.warn(
                    "SUPABASE_PROJECT_ID is the Supabase URL project reference, "
                    "not a public.projects.id UUID. The backend will automatically "
                    "select the latest project created by AI Content Creator.",
                    RuntimeWarning,
                    stacklevel=2,
                )
        else:
            warnings.warn(
                "SUPABASE_PROJECT_ID is unset. Authenticated project creation "
                "is available; the backend will select the latest AI Content "
                "Creator project for media operations.",
                RuntimeWarning,
                stacklevel=2,
            )
        if settings.storage_backend != "supabase":
            raise ValueError(
                "STORAGE_BACKEND=supabase is required "
                "when DATABASE_BACKEND=supabase"
            )
