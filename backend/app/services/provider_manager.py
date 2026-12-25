import base64
import binascii
import http.client
import json
import re
import ssl
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, TypeVar
from urllib.parse import quote

from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.services.content_analysis import (
    AnalysisNotConfigured,
    AnalysisProviderError,
    GeminiContentAnalysisAgent,
)


_KEYRING_SERVICE = "ai-creative-content-generator"
_MAX_JSON_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_GENERATED_RESPONSE_BYTES = 150 * 1024 * 1024
_RETRY_AFTER_PATTERN = re.compile(r"(\d+(?:\.\d+)?)([hms])")
TModel = TypeVar("TModel", bound=BaseModel)
GenerationCapability = Literal["text", "image_generation", "video_generation"]


class CredentialStoreUnavailable(Exception):
    pass


class ProviderNotConfigured(Exception):
    pass


class ProviderModelUnavailable(Exception):
    pass


class GenerationTestResult(BaseModel):
    message: str


class KeyringCredentialStore:
    def _keyring(self):
        if sys.platform != "win32":
            raise CredentialStoreUnavailable(
                "Provider keys require the Windows Credential Manager on this local setup."
            )
        try:
            import keyring
        except ImportError as exc:
            raise CredentialStoreUnavailable(
                "Secure key storage is unavailable. Install the backend requirements."
            ) from exc

        backend = keyring.get_keyring()
        if (
            type(backend).__module__ != "keyring.backends.Windows"
            or type(backend).__name__ != "WinVaultKeyring"
        ):
            raise CredentialStoreUnavailable(
                "The Windows Credential Manager backend is unavailable; refusing insecure key storage."
            )
        return keyring

    def get(self, provider_id: str) -> str | None:
        keyring = self._keyring()
        try:
            return keyring.get_password(_KEYRING_SERVICE, provider_id)
        except (OSError, keyring.errors.KeyringError) as exc:
            raise CredentialStoreUnavailable(
                "Could not read the provider key from Windows Credential Manager."
            ) from exc

    def set(self, provider_id: str, api_key: str) -> None:
        keyring = self._keyring()
        try:
            keyring.set_password(_KEYRING_SERVICE, provider_id, api_key)
        except (OSError, keyring.errors.KeyringError) as exc:
            raise CredentialStoreUnavailable(
                "Could not save the provider key in Windows Credential Manager."
            ) from exc

    def delete(self, provider_id: str) -> None:
        keyring = self._keyring()
        try:
            keyring.delete_password(_KEYRING_SERVICE, provider_id)
        except keyring.errors.PasswordDeleteError:
            return
        except (OSError, keyring.errors.KeyringError) as exc:
            raise CredentialStoreUnavailable(
                "Could not remove the provider key from Windows Credential Manager."
            ) from exc


@dataclass(frozen=True)
class ProviderDefinition:
    provider_id: str
    name: str
    capabilities: tuple[str, ...]
    pricing_note: str


PROVIDERS = {
    "gemini": ProviderDefinition(
        provider_id="gemini",
        name="Google Gemini",
        capabilities=("text", "image_understanding", "video_understanding", "image_generation", "video_generation"),
        pricing_note="Quota and billing depend on the Google project; this app does not enable billing.",
    ),
    "groq": ProviderDefinition(
        provider_id="groq",
        name="Groq",
        capabilities=("text",),
        pricing_note="Model usage can be paid; automatic fallback is disabled by default.",
    ),
}

CAPABILITY_MODELS = {
    "gemini": {
        "text": "gemini_model",
        "image_understanding": "gemini_model",
        "video_understanding": "gemini_model",
        "image_generation": "gemini_image_model",
        "video_generation": "gemini_video_model",
    },
    "groq": {"text": "groq_model"},
}


def _header_map(headers) -> dict[str, str]:
    return {str(name).lower(): str(value) for name, value in headers.items()}


def _retry_after_seconds(headers: dict[str, str]) -> float | None:
    value = headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _quota_exhausted(status_code: int, body: bytes) -> bool:
    if status_code != 429:
        return False
    text = body.decode("utf-8", errors="replace").lower()
    return any(
        term in text
        for term in ("quota", "resource_exhausted", "billing", "spend limit", "insufficient_quota")
    )


