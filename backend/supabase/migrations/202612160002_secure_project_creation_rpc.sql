-- Create projects atomically for the authenticated caller while keeping RLS on.
begin;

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

revoke all on function public.create_ai_content_project(text, text, uuid)
from public, anon;
grant execute on function public.create_ai_content_project(text, text, uuid)
to authenticated;

notify pgrst, 'reload schema';

commit;
