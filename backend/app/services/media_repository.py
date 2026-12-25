from __future__ import annotations

from datetime import datetime
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID

from app.core.config import Settings
from app.db.models import MediaAsset
from app.services.storage import is_service_role_key
from app.services.supabase_api import SupabaseAPI, SupabaseAPIError


class MediaRepositoryError(Exception):
    pass


class MediaRepository(Protocol):
    def list(self) -> list[MediaAsset]: ...

    def get(self, media_id: str) -> MediaAsset | None: ...

    def list_by_ids(self, media_ids: list[str]) -> list[MediaAsset]: ...

    def insert(self, asset: MediaAsset) -> None: ...


def _asset(row: dict) -> MediaAsset:
    created_at = datetime.fromisoformat(row["created_at"])
    return MediaAsset(
        id=row["id"],
        original_filename=row["original_filename"],
        content_type=row["content_type"],
        size_bytes=row["size_bytes"],
        storage_key=row["object_key"],
        created_at=created_at,
        asset_url=row.get("asset_url"),
    )


class UserSupabaseMediaRepository:
    """Access media metadata through the verified user's JWT and project RLS."""

    def __init__(
        self,
        api: SupabaseAPI,
        user_token: str,
        user_id: str,
        project_id: str,
        bucket: str,
    ):
        self.api = api
        self.user_token = user_token
        self.user_id = str(UUID(user_id))
        self.project_id = str(UUID(project_id))
        self.bucket = bucket

    def _request(self, path: str, method: str = "GET", body=None, prefer=None):
        try:
            return self.api.request(path, self.user_token, method, body, prefer)
        except SupabaseAPIError as exc:
            raise MediaRepositoryError(
                f"Supabase media request failed (HTTP {exc.status}): {exc.message}"
            ) from exc

    def list(self) -> list[MediaAsset]:
        rows = self._request(
            "/rest/v1/media_files"
            "?select=id,original_filename,content_type,size_bytes,object_key,created_at,asset_url"
            f"&project_id=eq.{self.project_id}&order=created_at.desc"
        )
        return [_asset(row) for row in rows]

    def get(self, media_id: str) -> MediaAsset | None:
        rows = self._request(
            "/rest/v1/media_files"
            "?select=id,original_filename,content_type,size_bytes,object_key,created_at,asset_url"
            f"&id=eq.{media_id}&project_id=eq.{self.project_id}"
        )
        return _asset(rows[0]) if rows else None

    def get_by_object_key(self, object_key: str) -> MediaAsset | None:
        rows = self._request(
            "/rest/v1/media_files"
            "?select=id,original_filename,content_type,size_bytes,object_key,created_at,asset_url"
            f"&project_id=eq.{self.project_id}&object_key=eq.{object_key}"
        )
        return _asset(rows[0]) if rows else None

    def list_by_ids(self, media_ids: list[str]) -> list[MediaAsset]:
        if not media_ids:
            return []
        ids = ",".join(str(UUID(media_id)) for media_id in media_ids)
        rows = self._request(
            "/rest/v1/media_files"
            "?select=id,original_filename,content_type,size_bytes,object_key,created_at,asset_url"
            f"&id=in.({ids})&project_id=eq.{self.project_id}"
        )
        return [_asset(row) for row in rows]

    def insert(self, asset: MediaAsset) -> None:
        self._request(
            "/rest/v1/media_files?select=id",
            "POST",
            {
                "id": asset.id,
                "project_id": self.project_id,
                "uploaded_by": self.user_id,
                "original_filename": asset.original_filename,
                "content_type": asset.content_type,
                "size_bytes": asset.size_bytes,
                "bucket_id": self.bucket,
                "object_key": asset.storage_key,
                "asset_url": asset.asset_url,
            },
            "return=representation",
        )

    def delete(self, media_id: str) -> None:
        self._request(
            "/rest/v1/media_files"
            f"?id=eq.{UUID(media_id)}&project_id=eq.{self.project_id}",
            "DELETE",
            prefer="return=minimal",
        )


