import asyncio
import io
import json
import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from PIL import Image, ImageDraw

from app.api.workflow import run_workflow
from app.core.config import Settings
from app.db.database import connect_database, initialize_database
from app.services.content_workflow import (
    GeneratedArtifact,
    _persist_artifacts,
    workflow_capabilities,
)
from app.services.workflow_agents import (
    AudioSubtitleAgent,
    AnimationGeneratorAgent,
    FFmpegVideoEditorAgent,
    GraphicDesignerAgent,
    format_srt_timestamp,
    render_srt,
)
from app.services.storage import LocalStorage
from app.services.workflow_models import (
    AudioSubtitleResult,
    ContentPlan,
    CopywritingResult,
    QualityReport,
    SubtitleSegment,
    WorkflowRequest,
)
from app.services.content_analysis import (
    AnalysisProviderError,
    GeminiContentAnalysisAgent,
)


def sample_plan() -> ContentPlan:
    return ContentPlan(
        concept="A simple creative story",
        target_audience="People interested in design",
        theme="Make a visual idea clear",
        platform="instagram",
        format="9:16 vertical",
        total_duration_seconds=6,
        scenes=[
            {
                "order": 1,
                "duration_seconds": 3,
                "visual_direction": "Show the source",
                "on_screen_text": "Start",
                "narration": "A first line",
                "transition": "Cut",
            },
            {
                "order": 2,
                "duration_seconds": 3,
                "visual_direction": "Show the detail",
                "on_screen_text": "Finish",
                "narration": "A second line",
                "transition": "Fade",
            },
        ],
        graphic_brief={
            "headline": "Design < ideas & stories",
            "subheadline": "A short, clear subtitle",
            "background_color": "#101020",
            "text_color": "#FFFFFF",
            "accent_color": "#A080FF",
        },
    )


def sample_photo(base_color: str = "#6f3f32") -> bytes:
    image = Image.new("RGB", (480, 640), base_color)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 480, 210), fill="#e5b35e")
    draw.ellipse((118, 185, 368, 435), fill="#f3e7d0")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


