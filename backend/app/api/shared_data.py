import json
import logging
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import get_settings
from app.services.media_repository import UserSupabaseMediaRepository
from app.services.supabase_api import SupabaseAPI, SupabaseAPIError

router = APIRouter(prefix="/api/shared", tags=["shared Supabase data"])
logger = logging.getLogger(__name__)


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=4000)
    created_by_app: UUID | None = None


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=4000)


class RowCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: dict[str, Any]


class RowUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: dict[str, Any]


def get_client(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):
        logger.warning(json.dumps({"event": "supabase_user_verification_failed", "reason": "bearer_token_missing"}))
        raise HTTPException(status_code=401, detail="A Supabase access token is required")
    token = authorization[7:].strip()
    if not token or len(token) > 8192:
        logger.warning(json.dumps({"event": "supabase_user_verification_failed", "reason": "bearer_token_invalid_shape"}))
        raise HTTPException(status_code=401, detail="Invalid bearer token")
    settings = get_settings()
    if not settings.supabase_url:
        raise HTTPException(status_code=503, detail="Supabase is not configured")
    api_key = settings.supabase_anon_key or settings.supabase_service_role_key
    if not api_key:
        raise HTTPException(status_code=503, detail="Supabase API key is not configured")
    client = SupabaseAPI(settings.supabase_url, api_key.get_secret_value())
    try:
        user = client.verify_user(token)
    except SupabaseAPIError as exc:
        logger.warning(json.dumps({
            "event": "supabase_user_verification_failed",
            "http_status": exc.status,
            "supabase_error": exc.message,
        }, sort_keys=True))
        if exc.status in (401, 403):
            raise HTTPException(status_code=401, detail="Supabase access token is invalid or expired") from exc
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    user_id = user.get("id") if isinstance(user, dict) else None
    try:
        UUID(str(user_id))
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="Supabase returned an invalid user identity")
    return client, token, str(user_id)


def call(client, token, method, path, body=None, prefer=None):
    try:
        result = client.request(path, token, method, body, prefer)
        return result
    except SupabaseAPIError as exc:
        if exc.status in (401, 403):
            resource = path.split("?", 1)[0]
            raise HTTPException(
                status_code=403,
                detail=f"Supabase denied {method} {resource} under its access policies",
            ) from exc
        if exc.status == 404:
            if path.split("?", 1)[0] == "/rest/v1/rpc/create_ai_content_project":
                project_ref = (urlsplit(get_settings().supabase_url or "").hostname or "").split(".", 1)[0]
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "Supabase project-creation function is missing. Apply "
                        "202612160002_secure_project_creation_rpc.sql in the "
                        f"Supabase SQL Editor for project '{project_ref}', then retry."
                    ),
                ) from exc
            raise HTTPException(status_code=404, detail="Supabase resource was not found") from exc
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc


def project_path(project_id: str):
    return "/rest/v1/projects?select=*&id=eq." + project_id


def get_project_media_repository(
    authorization: str | None,
    project_id: UUID,
    require_editor: bool = False,
) -> UserSupabaseMediaRepository:
    client, token, user_id = get_client(authorization)
    memberships = call(
        client,
        token,
        "GET",
        "/rest/v1/project_members?select=role"
        f"&project_id=eq.{project_id}&user_id=eq.{user_id}&limit=1",
    )
    if not memberships:
        raise HTTPException(status_code=403, detail="Project membership is required")
    role = memberships[0].get("role")
    if require_editor and role not in {"owner", "editor"}:
        raise HTTPException(status_code=403, detail="Project editor access is required")
    settings = get_settings()
    return UserSupabaseMediaRepository(
        client,
        token,
        user_id,
        str(project_id),
        settings.supabase_storage_bucket,
    )


