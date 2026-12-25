import http.client
import base64
import io
import json
import shutil
import sqlite3
import ssl
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Iterator
from urllib.parse import quote, urlsplit


class StorageError(Exception):
    pass


class StorageNotFound(StorageError):
    pass


def is_service_role_key(value: str) -> bool:
    """Recognize current opaque secret keys and legacy service-role JWTs."""
    if value.startswith("sb_secret_"):
        return True
    parts = value.split(".")
    if len(parts) != 3:
        return False
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "==="))
    except (ValueError, json.JSONDecodeError):
        return False
    return payload.get("role") == "service_role"


def _file_chunks(source, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
    try:
        while chunk := source.read(chunk_size):
            yield chunk
    finally:
        source.close()


class LocalStorage:
    def __init__(self, root: str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, source: SpooledTemporaryFile, key: str, _content_type: str, _size: int) -> None:
        destination = self._resolve_key(key)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            source.seek(0)
            with destination.open("wb") as target:
                shutil.copyfileobj(source, target)
        except OSError as exc:
            raise StorageError(f"Could not write media to local storage: {exc}") from exc

    def delete(self, key: str) -> None:
        path = self._resolve_key(key)
        try:
            if path.exists():
                path.unlink()
        except OSError as exc:
            raise StorageError(f"Could not remove media from local storage: {exc}") from exc

    def open(self, key: str) -> tuple[Iterator[bytes], int]:
        path = self._resolve_key(key)
        try:
            size = path.stat().st_size
            return _file_chunks(path.open("rb")), size
        except FileNotFoundError as exc:
            raise StorageNotFound(f"Media object does not exist: {key}") from exc
        except OSError as exc:
            raise StorageError(f"Could not read media from local storage: {exc}") from exc

    def _resolve_key(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root not in path.parents:
            raise StorageError("Invalid local storage key")
        return path


class SQLiteStorage:
    """Store new local media bytes as SQLite BLOBs, with legacy file fallback."""

    def __init__(self, database_url: str, legacy_root: str):
        self.database_url = database_url
        self.legacy = LocalStorage(legacy_root)

    def _connect(self):
        # Import at call time to avoid the database/repository/storage import cycle.
        from app.db.database import connect_database

        return connect_database(self.database_url)

    def put(self, source: SpooledTemporaryFile, key: str, content_type: str, size: int) -> None:
        try:
            source.seek(0)
            content = source.read()
            if len(content) != size:
                raise StorageError("Media stream ended before the declared content length")
            connection = self._connect()
            try:
                connection.execute(
                    "INSERT OR REPLACE INTO media_objects (storage_key, content_type, data) VALUES (?, ?, ?)",
                    (key, content_type, sqlite3.Binary(content)),
                )
                connection.commit()
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise StorageError(f"Could not save media bytes in SQLite: {exc}") from exc

    def delete(self, key: str) -> None:
        connection = self._connect()
        try:
            connection.execute("DELETE FROM media_objects WHERE storage_key = ?", (key,))
            connection.commit()
        except sqlite3.Error as exc:
            raise StorageError(f"Could not remove media bytes from SQLite: {exc}") from exc
        finally:
            connection.close()
        # Remove any legacy file left from older local-storage versions.
        self.legacy.delete(key)

    def open(self, key: str) -> tuple[Iterator[bytes], int]:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT data FROM media_objects WHERE storage_key = ?", (key,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise StorageError(f"Could not read media bytes from SQLite: {exc}") from exc
        finally:
            connection.close()
        if row is None:
            return self.legacy.open(key)
        content = bytes(row[0])
        return _file_chunks(io.BytesIO(content)), len(content)


class SupabaseStorage:
    def __init__(
        self,
        url: str,
        service_role_key: str,
        bucket: str,
        anon_key: str | None = None,
    ):
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("SUPABASE_URL must be an absolute HTTP(S) URL")
        self.scheme = parsed.scheme
        self.host = parsed.netloc
        self.base_path = parsed.path.rstrip("/")
        self.service_role_key = service_role_key
        self.bucket = bucket
        self.anon_key = anon_key or service_role_key

    def put(self, source: SpooledTemporaryFile, key: str, content_type: str, size: int) -> None:
        self._put(source, key, content_type, size, self.service_role_key, self.service_role_key)

    def put_as_user(
        self,
        source: SpooledTemporaryFile,
        key: str,
        content_type: str,
        size: int,
        user_token: str,
    ) -> None:
        self._put(source, key, content_type, size, user_token, self.anon_key)

    def _put(
        self,
        source: SpooledTemporaryFile,
        key: str,
        content_type: str,
        size: int,
        bearer_token: str,
        api_key: str,
    ) -> None:
        object_path = quote(f"{self.bucket}/{key}", safe="/")
        path = f"{self.base_path}/storage/v1/object/{object_path}"
        connection = self._connection()
        try:
            connection.putrequest("POST", path)
            self._headers(connection, content_type, bearer_token, api_key)
            connection.putheader("Content-Length", str(size))
            connection.endheaders()
            source.seek(0)
            remaining = size
            while remaining:
                chunk = source.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise StorageError("Upload stream ended before the declared content length")
                connection.send(chunk)
                remaining -= len(chunk)
            response = connection.getresponse()
            body = response.read(2048).decode("utf-8", errors="replace")
            if response.status < 200 or response.status >= 300:
                raise StorageError(f"Supabase Storage returned HTTP {response.status}: {body}")
        except (OSError, http.client.HTTPException) as exc:
            raise StorageError(f"Could not upload to Supabase Storage: {exc}") from exc
        finally:
            connection.close()

    def delete(self, key: str) -> None:
        self._delete(key, self.service_role_key, self.service_role_key)

    def delete_as_user(self, key: str, user_token: str) -> None:
        self._delete(key, user_token, self.anon_key)

    def _delete(self, key: str, bearer_token: str, api_key: str) -> None:
        path = f"{self.base_path}/storage/v1/object/{quote(self.bucket, safe='')}"
        payload = json.dumps({"prefixes": [key]}).encode("utf-8")
        connection = self._connection()
        try:
            connection.putrequest("DELETE", path)
            self._headers(connection, "application/json", bearer_token, api_key)
            connection.putheader("Content-Length", str(len(payload)))
            connection.endheaders()
            connection.send(payload)
            response = connection.getresponse()
            body = response.read(2048).decode("utf-8", errors="replace")
            if response.status < 200 or response.status >= 300:
                raise StorageError(f"Supabase Storage delete returned HTTP {response.status}: {body}")
        except (OSError, http.client.HTTPException) as exc:
            raise StorageError(f"Could not delete from Supabase Storage: {exc}") from exc
        finally:
            connection.close()

    def open(self, key: str) -> tuple[Iterator[bytes], int]:
        return self._open(key, self.service_role_key, self.service_role_key)

    def open_as_user(self, key: str, user_token: str) -> tuple[Iterator[bytes], int]:
        return self._open(key, user_token, self.anon_key)

    def _open(
        self,
        key: str,
        bearer_token: str,
        api_key: str,
    ) -> tuple[Iterator[bytes], int]:
        object_path = quote(f"{self.bucket}/{key}", safe="/")
        path = f"{self.base_path}/storage/v1/object/{object_path}"
        connection = self._connection()
        try:
            connection.putrequest("GET", path)
            self._headers(
                connection,
                "application/octet-stream",
                bearer_token,
                api_key,
            )
            connection.endheaders()
            response = connection.getresponse()
            if response.status == 404:
                response.read(2048)
                raise StorageNotFound(f"Supabase media object does not exist: {key}")
            if response.status < 200 or response.status >= 300:
                body = response.read(2048).decode("utf-8", errors="replace")
                raise StorageError(f"Supabase Storage returned HTTP {response.status}: {body}")
            content_length = response.getheader("Content-Length")
            if content_length is None:
                response.read(2048)
                raise StorageError("Supabase Storage response has no Content-Length")

            def chunks() -> Iterator[bytes]:
                try:
                    while chunk := response.read(64 * 1024):
                        yield chunk
                except (OSError, http.client.HTTPException) as exc:
                    raise StorageError(f"Could not read from Supabase Storage: {exc}") from exc
                finally:
                    connection.close()

            return chunks(), int(content_length)
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            raise StorageError(f"Could not download from Supabase Storage: {exc}") from exc
        except Exception:
            connection.close()
            raise

    def _connection(self):
        if self.scheme == "https":
            return http.client.HTTPSConnection(self.host, context=ssl.create_default_context(), timeout=30)
        return http.client.HTTPConnection(self.host, timeout=30)

    def _headers(
        self,
        connection,
        content_type: str,
        bearer_token: str,
        api_key: str,
    ) -> None:
        connection.putheader("Authorization", f"Bearer {bearer_token}")
        connection.putheader("apikey", api_key)
        connection.putheader("Content-Type", content_type)


def create_storage(settings):
    if settings.storage_backend == "local":
        return SQLiteStorage(settings.database_url, settings.local_storage_path)
    if settings.storage_backend == "supabase":
        if not settings.supabase_url or not settings.supabase_service_role_key:
            raise ValueError(
                "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required for Supabase Storage"
            )
        if not is_service_role_key(settings.supabase_service_role_key.get_secret_value()):
            raise ValueError("SUPABASE_SERVICE_ROLE_KEY must contain a backend-only service role key")
        return SupabaseStorage(
            settings.supabase_url,
            settings.supabase_service_role_key.get_secret_value(),
            settings.supabase_storage_bucket,
            settings.supabase_anon_key.get_secret_value()
            if settings.supabase_anon_key
            else None,
        )
    raise ValueError(f"Unsupported STORAGE_BACKEND: {settings.storage_backend}")