def _provider_error(
    provider_name: str,
    status_code: int,
    headers: dict[str, str],
    body: bytes,
) -> AnalysisProviderError:
    provider_code = None
    try:
        payload = json.loads(body)
        error = payload.get("error", {})
        if isinstance(error, dict):
            code = error.get("status") or error.get("code") or error.get("type")
            provider_code = str(code) if code is not None else None
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass

    exhausted = _quota_exhausted(status_code, body)
    if status_code == 401:
        message = f"{provider_name} rejected the API key (HTTP 401). Reconnect the provider."
    elif status_code == 403:
        message = f"{provider_name} denied access (HTTP 403). Check project and model permissions."
    elif exhausted:
        message = f"{provider_name} quota or spend limit is exhausted (HTTP 429). No retry was attempted."
    elif status_code == 429:
        message = f"{provider_name} rate limit reached (HTTP 429)."
    elif status_code == 503:
        message = f"{provider_name} is temporarily unavailable (HTTP 503)."
    else:
        message = f"{provider_name} API returned HTTP {status_code}."
    return AnalysisProviderError(
        message,
        status_code=status_code,
        provider_code=provider_code,
        retry_after_seconds=_retry_after_seconds(headers),
        quota_exhausted=exhausted,
        response_headers=headers,
    )


