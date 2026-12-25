-- Move project ownership to project_members.role = 'owner'.
-- Safe for databases using project_members as the ownership source.
begin;

drop index if exists public.projects_owner_idx;

drop trigger if exists project_owner_membership on public.projects;
drop trigger if exists project_creator_membership on public.projects;
drop trigger if exists project_owner_is_immutable on public.projects;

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

create trigger project_creator_membership after insert on public.projects
for each row execute function public.add_project_creator_membership();

drop function if exists public.add_project_owner_membership();
drop function if exists public.prevent_project_owner_change();

alter table public.projects enable row level security;
alter table public.project_members enable row level security;

drop policy if exists "project member read" on public.projects;
drop policy if exists "user creates owned project" on public.projects;
drop policy if exists "authenticated creates project" on public.projects;
drop policy if exists "project editors update" on public.projects;
drop policy if exists "project owner deletes" on public.projects;
create policy "project member read" on public.projects
for select using (public.is_project_member(id));
create policy "project editors update" on public.projects
for update using (public.can_edit_project(id));
create policy "project owner deletes" on public.projects
for delete using (public.is_project_owner(id));

drop policy if exists "member list read" on public.project_members;
drop policy if exists "owner manages membership" on public.project_members;
drop policy if exists "project owner manages non-owner members" on public.project_members;
create policy "member list read" on public.project_members
for select using (public.is_project_member(project_id));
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

revoke insert on public.projects from authenticated;
grant select, update, delete on public.projects to authenticated;
grant select, insert, update, delete on public.project_members to authenticated;
revoke all on function public.is_project_member(uuid) from public, anon;
revoke all on function public.is_project_owner(uuid) from public, anon;
revoke all on function public.can_edit_project(uuid) from public, anon;
grant execute on function public.is_project_member(uuid) to authenticated;
grant execute on function public.is_project_owner(uuid) to authenticated;
grant execute on function public.can_edit_project(uuid) to authenticated;
revoke all on function public.add_project_creator_membership()
from public, anon, authenticated;

commit;
