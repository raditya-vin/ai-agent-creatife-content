import json
import tempfile
import unittest
from pathlib import Path
from tempfile import SpooledTemporaryFile

from app.services.storage import LocalStorage, StorageError, SupabaseStorage


class FakeResponse:
    status = 200

    def read(self, _size=-1):
        return b"{}"


class FakeConnection:
    def __init__(self):
        self.request = None
        self.headers = {}
        self.body = bytearray()
        self.closed = False

    def putrequest(self, method, path):
        self.request = (method, path)

    def putheader(self, name, value):
        self.headers[name.lower()] = value

    def endheaders(self):
        pass

    def send(self, body):
        self.body.extend(body)

    def getresponse(self):
        return FakeResponse()

    def close(self):
        self.closed = True


class FakeDownloadResponse:
    status = 200

    def __init__(self, body):
        self.body = body
        self.offset = 0

    def getheader(self, name):
        if name == "Content-Length":
            return str(len(self.body))
        return None

    def read(self, size=-1):
        if size == -1:
            size = len(self.body) - self.offset
        chunk = self.body[self.offset : self.offset + size]
        self.offset += len(chunk)
        return chunk


class StorageTests(unittest.TestCase):
    def test_local_storage_round_trip_and_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalStorage(directory)
            with SpooledTemporaryFile(mode="w+b") as source:
                source.write(b"image bytes")
                storage.put(source, "asset.jpg", "image/jpeg", 11)

            asset_path = Path(directory) / "asset.jpg"
            self.assertEqual(asset_path.read_bytes(), b"image bytes")
            storage.delete("asset.jpg")
            self.assertFalse(asset_path.exists())

            with self.assertRaises(StorageError), SpooledTemporaryFile() as source:
                storage.put(source, "../outside", "text/plain", 0)

    def test_supabase_adapter_streams_upload_and_encodes_delete_payload(self):
        storage = SupabaseStorage("https://project.supabase.co", "secret", "creator-media")
        upload_connection = FakeConnection()
        storage._connection = lambda: upload_connection
        with SpooledTemporaryFile(mode="w+b") as source:
            source.write(b"media payload")
            storage.put(source, "asset.mp4", "video/mp4", 13)

        self.assertEqual(upload_connection.request, ("POST", "/storage/v1/object/creator-media/asset.mp4"))
        self.assertEqual(upload_connection.headers["content-length"], "13")
        self.assertEqual(upload_connection.headers["authorization"], "Bearer secret")
        self.assertEqual(upload_connection.body, b"media payload")
        self.assertTrue(upload_connection.closed)

        delete_connection = FakeConnection()
        storage._connection = lambda: delete_connection
        storage.delete('folder/"asset".mp4')
        self.assertEqual(delete_connection.request, ("DELETE", "/storage/v1/object/creator-media"))
        self.assertEqual(
            bytes(delete_connection.body),
            json.dumps({"prefixes": ['folder/"asset".mp4']}).encode("utf-8"),
        )
        self.assertEqual(delete_connection.headers["content-length"], str(len(delete_connection.body)))
        self.assertTrue(delete_connection.closed)

    def test_supabase_adapter_downloads_stream_and_content_length(self):
        storage = SupabaseStorage("https://project.supabase.co", "secret", "creator-media")
        download_connection = FakeConnection()
        download_connection.getresponse = lambda: FakeDownloadResponse(b"downloaded bytes")
        storage._connection = lambda: download_connection

        chunks, size = storage.open("asset.mp4")

        self.assertEqual(size, len(b"downloaded bytes"))
        self.assertEqual(b"".join(chunks), b"downloaded bytes")
        self.assertEqual(download_connection.request, ("GET", "/storage/v1/object/creator-media/asset.mp4"))
        self.assertTrue(download_connection.closed)

    def test_supabase_user_upload_uses_user_jwt_and_public_api_key(self):
        storage = SupabaseStorage(
            "https://project.supabase.co",
            "server-secret",
            "media",
            "public-anon-key",
        )
        connection = FakeConnection()
        storage._connection = lambda: connection
        with SpooledTemporaryFile(mode="w+b") as source:
            source.write(b"image bytes")
            storage.put_as_user(
                source,
                "generated/user/request",
                "image/png",
                11,
                "verified-user-jwt",
            )

        self.assertEqual(connection.headers["authorization"], "Bearer verified-user-jwt")
        self.assertEqual(connection.headers["apikey"], "public-anon-key")
        self.assertNotIn("server-secret", connection.headers.values())


if __name__ == "__main__":
    unittest.main()
