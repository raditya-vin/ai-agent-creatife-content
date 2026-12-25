import unittest
from pathlib import Path
import re


class SupabaseMigrationTests(unittest.TestCase):
    def setUp(self):
        path = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "202612140001_shared_content.sql"
        )
        self.sql = path.read_text(encoding="utf-8")
        self.forward_sql = (path.parent / "202612160001_project_membership_ownership.sql").read_text(encoding="utf-8")
        self.rpc_sql = (path.parent / "202612160002_secure_project_creation_rpc.sql").read_text(encoding="utf-8")
        self.media_url_sql = (path.parent / "202612170001_media_file_url.sql").read_text(encoding="utf-8")

    def test_migration_defines_all_shared_tables(self):
        for table in (
            "profiles",
            "applications",
            "projects",
            "project_members",
            "media_files",
            "generated_contents",
            "content_history",
            "ai_jobs",
            "integrations",
        ):
            self.assertIn(f"create table if not exists public.{table}", self.sql)

    def test_migration_enables_rls_and_defines_member_policies(self):
        for table in (
            "profiles",
            "applications",
            "projects",
            "project_members",
            "media_files",
            "generated_contents",
            "content_history",
            "ai_jobs",
            "integrations",
        ):
            self.assertIn(
                f"alter table public.{table} enable row level security",
                self.sql,
            )
        self.assertIn('create policy "project member read"', self.sql)
        self.assertIn('create policy "editors manage media"', self.sql)
        self.assertIn('create policy "integration owner access"', self.sql)
        self.assertIn("uploaded_by=auth.uid()", self.sql)
        self.assertIn("created_by=auth.uid()", self.sql)
        self.assertIn("actor_id=auth.uid()", self.sql)
        self.assertIn("requested_by=auth.uid()", self.sql)
        self.assertIn("add_project_creator_membership", self.sql)
        self.assertIn("create_ai_content_project", self.sql)
        self.assertNotRegex(self.sql, r"(?i)projects\s*\([^)]*owner_id")

    def test_migration_creates_private_media_bucket_and_storage_policies(self):
        self.assertIn("insert into storage.buckets", self.sql)
        self.assertIn("false,", self.sql)
        self.assertIn('create policy "media members read"', self.sql)
        self.assertIn('create policy "media editors upload"', self.sql)
        self.assertIn('create policy "media editors delete"', self.sql)

    def test_storage_role_guards_restrict_older_permissive_policies(self):
        for policy in (
            "media members read guard",
            "media editors upload guard",
            "media editors update guard",
            "media editors delete guard",
        ):
            self.assertIn(f'create policy "{policy}"', self.sql)
        self.assertGreaterEqual(self.sql.lower().count("as restrictive for"), 4)

    def test_plpgsql_function_blocks_are_balanced(self):
        bodies = re.findall(
            r"language\s+plpgsql\b.*?as\s+\$function\$(.*?)\$function\$",
            self.sql,
            re.IGNORECASE | re.DOTALL,
        )
        self.assertEqual(len(bodies), 3)
        for body in bodies:
            self.assertRegex(body, r"(?i)\bbegin\b")
            self.assertRegex(body, r"(?i)\bend\s*;\s*$")
            self.assertEqual(
                len(re.findall(r"(?i)\bif\b", body)),
                2 * len(re.findall(r"(?i)\bend\s+if\s*;", body)),
            )
        self.assertIn("end if;", self.sql.lower())

    def test_project_owner_and_security_definer_functions_are_protected(self):
        self.assertIn("drop trigger if exists project_owner_is_immutable", self.sql)
        self.assertIn("drop trigger if exists project_owner_membership", self.sql)
        self.assertIn("drop function if exists public.prevent_project_owner_change()", self.sql)
        self.assertIn("drop index if exists public.projects_owner_idx", self.sql)
        self.assertNotIn("on public.projects(owner_id)", self.sql)
        self.assertNotIn("id = target and owner_id", self.sql)
        self.assertNotIn("new.owner_id", self.sql)
        project_policies = self.sql.split('create policy "integration owner access"')[0]
        self.assertNotIn("owner_id=auth.uid()", project_policies)
        self.assertIn('"project owner manages non-owner members"', self.sql)
        self.assertIn("user_id <> auth.uid()", self.sql)
        for helper in ("is_project_member", "is_project_owner", "can_edit_project"):
            self.assertIn(f"revoke all on function public.{helper}(uuid) from public, anon", self.sql)
            self.assertIn(f"grant execute on function public.{helper}(uuid) to authenticated", self.sql)

    def test_forward_migration_uses_membership_ownership_without_project_owner_column(self):
        self.assertIn("begin;", self.forward_sql.lower())
        self.assertIn("commit;", self.forward_sql.lower())
        self.assertIn("project_members", self.forward_sql)
        self.assertIn("role = 'owner'", self.forward_sql)
        self.assertIn("drop index if exists public.projects_owner_idx", self.forward_sql)
        self.assertIn("drop function if exists public.prevent_project_owner_change()", self.forward_sql)
        self.assertNotRegex(self.forward_sql, r"\bowner_id\b")
        self.assertIn("alter table public.projects enable row level security", self.forward_sql.lower())

    def test_secure_project_rpc_migration_checks_jwt_and_limits_execution(self):
        sql = self.rpc_sql.lower()
        self.assertIn("security definer", sql)
        self.assertIn("auth.uid()", sql)
        self.assertIn("created_by_app", sql)
        self.assertIn("insert into public.project_members", sql)
        self.assertIn("revoke all on function public.create_ai_content_project", sql)
        self.assertIn("grant execute on function public.create_ai_content_project", sql)
        self.assertIn("to authenticated", sql)
        self.assertNotIn("alter table public.projects disable row level security", sql)

    def test_media_url_migration_alters_existing_table_without_duplication(self):
        sql = self.media_url_sql.lower()
        self.assertIn("alter table public.media_files", sql)
        self.assertIn("add column if not exists asset_url text", sql)
        self.assertIn("where asset_url is null", sql)
        self.assertNotIn("create table", sql)

    def test_migration_replaces_policies_and_bucket_configuration_idempotently(self):
        self.assertIn("on conflict(id) do update", self.sql.lower())
        self.assertGreaterEqual(self.sql.lower().count("drop policy if exists"), 20)


if __name__ == "__main__":
    unittest.main()
