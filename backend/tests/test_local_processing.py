import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import SpooledTemporaryFile
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image, ImageChops, ImageDraw

from app.db.database import (
    connect_database,
    get_db,
    get_media_repository,
    initialize_database,
)
from app.main import app
from app.services.local_processing import (
    LocalProcessingError,
    create_animation_text_overlay,
    process_image,
    render_poster,
)
from app.services.storage import LocalStorage
from app.services.workflow_agents import FFmpegVideoEditorAgent


def sample_image(color=(150, 90, 60), size=(160, 240)) -> bytes:
    image = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, size[0] // 2, size[1] // 2), fill=(40, 170, 210))
    draw.rectangle((size[0] // 2, size[1] // 2, size[0], size[1]), fill=(220, 80, 35))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class LocalProcessingTests(unittest.TestCase):
    def test_image_adjustment_produces_openable_platform_sized_png(self):
        source = sample_image()
        result = process_image(
            source,
            "tiktok",
            brightness=1.35,
            contrast=1.15,
            saturation=1.1,
            sharpness=1.2,
            image_format="png",
        )

        with Image.open(io.BytesIO(result.content)) as output:
            output.verify()
        with Image.open(io.BytesIO(result.content)) as output:
            self.assertEqual(output.size, (1080, 1920))
            self.assertEqual(output.format, "PNG")
        self.assertEqual(result.content_type, "image/png")
        self.assertEqual(result.extension, ".png")
        self.assertEqual(source, sample_image())

    def test_instagram_crop_and_jpeg_export_are_real_outputs(self):
        result = process_image(
            sample_image(size=(240, 160)),
            "instagram",
            brightness=1,
            contrast=1,
            saturation=1,
            sharpness=1,
            image_format="jpg",
        )

        with Image.open(io.BytesIO(result.content)) as output:
            output.verify()
        with Image.open(io.BytesIO(result.content)) as output:
            self.assertEqual(output.size, (1080, 1350))
            self.assertEqual(output.format, "JPEG")

    def test_each_local_image_control_changes_real_pixels(self):
        source = sample_image()
        defaults = {
            "brightness": 1,
            "contrast": 1,
            "saturation": 1,
            "sharpness": 1,
        }
        with Image.open(
            io.BytesIO(
                process_image(source, "instagram", **defaults, image_format="png").content
            )
        ) as baseline:
            baseline_image = baseline.copy()
        for control, value in (
            ("brightness", 1.4),
            ("contrast", 1.4),
            ("saturation", 1.5),
            ("sharpness", 2),
        ):
            settings = {**defaults, control: value}
            with self.subTest(control=control):
                result = process_image(
                    source,
                    "instagram",
                    **settings,
                    image_format="png",
                )
                with Image.open(io.BytesIO(result.content)) as adjusted:
                    self.assertIsNotNone(ImageChops.difference(baseline_image, adjusted).getbbox())

    def test_poster_contains_product_image_and_preserves_transparent_logo(self):
        logo = Image.new("RGBA", (30, 30), (255, 0, 0, 0))
        logo.putpixel((15, 15), (255, 0, 0, 255))
        logo_buffer = io.BytesIO()
        logo.save(logo_buffer, format="PNG")

        result = render_poster(
            sample_image(),
            logo_buffer.getvalue(),
            "instagram",
            "Kopi Susu",
            "Segar setiap hari",
            "#101020",
            "#FFFFFF",
            "#A080FF",
        )

        with Image.open(io.BytesIO(result.content)) as output:
            output.verify()
        with Image.open(io.BytesIO(result.content)) as output:
            self.assertEqual(output.size, (1080, 1350))
            self.assertEqual(output.format, "PNG")
            self.assertNotEqual(len(output.getcolors(maxcolors=100000) or []), 1)

    def test_large_image_is_rejected_before_full_processing(self):
        with patch("app.services.local_processing.MAX_IMAGE_PIXELS", 100):
            with self.assertRaisesRegex(LocalProcessingError, "pixel processing limit"):
                process_image(
                    sample_image(size=(20, 20)),
                    "instagram",
                    1,
                    1,
                    1,
                    1,
                    "png",
                )

    def test_animation_overlay_is_an_openable_transparent_png(self):
        data = create_animation_text_overlay(
            "tiktok",
            "Kopi Susu",
            "Segar setiap hari",
            "#FFFFFF",
            "#A080FF",
            size=(720, 1280),
        )

        with Image.open(io.BytesIO(data)) as output:
            output.verify()
        with Image.open(io.BytesIO(data)) as output:
            self.assertEqual(output.size, (720, 1280))
            self.assertEqual(output.mode, "RGBA")

    def test_ffmpeg_commands_cover_vertical_trim_audio_subtitle_and_motion(self):
        editor = FFmpegVideoEditorAgent(executable="ffmpeg")
        video_command = editor.build_command(
            [
                (Path("first.png"), "image/png", 0, 4),
                (Path("second.mp4"), "video/mp4", 9, 3),
            ],
            Path("output.mp4"),
            audio_path=Path("music.wav"),
            subtitle_path=Path("subtitles.srt"),
            output_size=(720, 1280),
        )
        video_filter = video_command[video_command.index("-filter_complex") + 1]
        self.assertIn("crop=720:1280", video_filter)
        self.assertIn("xfade=transition=fade:duration=0.25:offset=3.750", video_filter)
        self.assertIn("aresample=async=1:first_pts=0,apad", video_filter)
        self.assertEqual(video_command[video_command.index("-t", video_command.index("-map")) + 1], "6.750")
        self.assertIn("mov_text", video_command)

        animation_command = editor.build_command(
            [(Path("poster.png"), "image/png", 0, 5)],
            Path("animation.mp4"),
            output_size=(720, 1280),
            animation=True,
            text_overlay_path=Path("text.png"),
            animation_duration=5,
        )
        animation_filter = animation_command[
            animation_command.index("-filter_complex") + 1
        ]
        self.assertIn("zoompan=", animation_filter)
        self.assertIn("fade=t=in", animation_filter)
        self.assertIn("overlay=", animation_filter)

    def test_local_image_endpoint_saves_previewable_output_without_modifying_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database_url = "sqlite:///" + (root / "media.db").as_posix()
            initialize_database(database_url)
            db = connect_database(database_url)
            storage = LocalStorage(str(root / "media"))
            source = sample_image()
            source_id = str(uuid4())
            source_key = f"{source_id}.png"
            with SpooledTemporaryFile(max_size=1024, mode="w+b") as file:
                file.write(source)
                storage.put(file, source_key, "image/png", len(source))
            db.execute(
                """
                INSERT INTO media_assets (
                    id, original_filename, content_type, size_bytes, storage_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    source_id,
                    "sample.png",
                    "image/png",
                    len(source),
                    source_key,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            db.commit()
            old_storage = getattr(app.state, "storage", None)
            app.state.storage = storage
            app.dependency_overrides[get_db] = lambda: db
            app.dependency_overrides[get_media_repository] = lambda: None
            try:
                client = TestClient(app, client=("127.0.0.1", 12345))
                response = client.post(
                    "/api/local-processing/image",
                    json={
                        "media_id": source_id,
                        "platform": "instagram",
                        "brightness": 1.1,
                        "contrast": 1,
                        "saturation": 1,
                        "sharpness": 1,
                        "output_format": "png",
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)
                generated = response.json()["generated_asset"]
                output_row = db.execute(
                    "SELECT * FROM media_assets WHERE id = ?",
                    (generated["id"],),
                ).fetchone()
                self.assertTrue(output_row["storage_key"].startswith("outputs/"))

                preview = client.get(response.json()["preview_url"])
                self.assertEqual(preview.status_code, 200)
                self.assertTrue(preview.headers["content-disposition"].startswith("inline;"))
                with Image.open(io.BytesIO(preview.content)) as output:
                    self.assertEqual(output.size, (1080, 1350))

                download = client.get(response.json()["download_url"])
                self.assertEqual(download.status_code, 200)
                self.assertTrue(download.headers["content-disposition"].startswith("attachment;"))
                source_stream, source_size = storage.open(source_key)
                self.assertEqual(source_size, len(source))
                self.assertEqual(b"".join(source_stream), source)
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0],
                    2,
                )
            finally:
                app.dependency_overrides.pop(get_db, None)
                app.dependency_overrides.pop(get_media_repository, None)
                if old_storage is None:
                    delattr(app.state, "storage")
                else:
                    app.state.storage = old_storage
                db.close()


if __name__ == "__main__":
    unittest.main()
