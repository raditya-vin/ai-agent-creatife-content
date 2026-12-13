import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.requests import Request

from app.api.providers import require_local_provider_access
from app.core.config import Settings
from app.db.database import connect_database, get_db, initialize_database
from app.main import app
from app.services.content_analysis import AnalysisProviderError
from app.services.provider_manager import (
    GenerationTestResult,
    ProviderManager,
    ProviderModelUnavailable,
)


class FakeCredentialStore:
    def __init__(self):
        self.values = {}

    def get(self, provider_id):
        return self.values.get(provider_id)

    def set(self, provider_id, api_key):
        self.values[provider_id] = api_key

    def delete(self, provider_id):
        self.values.pop(provider_id, None)


class SampleText(BaseModel):
    message: str


class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}

    def read(self, limit):
        return self.body[:limit]

    def getheader(self, name):
        return self.headers.get(name)


class FakeConnection:
    def __init__(self, response):
        self.response = response
        self.requests = []
        self.closed = False

    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path, body, headers))

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


class ProviderManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_url = "sqlite:///" + (Path(self.temp_dir.name) / "providers.db").as_posix()
        initialize_database(database_url)
        self.db = connect_database(database_url)
        self.credentials = FakeCredentialStore()
        self.settings = Settings(
            _env_file=None,
            gemini_api_key=None,
            groq_api_key=None,
            gemini_model="gemini-test-text",
            gemini_image_model="gemini-test-image",
            gemini_video_model="gemini-test-video",
            groq_model="groq-test-text",
        )
        self.manager = ProviderManager(self.settings, self.credentials)

    def tearDown(self):
        self.db.close()
        self.temp_dir.cleanup()

    def test_key_is_stored_outside_database_and_never_returned(self):
        secret = "test-provider-key-never-return-this"
        self.manager.store_api_key("gemini", secret)

        status = self.manager.provider_status(self.db)
        serialized = json.dumps(status)
        rows = self.db.execute("SELECT * FROM provider_status").fetchall()
        self.assertIn("Key Configured", serialized)
        self.assertNotIn(secret, serialized)
        self.assertEqual(rows, [])
        self.assertEqual(self.credentials.values["gemini"], secret)

    def test_provider_status_http_route_never_returns_configured_key(self):
        secret = "test-provider-key-never-return-this"
        self.credentials.set("gemini", secret)
        app.dependency_overrides[get_db] = lambda: self.db
        try:
            with patch("app.api.providers._manager", return_value=self.manager):
                response = TestClient(
                    app,
                    client=("127.0.0.1", 12345),
                ).get("/api/providers")
        finally:
            app.dependency_overrides.pop(get_db, None)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Key Configured", response.text)
        self.assertNotIn(secret, response.text)

    def test_connect_does_not_claim_provider_was_tested(self):
        self.manager.store_api_key("groq", "test-groq-secret")

        result = self.manager.connect_status("groq")

        self.assertEqual(result["key_status"], "Key Configured")
        self.assertEqual(result["connection_status"], "Not Tested")
        self.assertEqual(result["model_status"], "Not Tested")
        self.assertEqual(result["generation_status"], "Not Tested")

    def test_provider_settings_reject_remote_clients_and_untrusted_origins(self):
        remote_request = Request(
            {
                "type": "http",
                "method": "GET",
                "headers": [],
                "client": ("192.0.2.10", 1234),
            }
        )
        with self.assertRaises(HTTPException) as remote_error:
            require_local_provider_access(remote_request)
        self.assertEqual(remote_error.exception.status_code, 403)

        untrusted_request = Request(
            {
                "type": "http",
                "method": "GET",
                "headers": [(b"origin", b"https://untrusted.example")],
                "client": ("127.0.0.1", 1234),
            }
        )
        with patch(
            "app.api.providers.get_settings",
            return_value=Settings(
                _env_file=None,
                cors_origins=["http://localhost:3000"],
            ),
        ):
            with self.assertRaises(HTTPException) as origin_error:
                require_local_provider_access(untrusted_request)
        self.assertEqual(origin_error.exception.status_code, 403)

    def test_connection_checks_models_and_records_model_availability(self):
        self.credentials.set("gemini", "test-gemini-secret")
        model_list = {
            "models": [
                {"name": "models/gemini-test-text"},
                {"name": "models/gemini-test-image"},
            ]
        }
        with patch(
            "app.services.provider_manager._request_json",
            return_value=(model_list, {}),
        ) as request:
            result = self.manager.test_connection(self.db, "gemini")

        self.assertEqual(result["connection_status"], "Verified")
        self.assertEqual(
            result["model_status"],
            {
                "text": "Available",
                "image_understanding": "Available",
                "video_understanding": "Available",
                "image_generation": "Available",
                "video_generation": "Unavailable",
            },
        )
        self.assertEqual(request.call_args.args[1], "generativelanguage.googleapis.com")
        self.assertNotIn("test-gemini-secret", json.dumps(result))

    def test_invalid_key_connection_failure_is_recorded_without_echoing_key(self):
        self.credentials.set("groq", "invalid-secret-value")
        failure = AnalysisProviderError(
            "Groq rejected the API key (HTTP 401). Reconnect the provider.",
            status_code=401,
        )
        with patch(
            "app.services.provider_manager._request_json",
            side_effect=failure,
        ):
            with self.assertRaises(AnalysisProviderError):
                self.manager.test_connection(self.db, "groq")

        row = self.db.execute(
            "SELECT connection_status, status_detail FROM provider_status WHERE provider_id='groq'"
        ).fetchone()
        self.assertEqual(row["connection_status"], "Failed")
        self.assertNotIn("invalid-secret-value", row["status_detail"])

    def test_groq_adapter_uses_official_chat_completions_endpoint(self):
        body = {
            "choices": [
                {"message": {"content": json.dumps({"message": "provider works"})}}
            ]
        }
        with patch(
            "app.services.provider_manager._request_json",
            return_value=(body, {"x-ratelimit-remaining-requests": "12"}),
        ) as request:
            result, headers = self.manager._groq_structured(
                "test-groq-secret",
                'Return JSON with a "message" field.',
                GenerationTestResult,
            )

        self.assertEqual(result.message, "provider works")
        self.assertEqual(headers["x-ratelimit-remaining-requests"], "12")
        self.assertEqual(request.call_args.args[1], "api.groq.com")
        self.assertEqual(request.call_args.args[3], "/openai/v1/chat/completions")
        request_body = json.loads(request.call_args.kwargs["body"])
        self.assertEqual(request_body["model"], "groq-test-text")
        self.assertEqual(request_body["response_format"], {"type": "json_object"})

    def test_text_workflow_falls_back_only_after_explicit_opt_in(self):
        self.credentials.set("gemini", "test-gemini-secret")
        self.credentials.set("groq", "test-groq-secret")
        self.db.execute(
            "UPDATE provider_preferences SET allow_fallback=1 WHERE capability='text'"
        )
        self.db.execute(
            """
            INSERT INTO provider_status (
                provider_id, capability, connection_status, model_status
            ) VALUES ('groq', 'text', 'Verified', 'Available')
            """
        )
        self.db.commit()
        expected = SampleText(message="fallback selected")
        with (
            patch.object(
                self.manager,
                "_gemini_structured",
                side_effect=AnalysisProviderError(
                    "Gemini rejected the API key (HTTP 401). Reconnect the provider.",
                    status_code=401,
                ),
            ),
            patch.object(
                self.manager,
                "_groq_structured",
                return_value=(expected, {}),
            ),
        ):
            result = self.manager.generate_structured_text(
                self.db,
                "copywriting",
                "Write a short response.",
                SampleText,
            )

        self.assertEqual(result.message, "fallback selected")
        self.assertEqual(self.manager.last_provider_id, "groq")

    def test_text_workflow_does_not_fallback_without_user_opt_in(self):
        self.credentials.set("gemini", "test-gemini-secret")
        self.credentials.set("groq", "test-groq-secret")
        with (
            patch.object(
                self.manager,
                "_gemini_structured",
                side_effect=AnalysisProviderError(
                    "Gemini rejected the API key (HTTP 401). Reconnect the provider.",
                    status_code=401,
                ),
            ),
            patch.object(self.manager, "_groq_structured") as groq,
        ):
            with self.assertRaises(AnalysisProviderError):
                self.manager.generate_structured_text(
                    self.db,
                    "copywriting",
                    "Write a short response.",
                    SampleText,
                )
        groq.assert_not_called()

    def test_rate_limit_quota_is_not_retried_and_service_error_retries_once(self):
        quota_response = FakeResponse(
            429,
            b'{"error":{"status":"RESOURCE_EXHAUSTED","message":"quota exceeded"}}',
            {"retry-after": "0"},
        )
        quota_connection = FakeConnection(quota_response)
        with patch(
            "app.services.provider_manager.http.client.HTTPSConnection",
            return_value=quota_connection,
        ) as connection_factory:
            with self.assertRaises(AnalysisProviderError) as caught:
                from app.services.provider_manager import _request_json

                _request_json("Groq", "api.groq.com", "POST", "/test", {})
        self.assertTrue(caught.exception.quota_exhausted)
        self.assertEqual(connection_factory.call_count, 1)

        ok_response = FakeResponse(200, b'{"ok":true}')
        connections = [FakeConnection(FakeResponse(503, b"{}")), FakeConnection(ok_response)]
        with (
            patch(
                "app.services.provider_manager.http.client.HTTPSConnection",
                side_effect=connections,
            ) as connection_factory,
            patch("app.services.provider_manager.time.sleep"),
        ):
            from app.services.provider_manager import _request_json

            result, _ = _request_json("Groq", "api.groq.com", "GET", "/test", {})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(connection_factory.call_count, 2)

    def test_authentication_and_permission_errors_are_not_retried(self):
        from app.services.provider_manager import _request_json

        for status in (401, 403):
            with self.subTest(status=status):
                connection = FakeConnection(FakeResponse(status, b"{}"))
                with patch(
                    "app.services.provider_manager.http.client.HTTPSConnection",
                    return_value=connection,
                ) as connection_factory:
                    with self.assertRaises(AnalysisProviderError) as caught:
                        _request_json("Groq", "api.groq.com", "GET", "/test", {})
                self.assertEqual(caught.exception.status_code, status)
                self.assertEqual(connection_factory.call_count, 1)

    def test_known_exhausted_quota_skips_generation_request(self):
        self.credentials.set("gemini", "test-gemini-secret")
        self.db.execute(
            """
            INSERT INTO provider_status (
                provider_id, capability, connection_status, model_status,
                quota_info
            ) VALUES ('gemini', 'text', 'Verified', 'Available', ?)
            """,
            (json.dumps({"quota_exhausted": True}),),
        )
        self.db.commit()
        with patch.object(self.manager, "_gemini_structured") as request:
            with self.assertRaises(AnalysisProviderError) as caught:
                self.manager.generate_structured_text(
                    self.db,
                    "copywriting",
                    "Write a short response.",
                    SampleText,
                )

        self.assertEqual(caught.exception.status_code, 429)
        request.assert_not_called()

    def test_video_generation_uses_gemini_omni_and_decodes_actual_video_output(self):
        video_bytes = b"video-output"
        response = {
            "status": "completed",
            "steps": [
                {
                    "content": [
                        {
                            "type": "video",
                            "mime_type": "video/mp4",
                            "data": base64.b64encode(video_bytes).decode("ascii"),
                        }
                    ]
                }
            ],
        }
        with patch(
            "app.services.provider_manager._request_json",
            return_value=(response, {}),
        ) as request:
            content, content_type, headers = self.manager._video_generation(
                "test-gemini-secret",
                "A short, simple video.",
            )

        self.assertEqual(content, video_bytes)
        self.assertEqual(content_type, "video/mp4")
        self.assertEqual(headers, {})
        request_body = json.loads(request.call_args.kwargs["body"])
        self.assertEqual(request_body["model"], "gemini-test-video")
        self.assertEqual(
            request_body["response_format"],
            {"type": "video", "aspect_ratio": "9:16"},
        )

    def test_media_generation_requires_verified_available_model(self):
        with self.assertRaises(ProviderModelUnavailable):
            self.manager.generate_media(
                self.db,
                "image_generation",
                "A simple test image.",
            )


if __name__ == "__main__":
    unittest.main()
