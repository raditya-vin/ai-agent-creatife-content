import http.client
import json
import shutil
import ssl
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Iterator
from urllib.parse import quote, urlsplit


class StorageError(Exception):
    pass


class StorageNotFound(StorageError):
    pass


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


class SupabaseStorage:
    def __init__(self, url: str, service_role_key: str, bucket: str):
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("SUPABASE_URL must be an absolute HTTP(S) URL")
        self.scheme = parsed.scheme
        self.host = parsed.netloc
        self.base_path = parsed.path.rstrip("/")
        self.service_role_key = service_role_key
        self.bucket = bucket

    def put(self, source: SpooledTemporaryFile, key: str, content_type: str, size: int) -> None:
        object_path = quote(f"{self.bucket}/{key}", safe="/")
        path = f"{self.base_path}/storage/v1/object/{object_path}"
        connection = self._connection()
        try:
            connection.putrequest("POST", path)
            self._headers(connection, content_type)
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
        path = f"{self.base_path}/storage/v1/object/{quote(self.bucket, safe='')}"
        payload = json.dumps({"prefixes": [key]}).encode("utf-8")
        connection = self._connection()
        try:
            connection.putrequest("DELETE", path)
            self._headers(connection, "application/json")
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
        object_path = quote(f"{self.bucket}/{key}", safe="/")
        path = f"{self.base_path}/storage/v1/object/{object_path}"
        connection = self._connection()
        try:
            connection.putrequest("GET", path)
            self._headers(connection, "application/octet-stream")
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

    def _headers(self, connection, content_type: str) -> None:
        connection.putheader("Authorization", f"Bearer {self.service_role_key}")
        connection.putheader("apikey", self.service_role_key)
        connection.putheader("Content-Type", content_type)


def create_storage(settings):
    if settings.storage_backend == "local":
        return LocalStorage(settings.local_storage_path)
    if settings.storage_backend == "supabase":
        if not settings.supabase_url or not settings.supabase_service_role_key:
            raise ValueError(
                "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required for Supabase Storage"
            )
        return SupabaseStorage(
            settings.supabase_url,
            settings.supabase_service_role_key.get_secret_value(),
            settings.supabase_storage_bucket,
        )
    raise ValueError(f"Unsupported STORAGE_BACKEND: {settings.storage_backend}")
