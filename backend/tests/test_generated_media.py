import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

from app.api.providers import _persist_user_generated_image
from app.db.models import MediaAsset
from app.services.media_repository import MediaRepositoryError
from app.services.storage import StorageError


PROJECT_ID = "84d1932f-4c61-4a40-bb7d-3d24a9494976"
USER_ID = "5e7c489c-7876-4bd0-91ea-7fcd7bd51ad3"
REQUEST_ID = UUID("a9bc2e98-90a0-4bdb-a774-338104f7c39b")


class FakeUserRepository:
    def __init__(self):
        self.user_id = USER_ID
        self.project_id = PROJECT_ID
        self.user_token = "verified-user-jwt"
        self.asset = None
        self.events = []

    def get_by_object_key(self, _key):
        return self.asset

    def insert(self, asset):
        self.events.append("metadata")
        self.asset = asset

    def delete(self, _asset_id):
        self.events.append("delete-metadata")
        self.asset = None


class FakeStorage:
    def __init__(self, fail_upload=False, repository=None):
        self.fail_upload = fail_upload
        self.repository = repository
        self.events = []

    def put_as_user(self, source, _key, _content_type, _size, token):
        if self.repository is not None and self.repository.asset is None:
            raise AssertionError("Storage RLS metadata row must exist before upload")
        source.seek(0)
        self.events.append(("upload", token, source.read()))
        if self.fail_upload:
            raise StorageError("upload failed")

    def delete_as_user(self, key, token):
        self.events.append(("delete-object", key, token))

    def open_as_user(self, _key, _token):
        return iter(()), 3


def fake_request(storage):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(storage=storage)))


class GeneratedMediaTests(unittest.TestCase):
    def test_persistence_stages_metadata_before_storage_rls_upload(self):
        repository = FakeUserRepository()
        storage = FakeStorage(repository=repository)

        asset = _persist_user_generated_image(
            fake_request(storage),
            repository,
            REQUEST_ID,
            b"png",
            "image/png",
            ".png",
        )

        self.assertEqual(repository.events, ["metadata"])
        self.assertEqual(storage.events[0], ("upload", "verified-user-jwt", b"png"))
        self.assertEqual(asset.storage_key, f"generated/{PROJECT_ID}/{USER_ID}/{REQUEST_ID}")
        self.assertEqual(asset.asset_url, f"/api/media/{asset.id}/preview?project_id={PROJECT_ID}")

    def test_upload_failure_cleans_up_metadata_and_object(self):
        repository = FakeUserRepository()
        storage = FakeStorage(fail_upload=True, repository=repository)

        with self.assertRaisesRegex(StorageError, "upload failed"):
            _persist_user_generated_image(
                fake_request(storage),
                repository,
                REQUEST_ID,
                b"png",
                "image/png",
                ".png",
            )

        self.assertEqual(repository.events, ["metadata", "delete-metadata"])
        self.assertEqual(storage.events[-1][0], "delete-object")
        self.assertIsNone(repository.asset)

    def test_metadata_failure_prevents_storage_upload_and_reports_error(self):
        repository = FakeUserRepository()

        def fail_insert(_asset):
            raise MediaRepositoryError("RLS rejected insert")

        repository.insert = fail_insert
        storage = FakeStorage()

        with self.assertRaisesRegex(MediaRepositoryError, "RLS rejected insert"):
            _persist_user_generated_image(
                fake_request(storage), repository, REQUEST_ID, b"png", "image/png", ".png"
            )

        self.assertEqual(storage.events, [])

    def test_existing_idempotency_key_returns_saved_asset_without_upload(self):
        repository = FakeUserRepository()
        storage = FakeStorage()
        existing = MediaAsset(
            id="c72fe7b8-06f7-41bc-a24a-d2fe2ec61f1f",
            original_filename="previous.png",
            content_type="image/png",
            size_bytes=3,
            storage_key=f"generated/{PROJECT_ID}/{USER_ID}/{REQUEST_ID}",
            created_at=datetime.now(timezone.utc),
        )
        repository.asset = existing

        result = _persist_user_generated_image(
            fake_request(storage),
            repository,
            REQUEST_ID,
            b"new",
            "image/png",
            ".png",
        )

        self.assertIs(result, existing)
        self.assertEqual(storage.events, [])


if __name__ == "__main__":
    unittest.main()