@router.post("/projects", status_code=status.HTTP_201_CREATED)
def create_project(payload: ProjectCreate, auth=Depends(get_client)):
    client, token, user_id = auth
    # Ensure profiles row exists for users who predate the migration trigger.
    call(client, token, "POST", "/rest/v1/profiles", {"id": user_id}, "resolution=merge-duplicates,return=minimal")
    applications = call(
        client,
        token,
        "GET",
        "/rest/v1/applications?select=id&slug=eq.ai-content-creator&limit=1",
    )
    if not applications or not isinstance(applications[0], dict):
        raise HTTPException(status_code=503, detail="AI Content Creator application is not configured in Supabase")
    try:
        application_id = UUID(str(applications[0]["id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Supabase returned an invalid application identity") from exc
    if payload.created_by_app is not None and payload.created_by_app != application_id:
        raise HTTPException(status_code=422, detail="Project application identity is managed by the backend")
    rows = call(
        client,
        token,
        "POST",
        "/rest/v1/rpc/create_ai_content_project",
        {
            "project_name": payload.name.strip(),
            "project_description": payload.description.strip(),
            "application_id": str(application_id),
        },
    )
    if not rows or not isinstance(rows[0], dict):
        raise HTTPException(
            status_code=502,
            detail="Supabase did not return the created project row",
        )
    try:
        project_id = UUID(str(rows[0]["id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=502,
            detail="Supabase returned an invalid project identity",
        ) from exc
    return {**rows[0], "id": str(project_id)}


@router.get("/projects")
def list_projects(auth=Depends(get_client)):
    client, token, _ = auth
    return call(client, token, "GET", "/rest/v1/projects?select=*&order=updated_at.desc")


@router.get("/projects/{project_id}")
def get_project(project_id: UUID, auth=Depends(get_client)):
    client, token, _ = auth
    rows = call(client, token, "GET", project_path(str(project_id)))
    if not rows:
        raise HTTPException(status_code=404, detail="Project not found")
    return rows[0]


@router.patch("/projects/{project_id}")
def update_project(project_id: UUID, payload: ProjectUpdate, auth=Depends(get_client)):
    client, token, _ = auth
    patch = payload.model_dump(exclude_unset=True)
    if not patch:
        raise HTTPException(status_code=422, detail="At least one project field is required")
    rows = call(client, token, "PATCH", project_path(str(project_id)), patch, "return=representation")
    if not rows:
        raise HTTPException(status_code=404, detail="Project not found or update not allowed")
    return rows[0]


@router.delete("/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project(project_id: UUID, auth=Depends(get_client)):
    client, token, _ = auth
    rows = call(client, token, "DELETE", project_path(str(project_id)), prefer="return=representation")
    if not rows:
        raise HTTPException(status_code=404, detail="Project not found or delete not allowed")


RESOURCES = {
    "profiles": ("profiles", {"display_name"}),
    "applications": ("applications", {"slug", "display_name"}),
    "project-members": ("project_members", {"project_id", "user_id", "role"}),
    "media-files": ("media_files", {"project_id", "original_filename", "content_type", "size_bytes", "bucket_id", "object_key"}),
    "generated-contents": ("generated_contents", {"project_id", "content_type", "platform", "body"}),
    "content-history": ("content_history", {"project_id", "generated_content_id", "action", "details"}),
    "ai-jobs": ("ai_jobs", {"project_id", "status", "input", "result", "error_code"}),
    "integrations": ("integrations", {"app_id", "provider", "config", "secret_ref"}),
}


def resource_request(resource: str, auth, method: str, row_id: UUID | None = None, data=None):
    if resource not in RESOURCES:
        raise HTTPException(status_code=404, detail="Unknown shared resource")
    table, allowed = RESOURCES[resource]
    if resource == "project-members" and row_id is not None:
        raise HTTPException(
            status_code=422,
            detail="Project membership requires both project_id and user_id",
        )
    client, token, user_id = auth
    if method == "POST":
        unknown = set(data) - allowed
        if unknown:
            raise HTTPException(status_code=422, detail="Unsupported fields in request")
        owner_fields = {
            "profiles": "id",
            "generated-contents": "created_by",
            "media-files": "uploaded_by",
            "content-history": "actor_id",
            "ai-jobs": "requested_by",
            "integrations": "owner_id",
        }
        if resource in owner_fields:
            data = {**data, owner_fields[resource]: user_id}
        rows = call(client, token, "POST", f"/rest/v1/{table}?select=*", data, "return=representation")
        return rows[0] if rows else None
    if method == "GET":
        order_field = "added_at" if resource == "project-members" else "created_at"
        suffix = f"?select=*&order={order_field}.desc"
        if row_id:
            suffix = "?select=*&id=eq." + str(row_id)
        rows = call(client, token, "GET", f"/rest/v1/{table}{suffix}")
        if row_id:
            if not rows:
                raise HTTPException(status_code=404, detail="Resource not found")
            return rows[0]
        return rows
    if method == "PATCH":
        if set(data) - allowed:
            raise HTTPException(status_code=422, detail="Unsupported fields in request")
    return update_or_delete_resource(
        client,
        token,
        table,
        row_id,
        method,
        data,
    )


def member_path(project_id: UUID, user_id: UUID):
    return (
        "/rest/v1/project_members?select=*"
        f"&project_id=eq.{project_id}&user_id=eq.{user_id}"
    )


@router.get("/project-members/{project_id}/{user_id}")
def get_project_member(
    project_id: UUID,
    user_id: UUID,
    auth=Depends(get_client),
):
    client, token, _ = auth
    rows = call(client, token, "GET", member_path(project_id, user_id))
    if not rows:
        raise HTTPException(status_code=404, detail="Project membership not found")
    return rows[0]


@router.patch("/project-members/{project_id}/{user_id}")
def update_project_member(
    project_id: UUID,
    user_id: UUID,
    payload: RowUpdate,
    auth=Depends(get_client),
):
    if set(payload.data) != {"role"}:
        raise HTTPException(
            status_code=422,
            detail="Project membership updates accept role only",
        )
    client, token, _ = auth
    rows = call(
        client,
        token,
        "PATCH",
        member_path(project_id, user_id),
        payload.data,
        "return=representation",
    )
    if not rows:
        raise HTTPException(
            status_code=404,
            detail="Project membership not found or update not allowed",
        )
    return rows[0]


@router.delete(
    "/project-members/{project_id}/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_project_member(
    project_id: UUID,
    user_id: UUID,
    auth=Depends(get_client),
):
    client, token, _ = auth
    rows = call(
        client,
        token,
        "DELETE",
        member_path(project_id, user_id),
        prefer="return=representation",
    )
    if not rows:
        raise HTTPException(
            status_code=404,
            detail="Project membership not found or delete not allowed",
        )


def update_or_delete_resource(
    client,
    token,
    table: str,
    row_id: UUID,
    method: str,
    data=None,
):
    if method == "PATCH":
        rows = call(
            client,
            token,
            "PATCH",
            f"/rest/v1/{table}?id=eq.{row_id}",
            data,
            "return=representation",
        )
    else:
        rows = call(
            client,
            token,
            "DELETE",
            f"/rest/v1/{table}?id=eq.{row_id}",
            prefer="return=representation",
        )
    if not rows:
        raise HTTPException(
            status_code=404,
            detail="Resource not found or operation not allowed",
        )
    return rows[0]


@router.post("/{resource}", status_code=status.HTTP_201_CREATED)
def create_row(resource: str, payload: RowCreate, auth=Depends(get_client)):
    return resource_request(resource, auth, "POST", data=payload.data)


@router.get("/{resource}")
def list_rows(resource: str, auth=Depends(get_client)):
    return resource_request(resource, auth, "GET")


@router.get("/{resource}/{row_id}")
def get_row(resource: str, row_id: UUID, auth=Depends(get_client)):
    return resource_request(resource, auth, "GET", row_id=row_id)


@router.patch("/{resource}/{row_id}")
def update_row(resource: str, row_id: UUID, payload: RowUpdate, auth=Depends(get_client)):
    if not payload.data:
        raise HTTPException(status_code=422, detail="At least one field is required")
    return resource_request(resource, auth, "PATCH", row_id=row_id, data=payload.data)


@router.delete("/{resource}/{row_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_row(resource: str, row_id: UUID, auth=Depends(get_client)):
    resource_request(resource, auth, "DELETE", row_id=row_id)
