-- Shared Supabase schema for AI Content Creator and approved partner apps.
-- Run in Supabase SQL Editor or with Supabase CLI after reviewing access policy.
create extension if not exists pgcrypto;

create table if not exists public.profiles (
  id uuid primary key references auth.users(id) on delete cascade,
  display_name text,
  created_at timestamptz not null default now()
);

create table if not exists public.applications (
  id uuid primary key default gen_random_uuid(),
  slug text not null unique,
  display_name text not null,
  created_at timestamptz not null default now()
);
insert into public.applications(slug, display_name) values
  ('ai-content-creator', 'AI Content Creator'), ('partner-website', 'Partner Website')
on conflict(slug) do nothing;

create or replace function public.handle_new_auth_user()
returns trigger
language plpgsql
security definer
set search_path = public, pg_temp
as $function$
begin
  insert into public.profiles(id, display_name)
  values (new.id, new.raw_user_meta_data->>'name')
  on conflict (id) do nothing;
  return new;
end;
$function$;
drop trigger if exists on_auth_user_created on auth.users;
create trigger on_auth_user_created after insert on auth.users
for each row execute function public.handle_new_auth_user();

create table if not exists public.projects (
  id uuid primary key default gen_random_uuid(),
  name text not null check (length(name) between 1 and 160),
  description text not null default '',
  created_by_app uuid references public.applications(id),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create table if not exists public.project_members (
  project_id uuid not null references public.projects(id) on delete cascade,
  user_id uuid not null references public.profiles(id) on delete cascade,
  role text not null check (role in ('owner','editor','viewer')),
  added_at timestamptz not null default now(),
  primary key(project_id,user_id)
);
create table if not exists public.media_files (
  id uuid primary key default gen_random_uuid(),
  project_id uuid not null references public.projects(id) on delete cascade,
  uploaded_by uuid not null references public.profiles(id),
  original_filename text not null,
  content_type text not null,
  size_bytes bigint not null check(size_bytes > 0),
  bucket_id text not null default 'media',
  object_key text not null unique,
  created_at timestamptz not null default now()
);
create table if not exists public.generated_contents (
  id uuid primary key default gen_random_uuid(),
  project_id uuid not null references public.projects(id) on delete cascade,
  created_by uuid not null references public.profiles(id),
  content_type text not null,
  platform text,
  body jsonb not null,
  created_at timestamptz not null default now()
);
create table if not exists public.content_history (
  id uuid primary key default gen_random_uuid(),
  project_id uuid not null references public.projects(id) on delete cascade,
  generated_content_id uuid references public.generated_contents(id) on delete set null,
  actor_id uuid not null references public.profiles(id),
  action text not null,
  details jsonb not null default '{}',
  created_at timestamptz not null default now()
);
create table if not exists public.ai_jobs (
  id uuid primary key default gen_random_uuid(),
  project_id uuid not null references public.projects(id) on delete cascade,
  requested_by uuid not null references public.profiles(id),
  status text not null default 'queued' check(status in ('queued','running','completed','failed','cancelled')),
  input jsonb not null default '{}',
  result jsonb,
  error_code text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create table if not exists public.integrations (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references public.profiles(id) on delete cascade,
  app_id uuid not null references public.applications(id) on delete cascade,
  provider text not null,
  config jsonb not null default '{}',
  secret_ref text,
  created_at timestamptz not null default now(),
  unique(owner_id,app_id,provider)
);
drop index if exists public.projects_owner_idx;
create index if not exists media_project_idx on public.media_files(project_id,created_at desc);
create index if not exists contents_project_idx on public.generated_contents(project_id,created_at desc);
create index if not exists jobs_project_idx on public.ai_jobs(project_id,created_at desc);

create or replace function public.is_project_member(target uuid)
returns boolean
language sql
stable
security definer
set search_path = public, pg_temp
as $function$
  select exists (
    select 1
    from public.project_members
    where project_id = target and user_id = auth.uid()
  )
$function$;

create or replace function public.is_project_owner(target uuid)
returns boolean
language sql
stable
security definer
set search_path = public, pg_temp
as $function$
  select exists (
    select 1
    from public.project_members
    where project_id = target and user_id = auth.uid() and role = 'owner'
  )
$function$;

create or replace function public.can_edit_project(target uuid)
returns boolean
language sql
stable
security definer
set search_path = public, pg_temp
as $function$
  select exists (
    select 1
    from public.project_members
    where project_id = target
      and user_id = auth.uid()
      and role in ('owner', 'editor')
  )
$function$;

create or replace function public.add_project_creator_membership()
returns trigger
language plpgsql
security definer
set search_path = public, pg_temp
as $function$
begin
  if auth.uid() is null then
    raise exception 'authenticated user is required to create a project';
  end if;
  insert into public.project_members(project_id, user_id, role)
  values (new.id, auth.uid(), 'owner')
  on conflict (project_id, user_id) do nothing;
  return new;
end;
$function$;
drop trigger if exists project_owner_membership on public.projects;
drop trigger if exists project_creator_membership on public.projects;
drop trigger if exists project_owner_is_immutable on public.projects;
create trigger project_creator_membership after insert on public.projects
for each row execute function public.add_project_creator_membership();
drop function if exists public.add_project_owner_membership();
drop function if exists public.prevent_project_owner_change();

create or replace function public.create_ai_content_project(
  project_name text,
  project_description text,
  application_id uuid
)
returns setof public.projects
language plpgsql
security definer
set search_path = public, pg_temp
as $function$
declare
  caller_id uuid := auth.uid();
  expected_application_id uuid;
  created_project public.projects%rowtype;
begin
  if caller_id is null then
    raise exception 'authenticated user is required to create a project'
      using errcode = '42501';
  end if;
  if project_name is null or length(btrim(project_name)) not between 1 and 160 then
    raise exception 'project name must contain 1 to 160 characters'
      using errcode = '22023';
  end if;
  if length(coalesce(project_description, '')) > 4000 then
    raise exception 'project description exceeds 4000 characters'
      using errcode = '22023';
  end if;

  select id into expected_application_id
  from public.applications
  where slug = 'ai-content-creator';
  if expected_application_id is null or application_id is distinct from expected_application_id then
    raise exception 'invalid application identity'
      using errcode = '42501';
  end if;

  insert into public.projects(name, description, created_by_app)
  values (btrim(project_name), btrim(coalesce(project_description, '')), expected_application_id)
  returning * into created_project;

  insert into public.project_members(project_id, user_id, role)
  values (created_project.id, caller_id, 'owner')
  on conflict (project_id, user_id) do nothing;

  return next created_project;
  return;
end;
$function$;

alter table public.profiles enable row level security;
alter table public.applications enable row level security;
alter table public.projects enable row level security;
alter table public.project_members enable row level security;
alter table public.media_files enable row level security;
alter table public.generated_contents enable row level security;
alter table public.content_history enable row level security;
alter table public.ai_jobs enable row level security;
alter table public.integrations enable row level security;

drop policy if exists "profile self read" on public.profiles;
drop policy if exists "profile self insert" on public.profiles;
drop policy if exists "profile self update" on public.profiles;
drop policy if exists "profile self delete" on public.profiles;
create policy "profile self read" on public.profiles for select using(id=auth.uid());
create policy "profile self insert" on public.profiles for insert with check(id=auth.uid());
create policy "profile self update" on public.profiles for update using(id=auth.uid()) with check(id=auth.uid());
create policy "profile self delete" on public.profiles for delete using(id=auth.uid());
drop policy if exists "authenticated app catalog read" on public.applications;
create policy "authenticated app catalog read" on public.applications for select to authenticated using(true);
drop policy if exists "project member read" on public.projects;
drop policy if exists "user creates owned project" on public.projects;
drop policy if exists "authenticated creates project" on public.projects;
drop policy if exists "project editors update" on public.projects;
drop policy if exists "project owner deletes" on public.projects;
create policy "project member read" on public.projects for select using(public.is_project_member(id));
create policy "authenticated creates project" on public.projects for insert to authenticated with check(auth.uid() is not null);
create policy "project editors update" on public.projects for update using(public.can_edit_project(id));
create policy "project owner deletes" on public.projects for delete using(public.is_project_owner(id));
drop policy if exists "member list read" on public.project_members;
drop policy if exists "owner manages membership" on public.project_members;
drop policy if exists "project owner manages non-owner members" on public.project_members;
create policy "member list read" on public.project_members for select using(public.is_project_member(project_id));
create policy "project owner manages non-owner members" on public.project_members
for all
using (
  public.is_project_owner(project_id)
  and user_id <> auth.uid()
  and role <> 'owner'
)
with check (
  public.is_project_owner(project_id)
  and user_id <> auth.uid()
  and role in ('editor', 'viewer')
);
drop policy if exists "members read media" on public.media_files;
drop policy if exists "editors manage media" on public.media_files;
create policy "members read media" on public.media_files for select using(public.is_project_member(project_id));
create policy "editors manage media" on public.media_files for all using(public.can_edit_project(project_id)) with check(public.can_edit_project(project_id) and uploaded_by=auth.uid());
drop policy if exists "members read generated content" on public.generated_contents;
drop policy if exists "editors manage generated content" on public.generated_contents;
create policy "members read generated content" on public.generated_contents for select using(public.is_project_member(project_id));
create policy "editors manage generated content" on public.generated_contents for all using(public.can_edit_project(project_id)) with check(public.can_edit_project(project_id) and created_by=auth.uid());
drop policy if exists "members read history" on public.content_history;
drop policy if exists "editors manage history" on public.content_history;
create policy "members read history" on public.content_history for select using(public.is_project_member(project_id));
create policy "editors manage history" on public.content_history for all using(public.can_edit_project(project_id)) with check(public.can_edit_project(project_id) and actor_id=auth.uid());
drop policy if exists "members read jobs" on public.ai_jobs;
drop policy if exists "editors manage jobs" on public.ai_jobs;
create policy "members read jobs" on public.ai_jobs for select using(public.is_project_member(project_id));
create policy "editors manage jobs" on public.ai_jobs for all using(public.can_edit_project(project_id)) with check(public.can_edit_project(project_id) and requested_by=auth.uid());
drop policy if exists "integration owner access" on public.integrations;
create policy "integration owner access" on public.integrations for all using(owner_id=auth.uid()) with check(owner_id=auth.uid());

insert into storage.buckets(id,name,public,file_size_limit,allowed_mime_types)
values (
  'media',
  'media',
  false,
  104857600,
  array[
    'image/jpeg','image/png','image/webp','image/gif',
    'video/mp4','video/quicktime','video/webm','video/x-msvideo','video/avi',
    'audio/mpeg','audio/mp4','audio/wav','audio/x-wav','audio/ogg',
    'text/plain'
  ]::text[]
)
on conflict(id) do update set
  public=false,
  file_size_limit=excluded.file_size_limit,
  allowed_mime_types=excluded.allowed_mime_types;

drop policy if exists "media members read" on storage.objects;
drop policy if exists "media editors upload" on storage.objects;
drop policy if exists "media editors update" on storage.objects;
drop policy if exists "media editors delete" on storage.objects;
drop policy if exists "media members read guard" on storage.objects;
drop policy if exists "media editors upload guard" on storage.objects;
drop policy if exists "media editors update guard" on storage.objects;
drop policy if exists "media editors delete guard" on storage.objects;
create policy "media members read" on storage.objects for select to authenticated
using (
  bucket_id='media'
  and exists (
    select 1 from public.media_files mf
    join public.project_members pm on pm.project_id=mf.project_id
    where mf.bucket_id='media'
      and mf.object_key=name
      and pm.user_id=auth.uid()
  )
);
create policy "media editors upload" on storage.objects for insert to authenticated
with check (
  bucket_id='media'
  and exists (
    select 1 from public.media_files mf
    join public.project_members pm on pm.project_id=mf.project_id
    where mf.bucket_id='media'
      and mf.object_key=name
      and pm.user_id=auth.uid()
      and pm.role in ('owner','editor')
  )
);
create policy "media editors update" on storage.objects for update to authenticated
using (
  bucket_id='media'
  and exists (
    select 1 from public.media_files mf
    join public.project_members pm on pm.project_id=mf.project_id
    where mf.bucket_id='media'
      and mf.object_key=name
      and pm.user_id=auth.uid()
      and pm.role in ('owner','editor')
  )
) with check (
  bucket_id='media'
  and exists (
    select 1 from public.media_files mf
    join public.project_members pm on pm.project_id=mf.project_id
    where mf.bucket_id='media'
      and mf.object_key=name
      and pm.user_id=auth.uid()
      and pm.role in ('owner','editor')
  )
);
create policy "media editors delete" on storage.objects for delete to authenticated
using (
  bucket_id='media'
  and exists (
    select 1 from public.media_files mf
    join public.project_members pm on pm.project_id=mf.project_id
    where mf.bucket_id='media'
      and mf.object_key=name
      and pm.user_id=auth.uid()
      and pm.role in ('owner','editor')
  )
);

-- Restrictive guards make the media-bucket role rules apply even if an older
-- permissive Storage policy exists under a different name. PostgreSQL combines
-- restrictive policies with AND, while the policies above grant the intended
-- operation. Other buckets retain their own policy behavior.
create policy "media members read guard" on storage.objects
as restrictive for select to authenticated
using (
  bucket_id <> 'media'
  or exists (
    select 1 from public.media_files mf
    join public.project_members pm on pm.project_id=mf.project_id
    where mf.bucket_id='media'
      and mf.object_key=name
      and pm.user_id=auth.uid()
  )
);
create policy "media editors upload guard" on storage.objects
as restrictive for insert to authenticated
with check (
  bucket_id <> 'media'
  or exists (
    select 1 from public.media_files mf
    join public.project_members pm on pm.project_id=mf.project_id
    where mf.bucket_id='media'
      and mf.object_key=name
      and pm.user_id=auth.uid()
      and pm.role in ('owner','editor')
  )
);
create policy "media editors update guard" on storage.objects
as restrictive for update to authenticated
using (
  bucket_id <> 'media'
  or exists (
    select 1 from public.media_files mf
    join public.project_members pm on pm.project_id=mf.project_id
    where mf.bucket_id='media'
      and mf.object_key=name
      and pm.user_id=auth.uid()
      and pm.role in ('owner','editor')
  )
) with check (
  bucket_id <> 'media'
  or exists (
    select 1 from public.media_files mf
    join public.project_members pm on pm.project_id=mf.project_id
    where mf.bucket_id='media'
      and mf.object_key=name
      and pm.user_id=auth.uid()
      and pm.role in ('owner','editor')
  )
);
create policy "media editors delete guard" on storage.objects
as restrictive for delete to authenticated
using (
  bucket_id <> 'media'
  or exists (
    select 1 from public.media_files mf
    join public.project_members pm on pm.project_id=mf.project_id
    where mf.bucket_id='media'
      and mf.object_key=name
      and pm.user_id=auth.uid()
      and pm.role in ('owner','editor')
  )
);

-- API/AI secrets must live in backend secret storage. config is deliberately
-- non-secret metadata; secret_ref points to a vault entry and never contains a key.
revoke all on public.integrations from anon;
grant select,insert,update,delete on public.integrations to authenticated;
grant select,insert,update,delete on public.profiles to authenticated;
grant select on public.applications to authenticated;
grant select,insert,update,delete on public.projects, public.project_members,
  public.media_files, public.generated_contents, public.content_history, public.ai_jobs
  to authenticated;

-- SECURITY DEFINER membership helpers are callable by authenticated policies,
-- not by anon/public RPC callers. Trigger functions are not exposed as RPCs.
revoke all on function public.is_project_member(uuid) from public, anon;
revoke all on function public.is_project_owner(uuid) from public, anon;
revoke all on function public.can_edit_project(uuid) from public, anon;
grant execute on function public.is_project_member(uuid) to authenticated;
grant execute on function public.is_project_owner(uuid) to authenticated;
grant execute on function public.can_edit_project(uuid) to authenticated;
revoke all on function public.handle_new_auth_user() from public, anon, authenticated;
revoke all on function public.add_project_creator_membership() from public, anon, authenticated;
revoke all on function public.create_ai_content_project(text, text, uuid) from public, anon;
grant execute on function public.create_ai_content_project(text, text, uuid) to authenticated;
