import sqlite3
from pathlib import Path
from typing import Generator

from fastapi import HTTPException

from app.core.config import get_settings
from app.services.media_repository import create_media_repository


CREATE_MEDIA_ASSETS_TABLE = """
CREATE TABLE IF NOT EXISTS media_assets (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    original_filename VARCHAR(255) NOT NULL,
    content_type VARCHAR(100) NOT NULL,
    size_bytes INTEGER NOT NULL,
    storage_key VARCHAR(512) NOT NULL UNIQUE,
    created_at DATETIME NOT NULL
)
"""

CREATE_MEDIA_OBJECTS_TABLE = """
CREATE TABLE IF NOT EXISTS media_objects (
    storage_key VARCHAR(512) NOT NULL PRIMARY KEY,
    content_type VARCHAR(100) NOT NULL,
    data BLOB NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

CREATE_PROVIDER_STATUS_TABLE = """
CREATE TABLE IF NOT EXISTS provider_status (
    provider_id VARCHAR(40) NOT NULL,
    capability VARCHAR(40) NOT NULL,
    connection_status VARCHAR(20) NOT NULL DEFAULT 'Not Tested',
    model_status VARCHAR(20) NOT NULL DEFAULT 'Not Tested',
    generation_status VARCHAR(20) NOT NULL DEFAULT 'Not Tested',
    status_detail VARCHAR(500) NOT NULL DEFAULT '',
    quota_info VARCHAR(500) NOT NULL DEFAULT 'Not reported by provider API',
    quota_reset_at DATETIME,
    checked_at DATETIME,
    PRIMARY KEY (provider_id, capability)
)
"""

CREATE_PROVIDER_PREFERENCES_TABLE = """
CREATE TABLE IF NOT EXISTS provider_preferences (
    capability VARCHAR(40) NOT NULL PRIMARY KEY,
    primary_provider VARCHAR(40) NOT NULL,
    fallback_provider VARCHAR(40),
    allow_fallback INTEGER NOT NULL DEFAULT 0 CHECK (allow_fallback IN (0, 1))
)
"""


def _database_path(database_url: str | None = None) -> str:
    url = database_url or get_settings().database_url
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise ValueError(
            "The sqlite3 backend requires DATABASE_URL in sqlite:///path.db format"
        )

    path = url[len(prefix) :]
    if not path:
        raise ValueError("DATABASE_URL must include a SQLite database path")
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path


def connect_database(database_url: str | None = None) -> sqlite3.Connection:
    connection = sqlite3.connect(
        _database_path(database_url),
        timeout=30,
        check_same_thread=False,
    )
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database(database_url: str | None = None) -> None:
    connection = connect_database(database_url)
    try:
        connection.execute(CREATE_MEDIA_ASSETS_TABLE)
        connection.execute(CREATE_MEDIA_OBJECTS_TABLE)
        connection.execute(CREATE_PROVIDER_STATUS_TABLE)
        connection.execute(CREATE_PROVIDER_PREFERENCES_TABLE)
        connection.executemany(
            """
            INSERT OR IGNORE INTO provider_preferences (
                capability, primary_provider, fallback_provider, allow_fallback
            ) VALUES (?, ?, ?, 0)
            """,
            [
                ("text", "gemini", "groq"),
                ("image_generation", "gemini", None),
                ("video_generation", "gemini", None),
            ],
        )
        connection.commit()
    finally:
        connection.close()


def get_db() -> Generator[sqlite3.Connection, None, None]:
    connection = connect_database()
    try:
        yield connection
    finally:
        connection.close()


def get_media_repository():
    try:
        return create_media_repository(get_settings())
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
