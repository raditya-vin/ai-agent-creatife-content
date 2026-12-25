"""Copy legacy SQLite media metadata and bytes into a selected Supabase project.

This is intentionally copy-only. It never deletes or edits the SQLite source.
Run from backend/ after the SQL migration and private Storage bucket are ready.
"""
import os
import re
import sqlite3
import sys
import hashlib
from pathlib import Path
from tempfile import SpooledTemporaryFile
from uuid import UUID

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import get_settings
from app.db.database import connect_database
from app.services.storage import StorageError, SQLiteStorage, SupabaseStorage, is_service_role_key
from app.services.supabase_api import SupabaseAPI, SupabaseAPIError


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: python scripts/migrate_sqlite_media.py <project-uuid>")
        return 2
    try:
        project_id = str(UUID(sys.argv[1]))
    except ValueError:
        print("Project id must be a UUID")
        return 2
    token = os.environ.get("SUPABASE_ACCESS_TOKEN", "").strip()
    settings = get_settings()
    if not settings.supabase_url or not settings.supabase_service_role_key:
        print("SUPABASE_URL and backend-only SUPABASE_SERVICE_ROLE_KEY are required")
        return 2
    service_key = settings.supabase_service_role_key.get_secret_value()
    if not is_service_role_key(service_key):
        print("SUPABASE_SERVICE_ROLE_KEY is not a backend service role key; migration was not started")
        return 2

    # Prefer a user's short-lived session token when supplied. For a local,
    # trusted migration run, the backend service key can instead resolve the
    # project owner and perform the copy without exposing a token in a shell.
    api_key = (
        settings.supabase_anon_key.get_secret_value()
        if token and settings.supabase_anon_key
        else service_key
    )
    api = SupabaseAPI(settings.supabase_url, api_key)
    try:
        if token:
            user = api.verify_user(token)
            user_id = str(UUID(user["id"]))
            project = api.request(
                f"/rest/v1/projects?select=id&id=eq.{project_id}", token
            )
            if not project:
                print("The signed-in user cannot access that project, or the project does not exist")
                return 1
        else:
            project = api.request(
                f"/rest/v1/projects?select=id&id=eq.{project_id}", service_key
            )
            if not project:
                print("The project does not exist in Supabase")
                return 1
            owners = api.request(
                "/rest/v1/project_members?select=user_id"
                f"&project_id=eq.{project_id}&role=eq.owner&limit=1",
                service_key,
            )
            if not owners:
                print("The Supabase project has no owner membership")
                return 1
            user_id = str(UUID(owners[0]["user_id"]))
            token = service_key
    except (SupabaseAPIError, KeyError, ValueError) as exc:
        print(f"Supabase preflight failed ({type(exc).__name__})")
        return 1

    source = SQLiteStorage(settings.database_url, settings.local_storage_path)
    target = SupabaseStorage(
        settings.supabase_url,
        service_key,
        settings.supabase_storage_bucket,
    )
    db = connect_database(settings.database_url)
    copied = skipped = 0
    try:
        rows = db.execute("SELECT * FROM media_assets ORDER BY created_at").fetchall()
        for row in rows:
            media_id = str(UUID(row["id"]))
            existing = api.request(
                f"/rest/v1/media_files?select=id,object_key,size_bytes&id=eq.{media_id}",
                token,
            )
            if existing:
                chunks, target_size = target.open(existing[0]["object_key"])
                try:
                    if target_size != existing[0]["size_bytes"]:
                        raise StorageError(
                            f"Existing target size mismatch for media {media_id}"
                        )
                    if sum(len(chunk) for chunk in chunks) != target_size:
                        raise StorageError(
                            f"Existing target stream ended early for media {media_id}"
                        )
                finally:
                    close = getattr(chunks, "close", None)
                    if close:
                        close()
                skipped += 1
                continue

            suffix = Path(row["original_filename"]).suffix.lower()
            suffix = suffix if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix) else ".bin"
            object_key = f"legacy/{media_id}{suffix}"
            chunks, size = source.open(row["storage_key"])
            if size != row["size_bytes"]:
                close = getattr(chunks, "close", None)
                if close:
                    close()
                raise StorageError(f"Source size mismatch for media {media_id}")
            try:
                with SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as staged:
                    written = 0
                    source_hash = hashlib.sha256()
                    for chunk in chunks:
                        staged.write(chunk)
                        written += len(chunk)
                        source_hash.update(chunk)
                    if written != size:
                        raise StorageError(f"Source ended early for media {media_id}")
                    # Remove an orphan from an interrupted prior run in this
                    # reserved legacy namespace, then copy the checked bytes.
                    target.delete(object_key)
                    staged.seek(0)
                    target.put(staged, object_key, row["content_type"], size)
            finally:
                close = getattr(chunks, "close", None)
                if close:
                    close()

            payload = {
                "id": media_id,
                "project_id": project_id,
                "uploaded_by": user_id,
                "original_filename": row["original_filename"],
                "content_type": row["content_type"],
                "size_bytes": size,
                "bucket_id": settings.supabase_storage_bucket,
                "object_key": object_key,
            }
            inserted = False
            try:
                api.request("/rest/v1/media_files?select=id", token, "POST", payload, "return=representation")
                inserted = True
                metadata = api.request(
                    "/rest/v1/media_files"
                    "?select=id,project_id,original_filename,content_type,size_bytes,bucket_id,object_key"
                    f"&id=eq.{media_id}",
                    token,
                )
                if not metadata:
                    raise StorageError(f"Metadata verification failed for media {media_id}")
                row_metadata = metadata[0]
                for field in (
                    "project_id",
                    "original_filename",
                    "content_type",
                    "size_bytes",
                    "bucket_id",
                    "object_key",
                ):
                    if str(row_metadata[field]) != str(payload[field]):
                        raise StorageError(
                            f"Metadata mismatch for media {media_id} field {field}"
                        )
                target_chunks, target_size = target.open(object_key)
                target_hash = hashlib.sha256()
                target_written = 0
                try:
                    for chunk in target_chunks:
                        target_hash.update(chunk)
                        target_written += len(chunk)
                finally:
                    close = getattr(target_chunks, "close", None)
                    if close:
                        close()
                if target_size != size or target_written != size:
                    raise StorageError(f"Target size mismatch for media {media_id}")
                if target_hash.digest() != source_hash.digest():
                    raise StorageError(f"Target checksum mismatch for media {media_id}")
            except SupabaseAPIError:
                if inserted:
                    api.request(
                        f"/rest/v1/media_files?id=eq.{media_id}",
                        token,
                        "DELETE",
                        prefer="return=representation",
                    )
                target.delete(object_key)
                raise
            except StorageError:
                if inserted:
                    api.request(
                        f"/rest/v1/media_files?id=eq.{media_id}",
                        token,
                        "DELETE",
                        prefer="return=representation",
                    )
                target.delete(object_key)
                raise
            copied += 1
    except (sqlite3.Error, StorageError, SupabaseAPIError, ValueError) as exc:
        print(f"Migration stopped ({type(exc).__name__}); SQLite source remains unchanged")
        return 1
    finally:
        db.close()
    print(f"Copied {copied} media row(s); skipped {skipped} already present. SQLite source retained.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
