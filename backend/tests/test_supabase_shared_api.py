import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from fastapi import HTTPException

from app.api import shared_data
from app.services.supabase_api import SupabaseAPIError


class FakeClient:
    def __init__(self, user=None, error=None):
        self.user = user or {"id": "5e7c489c-7876-4bd0-91ea-7fcd7bd51ad3"}
        self.error = error
        self.calls = []

    def verify_user(self, token):
        if self.error:
            raise self.error
        self.verified_token = token
        return self.user

    def request(self, *args):
        self.calls.append(args)
        return [{"id": "new-row"}]


class SharedSupabaseAPITests(unittest.TestCase):
    def settings(self):
        return SimpleNamespace(
            supabase_url="https://sample.supabase.co",
            supabase_anon_key=None,
            supabase_service_role_key=SimpleNamespace(get_secret_value=lambda: "test-api-key"),
        )

    def test_rejects_missing_bearer_token(self):
        with self.assertRaises(HTTPException) as error:
            shared_data.get_client(None)
        self.assertEqual(error.exception.status_code, 401)

    def test_verifies_token_and_returns_authenticated_user_id(self):
        fake = FakeClient()
        with patch.object(shared_data, "get_settings", return_value=self.settings()), patch.object(
            shared_data, "SupabaseAPI", return_value=fake
        ):
            _, token, user_id = shared_data.get_client("Bearer user-jwt")
        self.assertEqual(token, "user-jwt")
        self.assertEqual(fake.verified_token, "user-jwt")
        self.assertEqual(user_id, fake.user["id"])

    def test_rejects_invalid_supabase_token(self):
        fake = FakeClient(error=SupabaseAPIError(401, "invalid"))
        with patch.object(shared_data, "get_settings", return_value=self.settings()), patch.object(
            shared_data, "SupabaseAPI", return_value=fake
        ):
            with self.assertRaises(HTTPException) as error:
                shared_data.get_client("Bearer expired-token")
        self.assertEqual(error.exception.status_code, 401)

    def test_project_insert_uses_membership_trigger_and_verified_jwt(self):
        fake = FakeClient()
        owner = fake.user["id"]
        project_id = "84d1932f-4c61-4a40-bb7d-3d24a9494976"
        with patch.object(
            shared_data,
            "call",
            side_effect=[
                None,
                [{"id": "25ee6494-a0a5-4fcb-9490-e34ca75d8d19"}],
                [{"id": project_id, "name": "Test project"}],
            ],
        ) as api_call:
            result = shared_data.create_project(
                shared_data.ProjectCreate(name="Test project"),
                (fake, "verified-jwt", owner),
            )
        self.assertEqual(result["id"], project_id)
        insert = api_call.call_args_list[2]
        self.assertEqual(insert.args[1], "verified-jwt")
        self.assertEqual(insert.args[3], "/rest/v1/rpc/create_ai_content_project")
        self.assertNotIn("owner_id", insert.args[4])
        self.assertEqual(
            insert.args[4]["application_id"],
            "25ee6494-a0a5-4fcb-9490-e34ca75d8d19",
        )

    def test_project_insert_rejects_missing_database_generated_uuid(self):
        fake = FakeClient()
        owner = fake.user["id"]
        with patch.object(
            shared_data,
            "call",
            side_effect=[
                None,
                [{"id": "25ee6494-a0a5-4fcb-9490-e34ca75d8d19"}],
                [],
            ],
        ):
            with self.assertRaises(HTTPException) as error:
                shared_data.create_project(
                    shared_data.ProjectCreate(name="Test project"),
                    (fake, "verified-jwt", owner),
                )
        self.assertEqual(error.exception.status_code, 502)

    def test_profile_insert_uses_verified_identity(self):
        fake = FakeClient()
        owner = fake.user["id"]
        with patch.object(shared_data, "call", return_value=[{"id": owner}]) as api_call:
            result = shared_data.create_row(
                "profiles",
                shared_data.RowCreate(data={"display_name": "Test User"}),
                (fake, "verified-jwt", owner),
            )
        self.assertEqual(result["id"], owner)
        insert = api_call.call_args
        self.assertEqual(insert.args[1], "verified-jwt")
        self.assertEqual(insert.args[4]["id"], owner)

    def test_project_member_insert_accepts_only_supported_fields(self):
        fake = FakeClient()
        owner = fake.user["id"]
        with patch.object(shared_data, "call", return_value=[{"role": "viewer"}]) as api_call:
            result = shared_data.create_row(
                "project-members",
                shared_data.RowCreate(
                    data={
                        "project_id": "84d1932f-4c61-4a40-bb7d-3d24a9494976",
                        "user_id": "5e7c489c-7876-4bd0-91ea-7fcd7bd51ad3",
                        "role": "viewer",
                    }
                ),
                (fake, "verified-jwt", owner),
            )
        self.assertEqual(result["role"], "viewer")
        self.assertEqual(api_call.call_args.args[1], "verified-jwt")

    def test_project_member_uses_composite_key_path(self):
        fake = FakeClient()
        owner = fake.user["id"]
        project_id = "84d1932f-4c61-4a40-bb7d-3d24a9494976"
        user_id = "5e7c489c-7876-4bd0-91ea-7fcd7bd51ad3"
        with patch.object(shared_data, "call", return_value=[{"role": "viewer"}]) as api_call:
            result = shared_data.get_project_member(
                project_id,
                user_id,
                (fake, "verified-jwt", owner),
            )
        self.assertEqual(result["role"], "viewer")
        path = api_call.call_args.args[3]
        self.assertIn(f"project_id=eq.{project_id}", path)
        self.assertIn(f"user_id=eq.{user_id}", path)

    def test_project_media_repository_checks_membership_and_editor_role(self):
        project_id = "84d1932f-4c61-4a40-bb7d-3d24a9494976"

        class MemberClient(FakeClient):
            def request(self, path, token, method="GET", body=None, prefer=None):
                self.calls.append((path, token, method, body, prefer))
                return [{"role": "editor"}]

        fake = MemberClient()
        settings = self.settings()
        settings.supabase_storage_bucket = "media"
        with patch.object(shared_data, "get_settings", return_value=settings), patch.object(
            shared_data, "SupabaseAPI", return_value=fake
        ):
            repository = shared_data.get_project_media_repository(
                "Bearer verified-jwt",
                UUID(project_id),
                require_editor=True,
            )

        self.assertEqual(repository.user_token, "verified-jwt")
        self.assertEqual(repository.project_id, project_id)
        self.assertIn(f"project_id=eq.{project_id}", fake.calls[0][0])

    def test_project_media_repository_rejects_viewers_for_writes(self):
        class ViewerClient(FakeClient):
            def request(self, path, token, method="GET", body=None, prefer=None):
                return [{"role": "viewer"}]

        fake = ViewerClient()
        settings = self.settings()
        settings.supabase_storage_bucket = "media"
        with patch.object(shared_data, "get_settings", return_value=settings), patch.object(
            shared_data, "SupabaseAPI", return_value=fake
        ):
            with self.assertRaises(HTTPException) as error:
                shared_data.get_project_media_repository(
                    "Bearer verified-jwt",
                    UUID("84d1932f-4c61-4a40-bb7d-3d24a9494976"),
                    require_editor=True,
                )
        self.assertEqual(error.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
