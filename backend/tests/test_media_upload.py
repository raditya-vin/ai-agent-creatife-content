import asyncio
import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI

from app.api.media import get_media_content, list_media, router
from app.db.database import connect_database, get_media_repository, initialize_database
from app.services.storage import LocalStorage


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def sample_png() -> bytes:
    header = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    pixels = b"\x00\xff\x20\x10" * 2 + b"\x00\x20\x80\xff" * 2
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(pixels))
        + _png_chunk(b"IEND", b"")
    )


def _riff_chunk(kind: bytes, data: bytes) -> bytes:
    return kind + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) % 2 else b"")


def _riff_list(kind: bytes, data: bytes) -> bytes:
    return _riff_chunk(b"LIST", kind + data)


def sample_avi() -> bytes:
    width, height, frame_rate = 2, 2, 2
    row_size = (width * 3 + 3) & ~3
    frame_size = row_size * height
    frame_a = (b"\x00\x00\xff" * width + b"\x00\x00") * height
    frame_b = (b"\xff\x00\x00" * width + b"\x00\x00") * height
    frames = [_riff_chunk(b"00db", frame) for frame in (frame_a, frame_b)]

    main_header = struct.pack(
        "<14I",
        1_000_000 // frame_rate,
        frame_size * frame_rate,
        0,
        0x10,
        len(frames),
        0,
        1,
        frame_size,
        width,
        height,
        0,
        0,
        0,
        0,
    )
    stream_header = struct.pack(
        "<4s4sIHH8I4h",
        b"vids",
        b"DIB ",
        0,
        0,
        0,
        0,
        1,
        frame_rate,
        0,
        len(frames),
        frame_size,
        0xFFFFFFFF,
        0,
        0,
        0,
        width,
        height,
    )
    bitmap_header = struct.pack(
        "<IiiHHIIiiII",
        40,
        width,
        height,
        1,
        24,
        0,
        frame_size,
        0,
        0,
        0,
        0,
    )
    headers = _riff_list(
        b"hdrl",
        _riff_chunk(b"avih", main_header)
        + _riff_list(
            b"strl",
            _riff_chunk(b"strh", stream_header) + _riff_chunk(b"strf", bitmap_header),
        ),
    )
    movi = _riff_list(b"movi", b"".join(frames))
    offsets = []
    offset = 4
    for frame in frames:
        offsets.append(struct.pack("<4sIII", b"00db", 0x10, offset, frame_size))
        offset += len(frame)
    index = _riff_chunk(b"idx1", b"".join(offsets))
    riff_data = b"AVI " + headers + movi + index
    return b"RIFF" + struct.pack("<I", len(riff_data)) + riff_data


def multipart_body(filename: str, content_type: str, content: bytes) -> tuple[str, bytes]:
    boundary = "content-creator-test-boundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    return f"multipart/form-data; boundary={boundary}", body


async def asgi_request(
    app: FastAPI,
    method: str,
    path: str,
    headers: list[tuple[bytes, bytes]],
    body: bytes = b"",
) -> tuple[int, bytes, dict[bytes, bytes]]:
    messages = []
    request_sent = False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)
    start = next(message for message in messages if message["type"] == "http.response.start")
    response_body = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    return start["status"], response_body, dict(start.get("headers", []))


class MediaUploadTests(unittest.TestCase):
    def test_real_multipart_photo_and_video_upload_and_download(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database_url = "sqlite:///" + (root / "media.db").as_posix()
            initialize_database(database_url)
            app = FastAPI()
            app.state.storage = LocalStorage(str(root / "media"))
            app.include_router(router)
            app.dependency_overrides[get_media_repository] = lambda: None

            async def database_dependency():
                connection = await asyncio.to_thread(connect_database, database_url)
                try:
                    yield connection
                finally:
                    await asyncio.to_thread(connection.close)

            from app.db.database import get_db

            app.dependency_overrides[get_db] = database_dependency

            uploads = [
                ("photo.png", "image/png", sample_png()),
                ("clip.avi", "video/x-msvideo", sample_avi()),
            ]
            async def exercise_uploads():
                for filename, content_type, content in uploads:
                    form_type, body = multipart_body(filename, content_type, content)
                    status, response_body, _ = await asgi_request(
                        app,
                        "POST",
                        "/api/media",
                        [
                            (b"content-type", form_type.encode()),
                            (b"content-length", str(len(body)).encode()),
                        ],
                        body,
                    )
                    self.assertEqual(status, 201, response_body.decode())
                    asset = json.loads(response_body)
                    self.assertEqual(asset["original_filename"], filename)

                    connection = connect_database(database_url)
                    try:
                        response = get_media_content(
                            asset["id"],
                            SimpleNamespace(app=SimpleNamespace(state=app.state)),
                            connection,
                        )
                    finally:
                        connection.close()

                    async def read_stream():
                        return b"".join(
                            [chunk async for chunk in response.body_iterator]
                        )

                    downloaded = await read_stream()
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(downloaded, content)
                    self.assertEqual(
                        int(response.headers["content-length"]), len(content)
                    )

                connection = connect_database(database_url)
                try:
                    self.assertEqual(len(list_media(connection)), 2)
                finally:
                    connection.close()

            asyncio.run(exercise_uploads())

    def test_rejects_mismatched_mime_signature(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database_url = "sqlite:///" + (root / "media.db").as_posix()
            initialize_database(database_url)
            app = FastAPI()
            app.state.storage = LocalStorage(str(root / "media"))
            app.include_router(router)
            app.dependency_overrides[get_media_repository] = lambda: None

            async def database_dependency():
                connection = await asyncio.to_thread(connect_database, database_url)
                try:
                    yield connection
                finally:
                    await asyncio.to_thread(connection.close)

            from app.db.database import get_db

            app.dependency_overrides[get_db] = database_dependency
            form_type, body = multipart_body("not-an-image.png", "image/png", b"not a PNG")
            status, response_body, _ = asyncio.run(
                asgi_request(
                    app,
                    "POST",
                    "/api/media",
                    [
                        (b"content-type", form_type.encode()),
                        (b"content-length", str(len(body)).encode()),
                    ],
                    body,
                )
            )
            self.assertEqual(status, 415, response_body.decode())
            self.assertEqual(list((root / "media").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
