import unittest

import asyncio
from datetime import datetime, timezone
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from app.api.media import analyze_media
from app.core.config import Settings
from app.db.database import connect_database, initialize_database
from app.main import app
from app.services.content_analysis import (
    AnalysisNotConfigured,
    ContentAnalysis,
    GeminiContentAnalysisAgent,
)


class ContentAnalysisTests(unittest.TestCase):
    def test_backend_env_example_loads_cors_origins(self):
        settings = Settings(_env_file=Path(__file__).parents[1] / ".env.example")
        self.assertEqual(settings.cors_origins, ["http://localhost:3000", "http://127.0.0.1:3000"])
        self.assertEqual(settings.gemini_model, "gemini-3.5-flash-lite")

    def test_analysis_endpoint_is_in_the_openapi_schema(self):
        self.assertIn("/api/media/{asset_id}/analyze", app.openapi()["paths"])

    def test_agent_requires_a_gemini_api_key(self):
        with self.assertRaisesRegex(AnalysisNotConfigured, "GEMINI_API_KEY"):
            GeminiContentAnalysisAgent(
                api_key=None,
                model="gemini-4-hydrogen",
                request_timeout_seconds=120,
                file_processing_timeout_seconds=300,
            )

    def test_analysis_schema_requires_all_output_fields(self):
        with self.assertRaises(ValueError):
            ContentAnalysis.model_validate_json('{"summary":"A short clip"}')

    def test_model_schema_has_required_output_shape(self):
        schema = ContentAnalysis.model_json_schema()
        self.assertEqual(schema["type"], "object")
        self.assertEqual(
            set(schema["required"]),
            {
                "summary",
                "visible_subjects",
                "setting",
                "visual_style",
                "mood",
                "dominant_colors",
                "composition",
                "content_opportunities",
                "video_key_moments",
                "uncertainties",
            },
        )

    def test_extracts_text_from_interactions_api_steps(self):
        output = GeminiContentAnalysisAgent._extract_output_text(
            {
                "status": "completed",
                "steps": [
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": '{"summary":"A bright studio scene"}',
                            }
                        ]
                    }
                ],
            }
        )
        self.assertEqual(output, '{"summary":"A bright studio scene"}')

    def test_analysis_endpoint_reports_missing_provider_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            database_url = "sqlite:///" + (Path(directory) / "media.db").as_posix()
            initialize_database(database_url)
            connection = connect_database(database_url)
            connection.execute(
                """
                INSERT INTO media_assets (
                    id, original_filename, content_type, size_bytes, storage_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    "asset-id",
                    "photo.png",
                    "image/png",
                    16,
                    "photo.png",
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.commit()
            request = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(storage=None))
            )
            unavailable_settings = SimpleNamespace(
                gemini_api_key=None,
                gemini_model="gemini-4-hydrogen",
                gemini_request_timeout_seconds=120,
                gemini_file_processing_timeout_seconds=300,
            )
            try:
                with patch("app.api.media.settings", unavailable_settings):
                    with self.assertRaises(HTTPException) as caught:
                        asyncio.run(analyze_media("asset-id", request, connection))
                self.assertEqual(caught.exception.status_code, 503)
                self.assertIn("GEMINI_API_KEY", caught.exception.detail)
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
