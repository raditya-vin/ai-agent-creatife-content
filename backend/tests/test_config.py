import unittest
import warnings
from unittest.mock import patch

from fastapi import HTTPException

from app.core.config import Settings, validate_environment
from app.db.database import get_media_repository


class EnvironmentValidationTests(unittest.TestCase):
    def test_local_defaults_remain_valid(self):
        settings = Settings(_env_file=None)
        validate_environment(settings)

    def test_supabase_database_mode_requires_project_and_storage(self):
        settings = Settings(
            _env_file=None,
            database_backend="supabase",
            supabase_url="https://project.supabase.co",
            supabase_service_role_key="test-key",
            supabase_project_id="84d1932f-4c61-4a40-bb7d-3d24a9494976",
            storage_backend="local",
        )
        with self.assertRaisesRegex(ValueError, "STORAGE_BACKEND=supabase"):
            validate_environment(settings)

    def test_supabase_project_reference_is_not_a_content_project_uuid(self):
        settings = Settings(
            _env_file=None,
            database_backend="supabase",
            storage_backend="supabase",
            supabase_url="https://project.supabase.co",
            supabase_service_role_key="test-key",
            supabase_project_id="sample-project-ref",
        )
        with self.assertRaisesRegex(
            ValueError,
            "public.projects.id.*not the Supabase project reference",
        ):
            validate_environment(settings)

    def test_supabase_project_reference_allows_automatic_media_project_selection(self):
        settings = Settings(
            _env_file=None,
            database_backend="supabase",
            storage_backend="supabase",
            supabase_url="https://sample-ref.supabase.co",
            supabase_service_role_key="test-key",
            supabase_project_id="sample-ref",
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            validate_environment(settings)
        self.assertTrue(
            any(
                "not a public.projects.id UUID" in str(item.message)
                for item in caught
            )
        )

    def test_supabase_without_project_id_allows_authenticated_project_bootstrap(self):
        settings = Settings(
            _env_file=None,
            database_backend="supabase",
            storage_backend="supabase",
            supabase_url="https://sample-ref.supabase.co",
            supabase_service_role_key="test-key",
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            validate_environment(settings)
        self.assertTrue(
            any(
                "SUPABASE_PROJECT_ID is unset" in str(item.message)
                for item in caught
            )
        )

    def test_media_dependency_allows_automatic_project_resolution(self):
        settings = Settings(
            _env_file=None,
            database_backend="supabase",
            storage_backend="supabase",
            supabase_url="https://sample-ref.supabase.co",
            supabase_service_role_key="test-key",
            supabase_project_id="sample-ref",
        )
        with patch("app.db.database.get_settings", return_value=settings), patch(
            "app.services.media_repository.is_service_role_key", return_value=True
        ):
            repository = get_media_repository()
        self.assertIsNotNone(repository)
        self.assertIsNone(repository.project_id)

    def test_invalid_supabase_database_url_is_rejected(self):
        settings = Settings(
            _env_file=None,
            supabase_db_url="https://project.supabase.co",
        )
        with self.assertRaisesRegex(ValueError, "PostgreSQL"):
            validate_environment(settings)


if __name__ == "__main__":
    unittest.main()