class ContentWorkflowTests(unittest.TestCase):
    def test_planner_contract_rejects_non_sequential_storyboards(self):
        data = sample_plan().model_dump()
        data["scenes"][1]["order"] = 4
        with self.assertRaises(ValueError):
            ContentPlan.model_validate(data)

    def test_graphic_designer_uses_source_photo_and_platform_dimensions(self):
        plan = sample_plan()
        poster = GraphicDesignerAgent().render_poster(
            plan.graphic_brief,
            "instagram",
            sample_photo(),
            "image/jpeg",
            "instagram-test",
        )
        with Image.open(io.BytesIO(poster.content)) as output:
            output.verify()
        with Image.open(io.BytesIO(poster.content)) as output:
            self.assertEqual(output.size, (1080, 1350))
            self.assertEqual(output.format, "PNG")
            self.assertGreater(len(output.getcolors(maxcolors=100000) or []), 20)
        alternate_source = GraphicDesignerAgent().render_poster(
            plan.graphic_brief,
            "instagram",
            sample_photo("#274d8f"),
            "image/jpeg",
            "instagram-test",
        )
        self.assertNotEqual(poster.content, alternate_source.content)
        self.assertIn(poster.layout, {
            "full_bleed_editorial",
            "photo_top_editorial",
            "photo_bottom_cover",
        })

    def test_graphic_designer_varies_layout_and_supports_tiktok_dimensions(self):
        plan = sample_plan()
        layouts = set()
        for seed in range(18):
            poster = GraphicDesignerAgent().render_poster(
                plan.graphic_brief,
                "tiktok",
                sample_photo(),
                "image/jpeg",
                str(seed),
            )
            layouts.add(poster.layout)
            self.assertEqual((poster.width, poster.height), (1080, 1920))
        self.assertEqual(
            layouts,
            {
                "full_bleed_editorial",
                "photo_top_editorial",
                "photo_bottom_cover",
            },
        )

    def test_graphic_designer_uses_a_frame_from_uploaded_video(self):
        plan = sample_plan()

        def fake_ffmpeg(command, **kwargs):
            self.assertEqual(kwargs["timeout"], 30)
            Image.open(io.BytesIO(sample_photo())).save(command[-1], format="PNG")
            return SimpleNamespace(returncode=0)

        with (
            patch("app.services.workflow_agents.shutil.which", return_value="ffmpeg"),
            patch(
                "app.services.workflow_agents.subprocess.run",
                side_effect=fake_ffmpeg,
            ) as run,
        ):
            poster = GraphicDesignerAgent().render_poster(
                plan.graphic_brief,
                "instagram",
                b"uploaded-video",
                "video/mp4",
                "video-test",
            )

        self.assertEqual(poster.width, 1080)
        self.assertEqual(poster.height, 1350)
        self.assertEqual(run.call_args.args[0][run.call_args.args[0].index("-i") + 1].split("\\")[-1], "source.mp4")

    def test_video_editor_builds_safe_multi_input_ffmpeg_command(self):
        editor = FFmpegVideoEditorAgent(executable="ffmpeg")
        command = editor.build_command(
            [
                (Path("first image.png"), "image/png", 0, 3),
                (Path("second clip.mp4"), "video/mp4", 0, 3),
            ],
            Path("output.mp4"),
        )
        self.assertIn("xfade=transition=fade", command[command.index("-filter_complex") + 1])
        self.assertEqual(command[-1], "output.mp4")
        self.assertIn("-an", command)

    def test_video_editor_reports_missing_ffmpeg_without_running_a_command(self):
        result = FFmpegVideoEditorAgent(executable="").render(
            [],
            Path("unused-output.mp4"),
        )
        self.assertEqual(result.status, "unavailable")
        self.assertIn("not found", result.summary)

    def test_video_editor_reports_windows_application_control_block(self):
        error = OSError("Application Control policy has blocked this file")
        error.winerror = 4551
        editor = FFmpegVideoEditorAgent(executable="ffmpeg")

        with patch(
            "app.services.workflow_agents.subprocess.run",
            side_effect=error,
        ):
            result = editor.render(
                [(Path("source.png"), "image/png", 0, 3)],
                Path("output.mp4"),
            )

        self.assertEqual(result.status, "unavailable")
        self.assertIn("WinError 4551", result.summary)

    def test_animation_generator_produces_svg_motion(self):
        animation = AnimationGeneratorAgent().render_animated_title(
            sample_plan().graphic_brief
        )
        root = ET.fromstring(animation)
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertIn(b"<animateTransform", animation)

    def test_generated_design_is_saved_to_storage_and_media_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database_url = "sqlite:///" + (root / "media.db").as_posix()
            initialize_database(database_url)
            connection = connect_database(database_url)
            storage = LocalStorage(str(root / "media"))
            poster = GraphicDesignerAgent().render_poster(
                sample_plan().graphic_brief,
                "instagram",
                sample_photo(),
                "image/jpeg",
                "storage-test",
            )
            try:
                saved = _persist_artifacts(
                    connection,
                    storage,
                    [
                        GeneratedArtifact(
                            "poster.png",
                            "image/png",
                            poster.content,
                        )
                    ],
                )
                row = connection.execute(
                    "SELECT * FROM media_assets WHERE id = ?",
                    (saved[0].id,),
                ).fetchone()
                content, size = storage.open(row["storage_key"])
                self.assertEqual(b"".join(content), poster.content)
                self.assertEqual(size, row["size_bytes"])
                self.assertEqual(row["content_type"], "image/png")
            finally:
                connection.close()

    def test_audio_subtitle_output_has_srt_timestamps(self):
        audio = AudioSubtitleResult(
            transcript="",
            transcript_kind="visual_voiceover",
            voiceover_script="A simple opening.",
            subtitle_segments=[
                SubtitleSegment(
                    start_seconds=0,
                    end_seconds=2.25,
                    text="A simple opening.",
                )
            ],
        )
        self.assertEqual(format_srt_timestamp(61.234), "00:01:01,234")
        self.assertIn(
            b"00:00:00,000 --> 00:00:02,250",
            render_srt(audio),
        )
        with self.assertRaisesRegex(ValueError, "content duration"):
            audio.validate_duration(2)

    def test_audio_subtitle_uses_simple_provider_schema_and_validates_result(self):
        copywriting = CopywritingResult(
            title="A thoughtful title",
            caption="A short caption",
            description="A clear description",
            call_to_action="Tell us what you think.",
            hashtags=["#design"],
        )
        response = {
            "status": "completed",
            "steps": [
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "transcript": "",
                                    "transcript_kind": "visual_voiceover",
                                    "voiceover_script": "A simple opening.",
                                    "subtitle_segments": [
                                        {
                                            "start_seconds": 0,
                                            "end_seconds": 2.25,
                                            "text": "A simple opening.",
                                        }
                                    ],
                                }
                            ),
                        }
                    ]
                }
            ],
        }
        gemini = GeminiContentAnalysisAgent(
            api_key="test-key",
            model="gemini-3.5-flash-lite",
            request_timeout_seconds=120,
            file_processing_timeout_seconds=300,
        )
        media_input = {
            "type": "image",
            "data": "AA==",
            "mime_type": "image/png",
        }

        with patch.object(gemini, "_request_json", return_value=response) as request:
            result = AudioSubtitleAgent().run(
                gemini,
                media_input,
                sample_plan(),
                copywriting,
            )

        request_body = json.loads(request.call_args.args[2])
        schema = request_body["response_format"]["schema"]
        segments_schema = schema["properties"]["subtitle_segments"]
        item_properties = segments_schema["items"]["properties"]
        self.assertNotIn("maxItems", segments_schema)
        self.assertEqual(item_properties["start_seconds"], {"type": "number"})
        self.assertEqual(item_properties["end_seconds"], {"type": "number"})
        self.assertEqual(result.subtitle_segments[0].end_seconds, 2.25)

        invalid_response = {
            "status": "completed",
            "steps": [
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "transcript": "",
                                    "transcript_kind": "visual_voiceover",
                                    "voiceover_script": "A simple opening.",
                                    "subtitle_segments": [
                                        {
                                            "start_seconds": 0,
                                            "end_seconds": 0,
                                            "text": "A simple opening.",
                                        }
                                    ],
                                }
                            ),
                        }
                    ]
                }
            ],
        }
        with patch.object(gemini, "_request_json", return_value=invalid_response):
            with self.assertRaises(AnalysisProviderError):
                AudioSubtitleAgent().run(
                    gemini,
                    media_input,
                    sample_plan(),
                    copywriting,
                )

    def test_copywriting_and_quality_control_have_structured_contracts(self):
        copywriting = CopywritingResult(
            title="A thoughtful title",
            caption="A short caption",
            description="A clear description",
            call_to_action="Tell us what you think.",
            hashtags=["#design"],
        )
        report = QualityReport(
            overall_status="ready",
            checks=[
                {
                    "name": "Caption",
                    "status": "passed",
                    "details": "A caption is present.",
                }
            ],
            recommendations=[],
        )
        self.assertEqual(
            set(CopywritingResult.model_json_schema()["required"]),
            {"title", "caption", "description", "call_to_action", "hashtags"},
        )
        self.assertEqual(
            set(QualityReport.model_json_schema()["required"]),
            {"overall_status", "checks", "recommendations"},
        )
        self.assertEqual(copywriting.hashtags, ["#design"])
        self.assertEqual(report.overall_status, "ready")

    def test_workflow_request_and_capabilities_are_explicit(self):
        with self.assertRaises(ValueError):
            WorkflowRequest(
                media_ids=["same", "same"],
                platform="tiktok",
            )

        capabilities = workflow_capabilities(
            Settings(_env_file=None, gemini_api_key=None)
        )
        module_ids = {module["id"] for module in capabilities["modules"]}
        self.assertEqual(
            module_ids,
            {
                "content_planner",
                "graphic_designer",
                "video_editor",
                "animation_generator",
                "audio_subtitle",
                "copywriting",
                "quality_control",
            },
        )
        audio_status = next(
            module for module in capabilities["modules"]
            if module["id"] == "audio_subtitle"
        )
        self.assertIn("TTS", audio_status["message"])

    def test_workflow_endpoint_returns_503_without_gemini_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            database_url = "sqlite:///" + (Path(directory) / "workflow.db").as_posix()
            initialize_database(database_url)
            connection = sqlite3.connect(database_url[len("sqlite:///") :])
            request = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(storage=None))
            )
            payload = WorkflowRequest(media_ids=["source-id"], platform="instagram")
            try:
                with patch(
                    "app.api.workflow.get_settings",
                    return_value=Settings(_env_file=None, gemini_api_key=None),
                ):
                    with self.assertRaises(HTTPException) as caught:
                        asyncio.run(run_workflow(payload, request, connection))
                self.assertEqual(caught.exception.status_code, 503)
                self.assertIn("GEMINI_API_KEY", caught.exception.detail)
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