def _request_json(
    provider_name: str,
    host: str,
    method: str,
    path: str,
    headers: dict[str, str],
    *,
    body: bytes | None = None,
    timeout: int = 120,
    max_response_bytes: int = _MAX_JSON_RESPONSE_BYTES,
) -> tuple[dict, dict[str, str]]:
    for attempt in range(2):
        connection = http.client.HTTPSConnection(
            host,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            response_headers = _header_map(response.headers)
            response_body = response.read(max_response_bytes + 1)
            if len(response_body) > max_response_bytes:
                raise AnalysisProviderError(
                    f"{provider_name} response exceeded the size limit."
                )
            if response.status < 200 or response.status >= 300:
                error = _provider_error(
                    provider_name,
                    response.status,
                    response_headers,
                    response_body,
                )
                can_retry = attempt == 0 and (
                    response.status == 503
                    or (
                        response.status == 429
                        and not error.quota_exhausted
                        and error.retry_after_seconds is not None
                    )
                )
                if can_retry:
                    delay = error.retry_after_seconds
                    time.sleep(min(delay if delay is not None else 1.0, 2.0))
                    continue
                if response.status == 503:
                    error.args = (f"{provider_name} is temporarily unavailable (HTTP 503) after one retry.",)
                raise error
            try:
                result = json.loads(response_body)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise AnalysisProviderError(
                    f"{provider_name} returned invalid JSON."
                ) from exc
            if not isinstance(result, dict):
                raise AnalysisProviderError(
                    f"{provider_name} returned an invalid response."
                )
            return result, response_headers
        except AnalysisProviderError:
            raise
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            raise AnalysisProviderError(
                f"Could not reach {provider_name}: {exc}"
            ) from exc
        finally:
            connection.close()
    raise AnalysisProviderError(f"{provider_name} request could not be completed.")


def _duration_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        pass
    matches = list(_RETRY_AFTER_PATTERN.finditer(value))
    if not matches:
        return None
    multipliers = {"h": 3600, "m": 60, "s": 1}
    return sum(float(match.group(1)) * multipliers[match.group(2)] for match in matches)


class ProviderManager:
    def __init__(self, settings: Settings, credential_store=None):
        self.settings = settings
        self.credentials = credential_store or KeyringCredentialStore()
        self.last_provider_id: str | None = None
        self.last_model: str | None = None

    def _environment_key(self, provider_id: str) -> str | None:
        secret = getattr(
            self.settings,
            "gemini_api_key" if provider_id == "gemini" else "groq_api_key",
            None,
        )
        if secret is None:
            return None
        value = secret.get_secret_value().strip()
        return value or None

    def api_key(self, provider_id: str) -> tuple[str | None, str]:
        try:
            stored = self.credentials.get(provider_id)
        except CredentialStoreUnavailable:
            stored = None
        if stored:
            return stored, "Windows Credential Manager"
        environment = self._environment_key(provider_id)
        if environment:
            return environment, "Environment"
        return None, "Not Configured"

    def store_api_key(self, provider_id: str, api_key: str) -> None:
        self._validate_provider_id(provider_id)
        if not api_key.strip():
            raise ValueError("API key must not be empty.")
        self.credentials.set(provider_id, api_key.strip())

    def disconnect(self, provider_id: str) -> str:
        self._validate_provider_id(provider_id)
        self.credentials.delete(provider_id)
        if self._environment_key(provider_id):
            return "The keyring key was removed, but this provider remains configured by environment."
        return "Provider key removed from Windows Credential Manager."

    @staticmethod
    def _validate_provider_id(provider_id: str) -> None:
        if provider_id not in PROVIDERS:
            raise ValueError("Unknown provider.")

    def _model_id(self, provider_id: str, capability: str) -> str:
        self._validate_provider_id(provider_id)
        setting_name = CAPABILITY_MODELS[provider_id].get(capability)
        if setting_name is None:
            raise ValueError(f"{PROVIDERS[provider_id].name} does not support {capability}.")
        return str(getattr(self.settings, setting_name))

    def gemini_agent(self) -> GeminiContentAnalysisAgent:
        api_key, _ = self.api_key("gemini")
        if not api_key:
            raise AnalysisNotConfigured(
                "Gemini is not configured. Connect it in AI Provider Settings or set GEMINI_API_KEY on the backend."
            )
        return GeminiContentAnalysisAgent(
            api_key=api_key,
            model=self.settings.gemini_model,
            request_timeout_seconds=self.settings.gemini_request_timeout_seconds,
            file_processing_timeout_seconds=self.settings.gemini_file_processing_timeout_seconds,
        )

    def _provider_headers(self, provider_id: str, api_key: str) -> dict[str, str]:
        if provider_id == "gemini":
            return {"x-goog-api-key": api_key}
        return {"Authorization": f"Bearer {api_key}"}

    def _list_provider_models(self, provider_id: str, api_key: str) -> tuple[set[str], dict[str, str]]:
        if provider_id == "gemini":
            models: set[str] = set()
            page_token = None
            headers = self._provider_headers(provider_id, api_key)
            for _ in range(10):
                path = "/v1beta/models?pageSize=1000"
                if page_token:
                    path += f"&pageToken={quote(page_token, safe='')}"
                response, response_headers = _request_json(
                    "Gemini",
                    "generativelanguage.googleapis.com",
                    "GET",
                    path,
                    headers,
                    timeout=self.settings.gemini_request_timeout_seconds,
                )
                for model in response.get("models", []):
                    if isinstance(model, dict) and isinstance(model.get("name"), str):
                        models.add(model["name"].removeprefix("models/"))
                page_token = response.get("nextPageToken")
                if not page_token:
                    return models, response_headers
            raise AnalysisProviderError("Gemini model listing exceeded the pagination limit.")

        response, response_headers = _request_json(
            "Groq",
            "api.groq.com",
            "GET",
            "/openai/v1/models",
            self._provider_headers(provider_id, api_key),
            timeout=self.settings.gemini_request_timeout_seconds,
        )
        models = {
            item["id"]
            for item in response.get("data", [])
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        return models, response_headers

    def test_connection(self, db, provider_id: str) -> dict[str, object]:
        self._validate_provider_id(provider_id)
        api_key, key_source = self.api_key(provider_id)
        if not api_key:
            raise ProviderNotConfigured(f"{PROVIDERS[provider_id].name} has no configured API key.")
        try:
            available_models, headers = self._list_provider_models(provider_id, api_key)
        except AnalysisProviderError as exc:
            self._record_connection_failure(db, provider_id, exc)
            raise

        now = datetime.now(timezone.utc).isoformat()
        model_statuses: dict[str, str] = {}
        for capability in PROVIDERS[provider_id].capabilities:
            if capability not in CAPABILITY_MODELS[provider_id]:
                continue
            model_id = self._model_id(provider_id, capability)
            model_status = "Available" if model_id in available_models else "Unavailable"
            model_statuses[capability] = model_status
            db.execute(
                """
                INSERT INTO provider_status (
                    provider_id, capability, connection_status, model_status,
                    generation_status, status_detail, quota_info, checked_at
                ) VALUES (?, ?, 'Verified', ?, 'Not Tested', ?, ?, ?)
                ON CONFLICT(provider_id, capability) DO UPDATE SET
                    connection_status='Verified',
                    model_status=excluded.model_status,
                    generation_status=CASE
                        WHEN provider_status.model_status != excluded.model_status THEN 'Not Tested'
                        ELSE provider_status.generation_status
                    END,
                    status_detail=excluded.status_detail,
                    checked_at=excluded.checked_at
                """,
                (
                    provider_id,
                    capability,
                    model_status,
                    f"Model {model_id} {model_status.lower()} in the provider model list.",
                    "Not reported by provider API",
                    now,
                ),
            )
        db.commit()
        return {
            "provider_id": provider_id,
            "key_source": key_source,
            "connection_status": "Verified",
            "model_status": model_statuses,
            "quota_info": "Not reported by provider API",
            "checked_at": now,
            "provider_headers": {
                name: value
                for name, value in headers.items()
                if name.startswith("x-ratelimit-")
            },
        }

    def _record_connection_failure(self, db, provider_id: str, error: AnalysisProviderError) -> None:
        status = "Failed"
        detail = str(error)
        now = datetime.now(timezone.utc).isoformat()
        for capability in PROVIDERS[provider_id].capabilities:
            if capability not in CAPABILITY_MODELS[provider_id]:
                continue
            db.execute(
                """
                INSERT INTO provider_status (
                    provider_id, capability, connection_status, model_status,
                    generation_status, status_detail, quota_info, checked_at
                ) VALUES (?, ?, ?, 'Not Tested', 'Not Tested', ?, ?, ?)
                ON CONFLICT(provider_id, capability) DO UPDATE SET
                    connection_status=excluded.connection_status,
                    model_status='Not Tested',
                    generation_status='Not Tested',
                    status_detail=excluded.status_detail,
                    checked_at=excluded.checked_at
                """,
                (
                    provider_id,
                    capability,
                    status,
                    detail,
                    "Not reported by provider API",
                    now,
                ),
            )
        db.commit()

    def _record_generation(
        self,
        db,
        provider_id: str,
        capability: str,
        status: str,
        detail: str,
        headers: dict[str, str] | None = None,
        quota_exhausted: bool = False,
        retry_after_seconds: float | None = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        quota_values: dict[str, object] = {}
        quota_reset_at = None
        if headers:
            for name, field in (
                ("x-ratelimit-remaining-requests", "remaining_requests"),
                ("x-ratelimit-remaining-tokens", "remaining_tokens"),
                ("x-ratelimit-limit-requests", "limit_requests"),
                ("x-ratelimit-limit-tokens", "limit_tokens"),
            ):
                if name in headers:
                    try:
                        quota_values[field] = int(headers[name])
                    except ValueError:
                        continue
            reset_seconds = [
                _duration_seconds(headers.get(name))
                for name in (
                    "x-ratelimit-reset-requests",
                    "x-ratelimit-reset-tokens",
                )
            ]
            reset_seconds = [value for value in reset_seconds if value is not None]
            if reset_seconds and any(
                quota_values.get(field) == 0
                for field in ("remaining_requests", "remaining_tokens")
            ):
                quota_reset_at = (
                    now + timedelta(seconds=max(reset_seconds))
                ).isoformat()
        if quota_exhausted:
            quota_values["quota_exhausted"] = True
            if retry_after_seconds is not None:
                quota_reset_at = (
                    now + timedelta(seconds=max(0.0, retry_after_seconds))
                ).isoformat()
        quota_info = (
            json.dumps(quota_values, sort_keys=True)
            if quota_values
            else "Not reported by provider API"
        )
        db.execute(
            """
            INSERT INTO provider_status (
                provider_id, capability, connection_status, model_status,
                generation_status, status_detail, quota_info, quota_reset_at, checked_at
            ) VALUES (?, ?, 'Verified', 'Available', ?, ?, ?, ?, ?)
            ON CONFLICT(provider_id, capability) DO UPDATE SET
                generation_status=excluded.generation_status,
                status_detail=excluded.status_detail,
                quota_info=excluded.quota_info,
                quota_reset_at=excluded.quota_reset_at,
                checked_at=excluded.checked_at
            """,
            (
                provider_id,
                capability,
                status,
                detail,
                quota_info,
                quota_reset_at,
                now.isoformat(),
            ),
        )
        db.execute(
            """
            UPDATE provider_status
            SET quota_info = ?, quota_reset_at = ?
            WHERE provider_id = ? AND capability != ?
            """,
            (quota_info, quota_reset_at, provider_id, capability),
        )
        db.commit()

    def _is_known_quota_exhausted(self, db, provider_id: str, capability: str) -> bool:
        row = db.execute(
            """
            SELECT quota_info, quota_reset_at FROM provider_status
            WHERE provider_id = ? AND capability = ?
            """,
            (provider_id, capability),
        ).fetchone()
        if row is None:
            return False
        try:
            quota = json.loads(row["quota_info"])
        except (json.JSONDecodeError, TypeError):
            return False
        if quota.get("quota_exhausted") is True and not row["quota_reset_at"]:
            return True
        if not row["quota_reset_at"]:
            return False
        reset_at = datetime.fromisoformat(row["quota_reset_at"])
        if reset_at.tzinfo is None:
            reset_at = reset_at.replace(tzinfo=timezone.utc)
        if reset_at <= datetime.now(timezone.utc):
            return False
        if quota.get("quota_exhausted") is True:
            return True
        return quota.get("remaining_requests") == 0 or quota.get("remaining_tokens") == 0

    def _groq_structured(self, api_key: str, prompt: str, response_model: type[TModel]) -> tuple[TModel, dict[str, str]]:
        request = {
            "model": self.settings.groq_model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Return one JSON object matching this JSON Schema exactly: "
                        + json.dumps(response_model.model_json_schema(), ensure_ascii=False)
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
        }
        response, headers = _request_json(
            "Groq",
            "api.groq.com",
            "POST",
            "/openai/v1/chat/completions",
            {
                **self._provider_headers("groq", api_key),
                "Content-Type": "application/json",
            },
            body=json.dumps(request).encode("utf-8"),
            timeout=self.settings.gemini_request_timeout_seconds,
        )
        try:
            text = response["choices"][0]["message"]["content"]
            return response_model.model_validate_json(text), headers
        except (KeyError, IndexError, TypeError, ValidationError, ValueError) as exc:
            raise AnalysisProviderError(
                "Groq returned a response that does not match the required schema."
            ) from exc

    def _gemini_structured(self, api_key: str, prompt: str, response_model: type[TModel]) -> tuple[TModel, dict[str, str]]:
        gemini = GeminiContentAnalysisAgent(
            api_key=api_key,
            model=self.settings.gemini_model,
            request_timeout_seconds=self.settings.gemini_request_timeout_seconds,
            file_processing_timeout_seconds=self.settings.gemini_file_processing_timeout_seconds,
        )
        response = gemini.generate_structured(prompt, response_model)
        return response, {}

    def generate_structured_text(
        self,
        db,
        task: str,
        prompt: str,
        response_model: type[TModel],
    ) -> TModel:
        preference = db.execute(
            "SELECT * FROM provider_preferences WHERE capability = 'text'"
        ).fetchone()
        primary_id = preference["primary_provider"] if preference else "gemini"
        fallback_id = preference["fallback_provider"] if preference else "groq"
        allow_fallback = bool(preference["allow_fallback"]) if preference else False
        candidates = [primary_id]
        if (
            allow_fallback
            and fallback_id
            and fallback_id != primary_id
            and fallback_id in PROVIDERS
        ):
            fallback_row = db.execute(
                """
                SELECT connection_status, model_status FROM provider_status
                WHERE provider_id = ? AND capability = 'text'
                """,
                (fallback_id,),
            ).fetchone()
            if (
                fallback_row
                and fallback_row["connection_status"] == "Verified"
                and fallback_row["model_status"] == "Available"
                and not self._is_known_quota_exhausted(db, fallback_id, "text")
            ):
                candidates.append(fallback_id)

        failures: list[str] = []
        for provider_id in candidates:
            if self._is_known_quota_exhausted(db, provider_id, "text"):
                failures.append(
                    f"{PROVIDERS[provider_id].name} quota is exhausted; no request was sent."
                )
                continue
            api_key, _ = self.api_key(provider_id)
            if not api_key:
                failures.append(f"{PROVIDERS[provider_id].name} is not configured.")
                continue
            try:
                if provider_id == "groq":
                    result, headers = self._groq_structured(api_key, prompt, response_model)
                else:
                    result, headers = self._gemini_structured(api_key, prompt, response_model)
                self._record_generation(
                    db,
                    provider_id,
                    "text",
                    "Tested",
                    f"{task} generated successfully.",
                    headers,
                )
                self.last_provider_id = provider_id
                self.last_model = self._model_id(provider_id, "text")
                return result
            except AnalysisProviderError as exc:
                failures.append(str(exc))
                self._record_generation(
                    db,
                    provider_id,
                    "text",
                    "Failed",
                    str(exc),
                    exc.response_headers,
                    exc.quota_exhausted,
                    exc.retry_after_seconds,
                )
                if provider_id == candidates[-1]:
                    raise
        if failures and all("quota is exhausted" in failure for failure in failures):
            raise AnalysisProviderError(
                "All eligible text providers have known exhausted quotas. No request was sent.",
                status_code=429,
                quota_exhausted=True,
            )
        raise AnalysisNotConfigured("No configured provider is available for this text task. " + " ".join(failures))

    def _image_generation(self, api_key: str, prompt: str) -> tuple[bytes, str, dict[str, str]]:
        return self._gemini_media_generation(
            api_key,
            self.settings.gemini_image_model,
            (
                f"{prompt.strip()}\n\n"
                "Creative direction: produce a specific, non-generic composition. "
                "Avoid repeated stock-photo layouts, centered flat mockups, glossy gradients, "
                "generic AI aesthetics, and excessive text. Use deliberate art direction, "
                "natural asymmetry, varied scale, authentic materials, and editorial negative space."
            ),
            "image",
            {"type": "image"},
        )

    def _video_generation(self, api_key: str, prompt: str) -> tuple[bytes, str, dict[str, str]]:
        return self._gemini_media_generation(
            api_key,
            self.settings.gemini_video_model,
            prompt,
            "video",
            {"type": "video", "aspect_ratio": "9:16"},
        )

    def _gemini_media_generation(
        self,
        api_key: str,
        model: str,
        prompt: str,
        media_type: str,
        response_format: dict[str, str],
    ) -> tuple[bytes, str, dict[str, str]]:
        request = {
            "model": model,
            # Gemini Interactions expects a plain string for a text-to-image
            # request and returns the generated image in output_image.
            "input": prompt,
            "response_format": response_format,
        }
        response, headers = _request_json(
            "Gemini",
            "generativelanguage.googleapis.com",
            "POST",
            "/v1beta/interactions",
            {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            },
            body=json.dumps(request).encode("utf-8"),
            timeout=self.settings.gemini_request_timeout_seconds,
            max_response_bytes=_MAX_GENERATED_RESPONSE_BYTES,
        )
        if response.get("status") != "completed":
            raise AnalysisProviderError(
                f"Gemini {media_type} generation did not complete."
            )
        candidates = []
        output_image = response.get("output_image")
        if isinstance(output_image, dict):
            candidates.append(output_image)

        # Keep support for interleaved multimodal output and older responses.
        steps = response.get("steps", [])
        if not isinstance(steps, list):
            steps = []
        for step in steps:
            if not isinstance(step, dict):
                continue
            content_items = step.get("content", [])
            if isinstance(content_items, dict):
                content_items = [content_items]
            if not isinstance(content_items, list):
                continue
            for item in content_items:
                if not isinstance(item, dict) or item.get("type") != media_type:
                    continue
                candidates.append(item)

        for item in candidates:
            encoded = item.get("data")
            if not isinstance(encoded, str):
                continue
            try:
                content = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise AnalysisProviderError(
                    f"Gemini returned invalid {media_type} data."
                ) from exc
            if content:
                mime_type = item.get("mime_type")
                expected_prefix = "image/" if media_type == "image" else "video/"
                if not isinstance(mime_type, str) or not mime_type.startswith(expected_prefix):
                    mime_type = "image/png" if media_type == "image" else "video/mp4"
                return content, mime_type, headers
        raise AnalysisProviderError(f"Gemini returned no {media_type} output.")

    def generate_media(
        self,
        db,
        capability: GenerationCapability,
        prompt: str,
    ) -> tuple[str, str, bytes]:
        if capability not in ("image_generation", "video_generation"):
            raise ValueError("Media generation requires image_generation or video_generation.")
        preference = db.execute(
            "SELECT primary_provider FROM provider_preferences WHERE capability = ?",
            (capability,),
        ).fetchone()
        provider_id = preference["primary_provider"] if preference else "gemini"
        if provider_id != "gemini":
            raise ProviderModelUnavailable(
                f"{PROVIDERS.get(provider_id, PROVIDERS['gemini']).name} does not support {capability}."
            )
        status = db.execute(
            """
            SELECT connection_status, model_status FROM provider_status
            WHERE provider_id = ? AND capability = ?
            """,
            (provider_id, capability),
        ).fetchone()
        if not status or status["connection_status"] != "Verified":
            raise ProviderModelUnavailable("Test the provider connection before generating media.")
        if status["model_status"] != "Available":
            raise ProviderModelUnavailable(
                f"Configured model {self._model_id(provider_id, capability)} is not available."
            )
        api_key, _ = self.api_key(provider_id)
        if not api_key:
            raise ProviderNotConfigured(f"{PROVIDERS[provider_id].name} has no configured API key.")
        try:
            if capability == "image_generation":
                content, content_type, headers = self._image_generation(api_key, prompt)
                extension = ".png" if content_type == "image/png" else ".jpg"
            else:
                content, content_type, headers = self._video_generation(api_key, prompt)
                extension = ".mp4"
        except AnalysisProviderError as exc:
            self._record_generation(
                db,
                provider_id,
                capability,
                "Failed",
                str(exc),
                exc.response_headers,
                exc.quota_exhausted,
                exc.retry_after_seconds,
            )
            raise
        self._record_generation(
            db,
            provider_id,
            capability,
            "Tested",
            f"{capability.replace('_', ' ').capitalize()} completed successfully.",
            headers,
        )
        self.last_provider_id = provider_id
        self.last_model = self._model_id(provider_id, capability)
        return content_type, extension, content

    def test_generation(
        self,
        db,
        provider_id: str,
        capability: GenerationCapability,
        prompt: str,
    ) -> dict[str, object]:
        self._validate_provider_id(provider_id)
        if capability not in PROVIDERS[provider_id].capabilities:
            raise ValueError(f"{PROVIDERS[provider_id].name} does not support {capability}.")
        status = db.execute(
            """
            SELECT connection_status, model_status FROM provider_status
            WHERE provider_id = ? AND capability = ?
            """,
            (provider_id, capability),
        ).fetchone()
        if not status or status["connection_status"] != "Verified":
            raise ProviderModelUnavailable("Test the provider connection before generating.")
        if status["model_status"] != "Available":
            raise ProviderModelUnavailable(
                f"Configured model {self._model_id(provider_id, capability)} is not available."
            )
        api_key, _ = self.api_key(provider_id)
        if not api_key:
            raise ProviderNotConfigured(f"{PROVIDERS[provider_id].name} has no configured API key.")

        if capability == "text":
            try:
                if provider_id == "groq":
                    result, headers = self._groq_structured(
                        api_key,
                        prompt,
                        GenerationTestResult,
                    )
                else:
                    result, headers = self._gemini_structured(
                        api_key,
                        prompt,
                        GenerationTestResult,
                    )
                self._record_generation(
                    db,
                    provider_id,
                    capability,
                    "Tested",
                    "Text generation completed successfully.",
                    headers,
                )
                return {"text": result.message, "model": self._model_id(provider_id, capability)}
            except AnalysisProviderError as exc:
                self._record_generation(
                    db,
                    provider_id,
                    capability,
                    "Failed",
                    str(exc),
                    exc.response_headers,
                    exc.quota_exhausted,
                    exc.retry_after_seconds,
                )
                raise

        content_type, extension, content = self.generate_media(
            db,
            capability,
            prompt,
        )
        return {
            "content_type": content_type,
            "extension": extension,
            "content": content,
            "model": self._model_id(provider_id, capability),
        }

    def provider_status(self, db) -> dict[str, object]:
        providers = []
        for provider_id, definition in PROVIDERS.items():
            api_key, key_source = self.api_key(provider_id)
            model_statuses = {}
            generation_statuses = {}
            connection_statuses = {}
            details = {}
            model_names = {}
            for capability in definition.capabilities:
                setting_name = CAPABILITY_MODELS[provider_id].get(capability)
                if setting_name is None:
                    continue
                row = db.execute(
                    """
                    SELECT connection_status, model_status, generation_status,
                           status_detail, quota_info
                    FROM provider_status WHERE provider_id = ? AND capability = ?
                    """,
                    (provider_id, capability),
                ).fetchone()
                connection_statuses[capability] = (
                    row["connection_status"] if row else "Not Tested"
                )
                model_statuses[capability] = row["model_status"] if row else "Not Tested"
                generation_statuses[capability] = (
                    row["generation_status"] if row else "Not Tested"
                )
                details[capability] = row["status_detail"] if row else ""
                model_names[capability] = self._model_id(provider_id, capability)
            quota_row = db.execute(
                """
                SELECT quota_info FROM provider_status
                WHERE provider_id = ?
                ORDER BY checked_at DESC LIMIT 1
                """,
                (provider_id,),
            ).fetchone()
            try:
                quota_info = json.loads(quota_row["quota_info"]) if quota_row else None
            except (json.JSONDecodeError, TypeError):
                quota_info = None
            providers.append(
                {
                    "id": provider_id,
                    "name": definition.name,
                    "capabilities": list(definition.capabilities),
                    "key_status": "Key Configured" if api_key else "Not Configured",
                    "key_source": key_source,
                    "connection_status": connection_statuses,
                    "model_status": model_statuses,
                    "generation_status": generation_statuses,
                    "status_detail": details,
                    "models": model_names,
                    "quota_info": quota_info or "Not reported by provider API",
                    "pricing_note": definition.pricing_note,
                }
            )
        preferences = [
            dict(row)
            for row in db.execute(
                "SELECT capability, primary_provider, fallback_provider, allow_fallback FROM provider_preferences"
            ).fetchall()
        ]
        return {
            "providers": providers,
            "preferences": preferences,
            "key_storage": "Windows Credential Manager",
            "live_tests_are_manual": True,
        }

    def connect_status(self, provider_id: str) -> dict[str, str]:
        self._validate_provider_id(provider_id)
        api_key, key_source = self.api_key(provider_id)
        return {
            "provider_id": provider_id,
            "key_status": "Key Configured" if api_key else "Not Configured",
            "key_source": key_source,
            "connection_status": "Not Tested",
            "model_status": "Not Tested",
            "generation_status": "Not Tested",
        }

    def reset_status(self, db, provider_id: str) -> None:
        self._validate_provider_id(provider_id)
        db.execute("DELETE FROM provider_status WHERE provider_id = ?", (provider_id,))
        db.commit()

