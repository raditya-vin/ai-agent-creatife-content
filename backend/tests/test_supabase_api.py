import unittest
from io import BytesIO
from urllib.error import HTTPError
from unittest.mock import patch

from app.services.supabase_api import SupabaseAPI, SupabaseAPIError


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class SupabaseAPITests(unittest.TestCase):
    def test_http_error_preserves_supabase_status_and_safe_error_fields(self):
        api = SupabaseAPI("https://project.supabase.co", "test-key")
        error = HTTPError(
            "https://project.supabase.co/rest/v1/media_files",
            403,
            "Forbidden",
            {},
            BytesIO(b'{"code":"42501","message":"row-level security denied"}'),
        )
        with patch("app.services.supabase_api.urlopen", side_effect=error):
            with self.assertRaises(SupabaseAPIError) as caught:
                api.request("/rest/v1/media_files", "test-user-token")
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.message, "42501: row-level security denied")

    def test_invalid_json_is_reported_without_exposing_response(self):
        api = SupabaseAPI("https://project.supabase.co", "test-key")
        with patch(
            "app.services.supabase_api.urlopen",
            return_value=FakeResponse(b"not-json"),
        ):
            with self.assertRaises(SupabaseAPIError) as caught:
                api.request("/rest/v1/projects", "test-user-token")
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.message, "Supabase returned an invalid response")


if __name__ == "__main__":
    unittest.main()
