$ErrorActionPreference='Stop'
$Bk='C:\Users\FAV-11\Documents\jcloud_backup'
. (Join-Path $Bk 'jcloud_crypto.ps1')
$cfg = Get-Content (Join-Path $Bk 'config.json') -Raw | ConvertFrom-Json
$psql = (Get-Command psql -ErrorAction SilentlyContinue).Source
if (-not $psql) { $psql = 'C:\Program Files\PostgreSQL\17\bin\psql.exe' }
$env:PGPASSWORD = Get-DpapiPlain (Join-Path $Bk 'db.cred')
$sql = @'
begin read only;
select 'version: ' || coalesce((select string_agg(version_num, ',') from public.alembic_version), '(none)');
select 'device_type_col: ' || coalesce((
  select column_name || '  default=' || coalesce(column_default,'(none)') || '  nullable=' || is_nullable
  from information_schema.columns
  where table_schema='public' and table_name='devices' and column_name='device_type'), '(ABSENT)');
select 'devices_checks: ' || coalesce(string_agg(conname || ' => ' || pg_get_constraintdef(oid), ' | '), '(none)')
  from pg_constraint where conrelid='public.devices'::regclass and contype='c';
select 'device_type_values(COUNT): ' || coalesce(string_agg(t.v || '=' || t.n, ' , '), '(table empty)')
  from (select device_type as v, count(*)::text as n from public.devices group by device_type) t;
select 'phone_rows_wrong_type: ' || count(*)
  from public.devices where device_id like 'phone-%' and coalesce(device_type,'?') <> 'phone';
select 'outbox_check(constraint): ' || coalesce((
  select pg_get_constraintdef(oid) from pg_constraint
  where conrelid=to_regclass('jcloud_notify_private.outbox') and contype='c' and conname='outbox_kind_check'), '(none/absent)');
commit;
'@
Write-Host '=== PRODUCTION schema probe (READ ONLY) ==='
$r = Invoke-Native $psql @('-h',$cfg.host,'-p',"$($cfg.port)",'-U',$cfg.user,'-d',$cfg.database,'-At','-c',$sql)
$r | Where-Object { $_ -notmatch '^(BEGIN|COMMIT)$' } | ForEach-Object { Write-Host $_ }
if ($LASTEXITCODE -ne 0) { throw 'probe failed' }