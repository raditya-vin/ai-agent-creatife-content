import base64
import http.client
import json
import logging
import ssl
import time
from typing import TypeVar
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ValidationError


logger = logging.getLogger(__name__)
_GEMINI_HOST = "generativelanguage.googleapis.com"
_INLINE_LIMIT_BYTES = 14_000_000
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
TModel = TypeVar("TModel", bound=BaseModel)


class AnalysisError(Exception):
    pass


class AnalysisNotConfigured(AnalysisError):
    pass


class AnalysisProviderError(AnalysisError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        provider_code: str | None = None,
        retry_after_seconds: float | None = None,
        quota_exhausted: bool = False,
        response_headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.provider_code = provider_code
        self.retry_after_seconds = retry_after_seconds
        self.quota_exhausted = quota_exhausted
        self.response_headers = response_headers or {}


class ContentAnalysis(BaseModel):
    summary: str
    visible_subjects: list[str]
    setting: str
    visual_style: str
    mood: list[str]
    dominant_colors: list[str]
    composition: str
    content_opportunities: list[str]
    video_key_moments: list[str]
    uncertainties: list[str]


class GeminiContentAnalysisAgent:
    def __init__(
        self,
        api_key: str | None,
        model: str,
        request_timeout_seconds: int,
        file_processing_timeout_seconds: int,
    ):
        if not api_key or not api_key.strip():
            raise AnalysisNotConfigured(
                "Gemini is not configured. Set GEMINI_API_KEY on the backend."
            )
        self.api_key = api_key.strip()
        self.model = model
        self.request_timeout_seconds = request_timeout_seconds
        self.file_processing_timeout_seconds = file_processing_timeout_seconds

    def analyze(
        self,
        media: bytes,
        content_type: str,
        filename: str,
    ) -> ContentAnalysis:
        media_input, file_name = self.prepare_media(media, content_type, filename)
        try:
            return self.generate_structured(
                "Analyze this media for a social-media content creator. Respond in "
                "Indonesian, describe only what is visible, and do not infer facts "
                "that cannot be established from the media. For photos, return an "
                "empty video_key_moments list. For videos, include approximate "
                "timestamps for useful moments. Put ambiguity in uncertainties.",
                ContentAnalysis,
                media_input,
            )
        finally:
            self.release_media(file_name)

    def prepare_media(
        self,
        media: bytes,
        content_type: str,
        filename: str,
    ) -> tuple[dict[str, str], str | None]:
        if not content_type.startswith(("image/", "video/", "audio/")):
            raise ValueError("Gemini media input must be an image, video, or audio file")
        if not media:
            raise ValueError("Cannot analyze an empty media file")

        modality = content_type.split("/", 1)[0]
        if len(media) <= _INLINE_LIMIT_BYTES:
            return (
                {
                    "type": modality,
                    "data": base64.b64encode(media).decode("ascii"),
                    "mime_type": content_type,
                },
                None,
            )

        file_uri, file_name = self._upload_file(media, content_type, filename)
        try:
            self._wait_for_file(file_name)
        except AnalysisProviderError:
            self.release_media(file_name)
            raise
        return (
            {"type": modality, "uri": file_uri, "mime_type": content_type},
            file_name,
        )

    def release_media(self, file_name: str | None) -> None:
        if file_name:
            self._delete_file(file_name)

    def generate_structured(
        self,
        prompt: str,
        response_model: type[TModel],
        media_input: dict[str, str] | None = None,
        response_schema: dict[str, object] | None = None,
    ) -> TModel:
        request = {
            "model": self.model,
            "input": [{"type": "text", "text": prompt}],
            "response_format": {
                "type": "text",
                "mime_type": "application/json",
                "schema": (
                    response_schema
                    if response_schema is not None
                    else response_model.model_json_schema()
                ),
            },
        }
        if media_input is not None:
            request["input"].append(media_input)
        response = self._request_json(
            "POST",
            "/v1beta/interactions",
            json.dumps(request).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        if response.get("status") != "completed":
            raise AnalysisProviderError(
                f"Gemini interaction did not complete (status: {response.get('status', 'unknown')})"
            )
        output_text = self._extract_output_text(response)
        try:
            return response_model.model_validate_json(output_text)
        except (ValidationError, ValueError) as exc:
            raise AnalysisProviderError(
                "Gemini returned a response that does not match the required schema"
            ) from exc

    def _upload_file(self, media: bytes, content_type: str, filename: str) -> tuple[str, str]:
        safe_name = filename.replace("\\", "/").rsplit("/", 1)[-1][:255] or "media"
        metadata = json.dumps({"file": {"display_name": safe_name}}).encode("utf-8")
        _, headers, _ = self._request(
            "POST",
            "/upload/v1beta/files",
            metadata,
            {
                "Content-Type": "application/json",
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Length": str(len(media)),
                "X-Goog-Upload-Header-Content-Type": content_type,
            },
        )
        upload_url = headers.get("X-Goog-Upload-URL")
        if not upload_url:
            raise AnalysisProviderError("Gemini Files API did not return an upload URL")

        parsed_url = urlsplit(upload_url)
        hostname = parsed_url.hostname or ""
        if (
            parsed_url.scheme != "https"
            or not parsed_url.netloc
            or not (hostname == "googleapis.com" or hostname.endswith(".googleapis.com"))
            or parsed_url.username
            or parsed_url.password
        ):
            raise AnalysisProviderError("Gemini Files API returned an invalid upload URL")

        upload_path = parsed_url.path
        if parsed_url.query:
            upload_path += f"?{parsed_url.query}"
        _, _, response_body = self._request(
            "POST",
            upload_path,
            media,
            {
                "Content-Length": str(len(media)),
                "X-Goog-Upload-Offset": "0",
                "X-Goog-Upload-Command": "upload, finalize",
            },
            host=parsed_url.netloc,
            include_api_key=False,
        )
        file_data = self._decode_json(response_body, "Gemini Files API upload")
        file_info = file_data.get("file")
        if not isinstance(file_info, dict):
            raise AnalysisProviderError("Gemini Files API returned no file metadata")
        file_uri = file_info.get("uri")
        file_name = file_info.get("name")
        if not isinstance(file_uri, str) or not isinstance(file_name, str):
            raise AnalysisProviderError("Gemini Files API returned incomplete file metadata")
        return file_uri, file_name

    def _wait_for_file(self, file_name: str) -> None:
        deadline = time.monotonic() + self.file_processing_timeout_seconds
        file_path = f"/v1beta/{quote(file_name, safe='/')}"
        while True:
            file_info = self._request_json("GET", file_path)
            state = file_info.get("state")
            if state == "ACTIVE":
                return
            if state == "FAILED":
                raise AnalysisProviderError("Gemini could not process the uploaded media")
            if time.monotonic() >= deadline:
                raise AnalysisProviderError("Timed out while Gemini processed the uploaded media")
            time.sleep(min(5, max(0, deadline - time.monotonic())))

    def _delete_file(self, file_name: str) -> None:
        try:
            self._request(
                "DELETE",
                f"/v1beta/{quote(file_name, safe='/')}",
            )
        except AnalysisProviderError:
            logger.warning("Could not delete the temporary Gemini media file", exc_info=True)

    def _request_json(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        *,
        host: str = _GEMINI_HOST,
        include_api_key: bool = True,
    ) -> dict:
        _, _, response_body = self._request(
            method,
            path,
            body,
            headers,
            host=host,
            include_api_key=include_api_key,
        )
        return self._decode_json(response_body, "Gemini API")

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        *,
        host: str = _GEMINI_HOST,
        include_api_key: bool = True,
    ) -> tuple[int, object, bytes]:
        request_headers = dict(headers or {})
        if include_api_key:
            request_headers["x-goog-api-key"] = self.api_key
        for attempt in range(2):
            connection = http.client.HTTPSConnection(
                host,
                timeout=self.request_timeout_seconds,
                context=ssl.create_default_context(),
            )
            try:
                connection.request(method, path, body=body, headers=request_headers)
                response = connection.getresponse()
                response_body = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(response_body) > _MAX_RESPONSE_BYTES:
                    raise AnalysisProviderError("Gemini API response exceeded the size limit")
                if response.status < 200 or response.status >= 300:
                    response_text = response_body.decode("utf-8", errors="replace")
                    provider_code = None
                    try:
                        error_data = json.loads(response_text)
                        error = error_data.get("error", {})
                        if isinstance(error, dict):
                            code = error.get("status") or error.get("code")
                            provider_code = str(code) if code is not None else None
                    except (json.JSONDecodeError, AttributeError):
                        pass
                    lowered = response_text.lower()
                    quota_exhausted = response.status == 429 and any(
                        term in lowered
                        for term in ("quota", "resource_exhausted", "billing", "spend limit")
                    )
                    retry_after = None
                    retry_after_header = response.getheader("Retry-After")
                    if retry_after_header:
                        try:
                            retry_after = max(0.0, float(retry_after_header))
                        except ValueError:
                            retry_after = None
                    should_retry = attempt == 0 and (
                        response.status == 503
                        or (
                            response.status == 429
                            and not quota_exhausted
                            and retry_after is not None
                        )
                    )
                    if should_retry:
                        time.sleep(min(retry_after if retry_after is not None else 1.0, 2.0))
                        continue

                    if response.status == 401:
                        message = "Gemini rejected the API key (HTTP 401). Reconnect the provider."
                    elif response.status == 403:
                        message = "Gemini denied access (HTTP 403). Check project and model permissions."
                    elif quota_exhausted:
                        message = "Gemini quota or spend limit is exhausted (HTTP 429). No retry was attempted."
                    elif response.status == 429:
                        message = "Gemini rate limit reached (HTTP 429). No further retry was attempted."
                    elif response.status == 503:
                        message = "Gemini is temporarily unavailable (HTTP 503) after one retry."
                    else:
                        message = f"Gemini API returned HTTP {response.status}."
                    raise AnalysisProviderError(
                        message,
                        status_code=response.status,
                        provider_code=provider_code,
                        retry_after_seconds=retry_after,
                        quota_exhausted=quota_exhausted,
                        response_headers={
                            name.lower(): value
                            for name, value in response.headers.items()
                        },
                    )
                return response.status, response.headers, response_body
            except AnalysisProviderError:
                raise
            except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
                raise AnalysisProviderError(
                    f"Could not reach the Gemini API: {exc}"
                ) from exc
            finally:
                connection.close()

        raise AnalysisProviderError("Gemini request could not be completed")

    @staticmethod
    def _decode_json(body: bytes, source: str) -> dict:
        try:
            result = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AnalysisProviderError(f"{source} returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise AnalysisProviderError(f"{source} returned an invalid response")
        return result

    @staticmethod
    def _extract_output_text(interaction: dict) -> str:
        output_text = interaction.get("output_text")
        if isinstance(output_text, str) and output_text:
            return output_text

        texts: list[str] = []
        steps = interaction.get("steps")
        if not isinstance(steps, list):
            steps = []
        for step in steps:
            if not isinstance(step, dict):
                continue
            content_items = step.get("content")
            if isinstance(content_items, dict):
                content_items = [content_items]
            if not isinstance(content_items, list):
                continue
            for content in content_items:
                if (
                    isinstance(content, dict)
                    and isinstance(content.get("text"), str)
                ):
                    texts.append(content["text"])
        if texts:
            return "\n".join(texts)
        raise AnalysisProviderError("Gemini returned no analysis text")
