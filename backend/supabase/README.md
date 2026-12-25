# Supabase shared database setup

## Current project fit

The existing workflow can run in either SQLite compatibility mode or
`DATABASE_BACKEND=supabase` mode. Supabase mode maps legacy `media_assets`
operations to `public.media_files`, uses the private `media` bucket, and keeps
the existing workflow response shapes. Provider status/preferences remain
local SQLite compatibility data because provider API keys are currently
Windows Credential Manager secrets and are not suitable for hosted multi-user
use.

The authenticated shared-data routes use Supabase Auth and PostgREST under
the user's JWT and RLS. The backend's service-role key is used only by trusted
server-side maintenance/workflow code; it must never be sent to a browser.

## Setup

1. Create one Supabase project for both applications.
2. Review and apply all migrations in timestamp order, including
   `202612170001_media_file_url.sql`. Inspect the policies in the SQL editor
   before exposing the project.
3. Verify that migration created the private `media` bucket and its membership
   policies. Do not make the bucket public or create a duplicate bucket.
4. Configure Supabase Auth providers and redirect URLs for each app. Both apps
   must use Supabase Auth JWTs and pass the user's bearer token to an API that
   verifies it.
5. Store the PostgreSQL URL in a deployment secret manager for migration
   tooling. The application does not need direct PostgreSQL credentials:
   authenticated routes use PostgREST and the user's JWT.

## Tables and access

`profiles` mirrors the Supabase Auth user id. `projects.id` is the project's
UUID identity. `project_members` records the owner and grants `owner`, `editor`,
or `viewer` access; a SECURITY DEFINER trigger registers the authenticated
creator as owner when a project is inserted. Media metadata is
in `media_files`; bytes stay in Storage. AI output and activity are
in `generated_contents` and `content_history`. `ai_jobs` stores job status and
structured inputs/results. `integrations` stores non-secret settings only;
`secret_ref` is a pointer to backend-managed secret storage, never the key.

To share a project across the two apps, add the other authenticated user to
`project_members` with the smallest needed role. The application identity is
recorded in `created_by_app`/`app_id` for provenance; it is not a substitute
for a user's membership. Separate Supabase anon keys can be used by each app,
but they identify the same public project. RLS and the signed-in user's JWT
control rows. Never put a service role key in a browser or `NEXT_PUBLIC_*`.

## Environment variable template

Backend (secret values are supplied by the operator):

```dotenv
SUPABASE_URL=https://<project-ref>.supabase.co
SUPABASE_ANON_KEY=<public-anon-key>
SUPABASE_SERVICE_ROLE_KEY=<backend-only-secret>
# Optional UUID override; leave blank for automatic project selection.
SUPABASE_PROJECT_ID=
SUPABASE_DB_URL=postgresql://<user>:<password>@<host>:5432/postgres
SUPABASE_STORAGE_BUCKET=media
DATABASE_BACKEND=supabase
STORAGE_BACKEND=supabase
```

`SUPABASE_PROJECT_ID` is an optional UUID override. Leave it blank (or leave
the Supabase project reference there) to let the backend select the newest
project tagged as created by AI Content Creator. Projects created through the
authenticated `POST /api/shared/projects` route are tagged automatically.
If there is a single legacy untagged project, the backend can use it; if there
are several, set the UUID explicitly to avoid routing media to the wrong project.

Partner website:

```dotenv
NEXT_PUBLIC_SUPABASE_URL=https://<project-ref>.supabase.co
NEXT_PUBLIC_SUPABASE_ANON_KEY=<public-anon-key>
```

The service role credential is optional for user-scoped requests and must only
be used by trusted backend maintenance code that intentionally bypasses RLS.
Never share it with the partner website. Use distinct app-level credentials
where Supabase offers them, and rely on Auth JWT plus RLS for user-level access.

### Partner app request pattern

Use the public anon key in the partner app and send the current Supabase
access token to the FastAPI shared routes:

```ts
const session = await supabase.auth.getSession();
const token = session.data.session?.access_token;
if (!token) throw new Error("Sign in required");

const response = await fetch(`${BACKEND_URL}/api/shared/projects`, {
  headers: { Authorization: `Bearer ${token}` },
});
if (!response.ok) throw new Error(await response.text());
const projects = await response.json();
```

The partner app can also use the Supabase JS client directly for tables whose
RLS policies allow its authenticated user. Always use the user's session JWT;
never use `SUPABASE_SERVICE_ROLE_KEY` or a database password in browser code.
Add the partner app's user to `project_members` with the smallest needed role
before it reads or edits a shared project.

The AI Content Creator dashboard can create a Supabase anonymous session
automatically; enable **Allow anonymous sign-ins** and the email/password
provider in Supabase Auth settings. Its frontend `.env.local` contains only
`NEXT_PUBLIC_SUPABASE_URL` and the public anon key. The dashboard can link an
anonymous identity to an email/password account; confirm the email before
signing out so that the same user and project membership can be recovered later.
The active project is selected from projects visible to that signed-in user.

Create or select a project in the dashboard's **Project penyimpanan media**
panel before uploading or generating media. Media bytes are stored in the
private `media` Storage bucket and metadata, including a stable backend preview
URL, is written to `public.media_files` for that project. Browser media requests
send the user's Supabase access token; PostgREST and Storage RLS verify project
membership and editor permissions. The backend-only service role key is never
sent to the browser.

