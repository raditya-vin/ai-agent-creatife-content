import unittest
from datetime import datetime, timezone

from app.db.models import MediaAsset
from app.services.media_repository import (
    MediaRepositoryError,
    SupabaseMediaRepository,
    UserSupabaseMediaRepository,
)


class FakeSupabaseAPI:
    def __init__(self):
        self.calls = []

    def request(self, path, token, method="GET", body=None, prefer=None):
        self.calls.append((path, token, method, body, prefer))
        if "project_members?" in path:
            return [{
                "project_id": "84d1932f-4c61-4a40-bb7d-3d24a9494976",
                "user_id": "5e7c489c-7876-4bd0-91ea-7fcd7bd51ad3",
            }]
        if "media_files?" in path and method == "POST":
            return [{"id": body["id"]}]
        if "id=in." in path:
            return [
                {
                    "id": "c72fe7b8-06f7-41bc-a24a-d2fe2ec61f1f",
                    "original_filename": "photo.png",
                    "content_type": "image/png",
                    "size_bytes": 12,
                    "object_key": "outputs/photo.png",
                    "created_at": "2026-12-14T09:00:00+00:00",
                }
            ]
        return []


class SupabaseMediaRepositoryTests(unittest.TestCase):
    def test_user_repository_writes_metadata_with_verified_user_jwt(self):
        api = FakeSupabaseAPI()
        repository = UserSupabaseMediaRepository(
            api,
            "verified-user-jwt",
            "5e7c489c-7876-4bd0-91ea-7fcd7bd51ad3",
            "84d1932f-4c61-4a40-bb7d-3d24a9494976",
            "media",
        )
        asset = MediaAsset(
            id="c72fe7b8-06f7-41bc-a24a-d2fe2ec61f1f",
            original_filename="generated.png",
            content_type="image/png",
            size_bytes=12,
            storage_key="generated/user/request",
            created_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
            asset_url="/api/media/asset/preview?project_id=84d1932f-4c61-4a40-bb7d-3d24a9494976",
        )

        repository.insert(asset)

        insert = api.calls[-1]
        self.assertEqual(insert[1], "verified-user-jwt")
        self.assertEqual(insert[2], "POST")
        self.assertEqual(insert[3]["project_id"], repository.project_id)
        self.assertEqual(insert[3]["uploaded_by"], repository.user_id)
        self.assertEqual(insert[3]["object_key"], asset.storage_key)
        self.assertEqual(insert[3]["asset_url"], asset.asset_url)

    def test_user_repository_scopes_idempotency_lookup_to_active_project(self):
        api = FakeSupabaseAPI()
        repository = UserSupabaseMediaRepository(
            api,
            "verified-user-jwt",
            "5e7c489c-7876-4bd0-91ea-7fcd7bd51ad3",
            "84d1932f-4c61-4a40-bb7d-3d24a9494976",
            "media",
        )

        repository.get_by_object_key("generated/user/request")

        lookup = api.calls[-1]
        self.assertEqual(lookup[1], "verified-user-jwt")
        self.assertIn(f"project_id=eq.{repository.project_id}", lookup[0])
        self.assertIn("object_key=eq.generated/user/request", lookup[0])

    def test_insert_maps_asset_to_shared_media_metadata(self):
        api = FakeSupabaseAPI()
        repository = SupabaseMediaRepository(
            api,
            "test-service-role-key",
            "84d1932f-4c61-4a40-bb7d-3d24a9494976",
            "media",
        )
        asset = MediaAsset(
            id="c72fe7b8-06f7-41bc-a24a-d2fe2ec61f1f",
            original_filename="photo.png",
            content_type="image/png",
            size_bytes=12,
            storage_key="outputs/photo.png",
            created_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
        )

        repository.insert(asset)

        insert = api.calls[-1]
        self.assertEqual(insert[2], "POST")
        self.assertEqual(insert[3]["project_id"], repository.project_id)
        self.assertEqual(insert[3]["uploaded_by"], "5e7c489c-7876-4bd0-91ea-7fcd7bd51ad3")
        self.assertEqual(insert[3]["object_key"], "outputs/photo.png")

    def test_list_by_ids_maps_object_key_to_storage_key(self):
        repository = SupabaseMediaRepository(
            FakeSupabaseAPI(),
            "test-service-role-key",
            "84d1932f-4c61-4a40-bb7d-3d24a9494976",
            "media",
        )

        assets = repository.list_by_ids(["c72fe7b8-06f7-41bc-a24a-d2fe2ec61f1f"])

        self.assertEqual(assets[0].storage_key, "outputs/photo.png")
        self.assertEqual(assets[0].created_at.tzinfo, timezone.utc)

    def test_insert_rejects_unknown_configured_project_before_metadata_write(self):
        class MissingProjectAPI(FakeSupabaseAPI):
            def request(self, path, token, method="GET", body=None, prefer=None):
                self.calls.append((path, token, method, body, prefer))
                return []

        repository = SupabaseMediaRepository(
            MissingProjectAPI(),
            "test-service-role-key",
            "84d1932f-4c61-4a40-bb7d-3d24a9494976",
            "media",
        )
        asset = MediaAsset(
            id="c72fe7b8-06f7-41bc-a24a-d2fe2ec61f1f",
            original_filename="photo.png",
            content_type="image/png",
            size_bytes=12,
            storage_key="outputs/photo.png",
            created_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
        )

        with self.assertRaisesRegex(
            MediaRepositoryError,
            "owner membership",
        ):
            repository.insert(asset)

    def test_insert_rejects_project_without_valid_owner_membership(self):
        class InvalidMembershipAPI(FakeSupabaseAPI):
            def request(self, path, token, method="GET", body=None, prefer=None):
                self.calls.append((path, token, method, body, prefer))
                if "project_members?" in path:
                    return [{
                        "project_id": "84d1932f-4c61-4a40-bb7d-3d24a9494976",
                        "user_id": "not-a-uuid",
                    }]
                return []

        repository = SupabaseMediaRepository(
            InvalidMembershipAPI(),
            "test-service-role-key",
            "84d1932f-4c61-4a40-bb7d-3d24a9494976",
            "media",
        )
        asset = MediaAsset(
            id="c72fe7b8-06f7-41bc-a24a-d2fe2ec61f1f",
            original_filename="photo.png",
            content_type="image/png",
            size_bytes=12,
            storage_key="outputs/photo.png",
            created_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
        )

        with self.assertRaisesRegex(
            MediaRepositoryError,
            "invalid owner membership",
        ):
            repository.insert(asset)

    def test_insert_resolves_latest_ai_agent_project_without_configured_uuid(self):
        app_id = "25ee6494-a0a5-4fcb-9490-e34ca75d8d19"
        project_id = "84d1932f-4c61-4a40-bb7d-3d24a9494976"

        class AutoProjectAPI(FakeSupabaseAPI):
            def request(self, path, token, method="GET", body=None, prefer=None):
                self.calls.append((path, token, method, body, prefer))
                if "/applications?" in path:
                    return [{"id": app_id}]
                if "/projects?" in path and "created_by_app" in path:
                    return [{"id": project_id}]
                if "project_members?" in path:
                    return [{
                        "project_id": project_id,
                        "user_id": "5e7c489c-7876-4bd0-91ea-7fcd7bd51ad3",
                    }]
                if "media_files?" in path and method == "POST":
                    return [{"id": body["id"]}]
                return []

        api = AutoProjectAPI()
        repository = SupabaseMediaRepository(
            api,
            "test-service-role-key",
            None,
            "media",
        )
        asset = MediaAsset(
            id="c72fe7b8-06f7-41bc-a24a-d2fe2ec61f1f",
            original_filename="photo.png",
            content_type="image/png",
            size_bytes=12,
            storage_key="outputs/photo.png",
            created_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
        )

        repository.insert(asset)

        self.assertEqual(repository.project_id, project_id)
        self.assertEqual(api.calls[-1][3]["project_id"], project_id)


if __name__ == "__main__":
    unittest.main()
