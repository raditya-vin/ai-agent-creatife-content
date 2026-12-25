-- Store the stable, authenticated backend URL for each media asset.
alter table public.media_files
  add column if not exists asset_url text;

update public.media_files
set asset_url = '/api/media/' || id::text || '/preview?project_id=' || project_id::text
where asset_url is null;

notify pgrst, 'reload schema';