Project creation uses the restricted `create_ai_content_project` SECURITY
DEFINER function so the verified JWT identity is atomically registered as the
owner while table RLS remains enabled. Apply migrations in timestamp order:
`202612140001_shared_content.sql`, then
`202612160001_project_membership_ownership.sql`, then
`202612160002_secure_project_creation_rpc.sql`, then
`202612170001_media_file_url.sql` before using the dashboard project form or
storing generated images. The last migration adds `asset_url` to the existing
`media_files` table; it does not create a duplicate media table or expose the
private bucket. The URL is a stable backend preview route, and access still
requires the user's Supabase session and project membership.

## Existing FastAPI API

Existing routes are listed in `/docs` when the backend is running. With
`DATABASE_BACKEND=sqlite` they retain the original local behavior. With
`DATABASE_BACKEND=supabase`, media upload/list/read/analysis and image
generation-test output use `public.media_files` and the private Storage bucket
for the project selected by the authenticated request. Image generation uses
an idempotency key so a retry of the same request reuses the saved asset.
Provider status/preferences still use the local SQLite database. Workflow and
local-processing endpoints retain their existing trusted-backend behavior.

The Supabase workflow mode is trusted backend maintenance mode: it uses the
service-role key and a configured project id. Do not expose this mode to
untrusted browsers. Partner-app requests must use the authenticated
`/api/shared` routes, whose JWT is verified and forwarded to PostgREST under
RLS.

The new authenticated Supabase routes are under `/api/shared` and require
`Authorization: Bearer <Supabase access token>`:

| Resource | Routes |
| --- | --- |
| profiles | `GET/POST /api/shared/profiles`, `GET/PATCH/DELETE /api/shared/profiles/{id}` |
| applications | `GET /api/shared/applications`, `GET /api/shared/applications/{id}` |
| projects | `GET/POST /api/shared/projects`, `GET/PATCH/DELETE /api/shared/projects/{id}` |
| project_members | `GET/POST /api/shared/project-members`, `GET/PATCH/DELETE /api/shared/project-members/{id}` |
| media_files | `GET/POST /api/shared/media-files`, `GET/PATCH/DELETE /api/shared/media-files/{id}` |
| generated_contents | `GET/POST /api/shared/generated-contents`, `GET/PATCH/DELETE /api/shared/generated-contents/{id}` |
| content_history | `GET/POST /api/shared/content-history`, `GET/PATCH/DELETE /api/shared/content-history/{id}` |
| ai_jobs | `GET/POST /api/shared/ai-jobs`, `GET/PATCH/DELETE /api/shared/ai-jobs/{id}` |
| integrations | `GET/POST /api/shared/integrations`, `GET/PATCH/DELETE /api/shared/integrations/{id}` |

These routes validate the JWT with Supabase Auth and forward that user's JWT to
PostgREST; RLS enforces membership and role checks. `created_by`, `uploaded_by`,
`actor_id`, `requested_by`, and project owner come from the verified identity,
not the request body. Include a valid `project_id` when creating a resource.

### Apply the migration manually

No PostgreSQL password/connection URL or Supabase management credential is
configured in this checkout, and no migration is run automatically by the
application. After reviewing the SQL changes, apply all four files in timestamp
order in Supabase Dashboard **SQL Editor → New query**:
`202612140001_shared_content.sql`,
`202612160001_project_membership_ownership.sql`,
`202612160002_secure_project_creation_rpc.sql`, and
`202612170001_media_file_url.sql`. Then verify the nine public tables, RLS
policies, private `media` bucket, Storage policies, and `media_files.asset_url`
column. Keep SQLite in place until migration and data checks pass.

After applying the SQL and creating the private `media` bucket, legacy
`media_assets` rows and their file bytes can be copied using
`scripts/migrate_sqlite_media.py`. First create a project through
`POST /api/shared/projects` while signed in, then pass its UUID to the script.
When run on the trusted local backend, the script uses the backend-only service
key to confirm the project's owner and copy media. A short-lived user token can
also be supplied but is optional. In PowerShell, run it from `backend/`:

```powershell
python scripts/migrate_sqlite_media.py '<project-uuid>'
```

The migration is copy-only: SQLite files and BLOBs remain intact.

The script checks the token and project membership, copies each object to the
private bucket, inserts its metadata under that project, and verifies metadata,
object size, and checksum. It skips rows whose IDs already exist after
verifying their target size. It never removes SQLite rows or files. It requires
the backend service role key only for server-side Storage upload; it does not
print the token or API key. Run it only after applying the migration and
creating the bucket.

## Verification checklist

After deploying the backend adapter and setting real credentials:

- verify Auth login and rejection of missing/invalid/expired bearer tokens;
- convert an anonymous session to an email/password account, sign out, sign in
  again, and verify that the same projects remain visible;
- create a project and verify its owner membership trigger;
- as owner/editor, create and read a media row and content row;
- verify viewer reads but cannot write; verify a non-member cannot read;
- add a second app's user as project member and verify intended shared access;
- test update/delete permissions and private Storage object access;
- verify no service role key is present in frontend bundles or API responses;
- migrate and compare existing SQLite media metadata before switching traffic.

These checks require a real Supabase project and two test users. No credentials
or project URL are included in this repository.