class SupabaseMediaRepository:
    def __init__(
        self,
        api: SupabaseAPI,
        service_role_key: str,
        project_id: str | None,
        bucket: str,
    ):
        self.api = api
        self.service_role_key = service_role_key
        self.project_id = str(UUID(project_id)) if project_id else None
        self.bucket = bucket
        self._uploader_id: str | None = None

    def _request(self, path: str, method: str = "GET", body=None, prefer=None):
        try:
            return self.api.request(
                path,
                self.service_role_key,
                method,
                body,
                prefer,
            )
        except SupabaseAPIError as exc:
            raise MediaRepositoryError(
                f"Supabase media metadata request failed (HTTP {exc.status}): {exc.message}"
            ) from exc

    def _ensure_project_owner(self) -> tuple[str, str]:
        if self.project_id is not None and self._uploader_id is not None:
            return self.project_id, self._uploader_id

        if self.project_id is None:
            apps = self._request(
                "/rest/v1/applications?select=id&slug=eq.ai-content-creator&limit=1"
            )
            projects = []
            if apps:
                try:
                    app_id = str(UUID(str(apps[0]["id"])))
                except (KeyError, TypeError, ValueError) as exc:
                    raise MediaRepositoryError(
                        "Supabase returned an invalid AI Content Creator application id"
                    ) from exc
                projects = self._request(
                    "/rest/v1/projects?select=id"
                    f"&created_by_app=eq.{app_id}&order=created_at.desc&limit=1"
                )
            if not projects:
                # Support a single project created before the app provenance
                # marker was added. Refuse to guess when several candidates exist.
                projects = self._request(
                    "/rest/v1/projects?select=id&created_by_app=is.null"
                    "&order=created_at.desc&limit=2"
                )
                if len(projects) > 1:
                    raise MediaRepositoryError(
                        "Several unassigned projects exist; set SUPABASE_PROJECT_ID "
                        "or create a project from the AI Content Creator dashboard"
                    )
            if not projects:
                raise MediaRepositoryError(
                    "No AI Content Creator project exists yet; create one from the dashboard"
                )
            try:
                self.project_id = str(UUID(str(projects[0]["id"])))
            except (KeyError, TypeError, ValueError) as exc:
                raise MediaRepositoryError(
                    "Supabase returned an invalid AI Content Creator project UUID"
                ) from exc

        rows = self._request(
            "/rest/v1/project_members?select=project_id,user_id"
            f"&project_id=eq.{self.project_id}&role=eq.owner&limit=1"
        )
        if not rows:
            raise MediaRepositoryError(
                "The selected project has no owner membership"
            )
        try:
            row_project_id = str(UUID(str(rows[0]["project_id"])))
            self._uploader_id = str(UUID(str(rows[0]["user_id"])))
        except (KeyError, TypeError, ValueError) as exc:
            raise MediaRepositoryError(
                "The selected project has an invalid owner membership"
            ) from exc
        if row_project_id != self.project_id:
            raise MediaRepositoryError("Supabase returned an owner for a different project")
        return self.project_id, self._uploader_id

    def list(self) -> list[MediaAsset]:
        project_id, _ = self._ensure_project_owner()
        rows = self._request(
            "/rest/v1/media_files"
            "?select=id,original_filename,content_type,size_bytes,object_key,created_at,asset_url"
            f"&project_id=eq.{project_id}&order=created_at.desc"
        )
        return [_asset(row) for row in rows]

    def get(self, media_id: str) -> MediaAsset | None:
        project_id, _ = self._ensure_project_owner()
        rows = self._request(
            "/rest/v1/media_files"
            "?select=id,original_filename,content_type,size_bytes,object_key,created_at,asset_url"
            f"&id=eq.{media_id}&project_id=eq.{project_id}"
        )
        return _asset(rows[0]) if rows else None

    def list_by_ids(self, media_ids: list[str]) -> list[MediaAsset]:
        if not media_ids:
            return []
        project_id, _ = self._ensure_project_owner()
        ids = ",".join(media_ids)
        rows = self._request(
            "/rest/v1/media_files"
            "?select=id,original_filename,content_type,size_bytes,object_key,created_at,asset_url"
            f"&id=in.({ids})&project_id=eq.{project_id}"
        )
        return [_asset(row) for row in rows]

    def insert(self, asset: MediaAsset) -> None:
        project_id, uploader_id = self._ensure_project_owner()
        payload = {
            "id": asset.id,
            "project_id": project_id,
            "uploaded_by": uploader_id,
            "original_filename": asset.original_filename,
            "content_type": asset.content_type,
            "size_bytes": asset.size_bytes,
            "bucket_id": self.bucket,
            "object_key": asset.storage_key,
            "asset_url": asset.asset_url,
        }
        self._request(
            "/rest/v1/media_files?select=id",
            "POST",
            payload,
            "return=representation",
        )


def create_media_repository(settings: Settings) -> MediaRepository | None:
    if settings.database_backend == "sqlite":
        return None
    if settings.database_backend != "supabase":
        raise ValueError("Unsupported DATABASE_BACKEND")
    if not settings.supabase_url or not settings.supabase_service_role_key:
        raise ValueError(
            "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required "
            "when DATABASE_BACKEND=supabase"
        )
    project_id = settings.supabase_project_id
    if project_id:
        try:
            project_id = str(UUID(project_id))
        except ValueError as exc:
            url_project_ref = (
                urlsplit(settings.supabase_url).hostname or ""
            ).split(".", 1)[0]
            if project_id != url_project_ref:
                raise ValueError(
                    "SUPABASE_PROJECT_ID must be a public.projects.id UUID "
                    "or the matching Supabase project reference"
                ) from exc
            project_id = None
    service_key = settings.supabase_service_role_key.get_secret_value()
    if not is_service_role_key(service_key):
        raise ValueError(
            "SUPABASE_SERVICE_ROLE_KEY must contain a backend-only service role key"
        )
    return SupabaseMediaRepository(
        SupabaseAPI(settings.supabase_url, service_key),
        service_key,
        project_id,
        settings.supabase_storage_bucket,
    )
