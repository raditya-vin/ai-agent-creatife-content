from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "development"
    database_url: str = "sqlite:///./data/content_creator.db"
    storage_backend: str = "local"
    local_storage_path: str = "./data/media"
    max_upload_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]
    supabase_url: str | None = None
    supabase_service_role_key: SecretStr | None = None
    supabase_storage_bucket: str = "media"
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_image_model: str = "gemini-nano-banana-3"
    gemini_video_model: str = "gemini-omni-1.2-flash"
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-20b"
    gemini_request_timeout_seconds: int = Field(default=120, gt=0, le=600)
    gemini_file_processing_timeout_seconds: int = Field(default=300, gt=0, le=1800)

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")


@lru_cache
def get_settings() -> Settings:
    return Settings()
