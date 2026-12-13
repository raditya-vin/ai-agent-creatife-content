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


if __name__ == "__main__":
    unittest.main()
