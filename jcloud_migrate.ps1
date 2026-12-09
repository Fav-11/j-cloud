# J-Cloud database migrations. Run from the j-cloud project folder:
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\jcloud_migrate.ps1 <action>
# Actions:
#   current         show which migration the live database is at (read-only)
#   history         list the migrations in this folder (no database)
#   preview         print the SQL that upgrade would run, without connecting (use -Range, default 0001:head)
#   verify          read-only report: version, row level security and Data API privileges
#   stamp-baseline  record that the live database is at 0001 (only allowed when it has no version yet)
#   upgrade         backup first, then apply all new migrations
#   downgrade-one   backup first, then undo the most recent migration
# Signs in with the backup's saved login (config.json + db.cred). No password is stored here.

param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('current', 'history', 'preview', 'verify', 'stamp-baseline', 'upgrade', 'downgrade-one')]
    [string]$Action,
    [string]$Range = '0001:head'
)

$ErrorActionPreference = 'Stop'
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Bk = 'C:\Users\FAV-11\Documents\jcloud_backup'
$Alembic = Join-Path $Here 'venv\Scripts\alembic.exe'

if (-not (Test-Path (Join-Path $Here 'alembic.ini'))) { throw "alembic.ini not found next to this script ($Here)." }
if (-not (Test-Path $Alembic)) { throw 'Alembic is not installed in venv. Run: .\venv\Scripts\python.exe -m pip install "alembic>=1.13,<2"' }
if (-not (Test-Path (Join-Path $Bk 'config.json'))) { throw "Backup folder not found: $Bk" }
. (Join-Path $Bk 'jcloud_crypto.ps1')
$cfg = Get-Content (Join-Path $Bk 'config.json') -Raw | ConvertFrom-Json
if ([int]$cfg.port -eq 6543) { throw 'config.json points at the transaction pooler (6543). Migrations need the session pooler (5432).' }

function Invoke-Alembic([string[]]$AlembicArgs, [switch]$Capture) {
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    Push-Location $Here
    try {
        if ($Capture) { $o = & $Alembic @AlembicArgs 2>$null | ForEach-Object { "$_" } }
        else { & $Alembic @AlembicArgs; $o = $null }
        $code = $LASTEXITCODE
    } finally { Pop-Location; $ErrorActionPreference = $old }
    if ($code -ne 0) { throw ("alembic " + ($AlembicArgs -join ' ') + " failed (exit $code)") }
    return $o
}
function Confirm-Change([string]$What) {
    Write-Host ''
    Write-Host "About to $What" -ForegroundColor Yellow
    Write-Host ("Database: " + $cfg.database + " on " + $cfg.host + ":" + $cfg.port + " as " + $cfg.user)
    $a = Read-Host 'Type YES to continue'
    if ($a -cne 'YES') { Write-Host 'Cancelled. Nothing was changed.'; exit 1 }
}
function Invoke-Backup {
    # Runs the backup as its own process with a 5 minute limit, so a stalled
    # pg_dump can never leave this script waiting forever.
    Write-Host 'Taking a backup first (stops by itself after 5 minutes)...'
    $started = Get-Date
    $script = Join-Path $Bk 'jcloud_backup.ps1'
    $p = Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $script + '"')) -NoNewWindow -PassThru
    $null = $p.Handle   # needed so ExitCode is filled in (PS 5.1)
    if (-not $p.WaitForExit(300000)) {
        try { $p.Kill() } catch { }
        Get-Process pg_dump, psql, pg_restore -ErrorAction SilentlyContinue | Stop-Process -Force
        Start-Sleep -Seconds 2
        Remove-Item (Join-Path $cfg.dumpDir '.running'), (Join-Path $cfg.dumpDir '*.part') -ErrorAction SilentlyContinue
        throw 'The backup took longer than 5 minutes and was stopped. Nothing was changed. Run the upgrade again.'
    }
    $p.WaitForExit()
    if ($p.ExitCode -ne 0) { throw ("Backup failed (exit " + $p.ExitCode + "), so nothing was changed. See the backup log.") }
    # The backup script exits 0 without dumping when it thinks another backup is running,
    # so insist on a fresh, finished dump made by this run.
    $fresh = Get-ChildItem (Join-Path $cfg.dumpDir 'jcloud_*.dump') -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -ge $started.AddSeconds(-5) -and (Test-Path ($_.FullName + '.sha256')) }
    if (-not $fresh) { throw 'No new backup was made (another backup running, or a leftover .running file in the dumps folder). Nothing was changed.' }
    Write-Host ('Backup made: ' + ($fresh | Sort-Object LastWriteTime | Select-Object -Last 1).Name)
}

$needsDb = @('current', 'verify', 'stamp-baseline', 'upgrade', 'downgrade-one') -contains $Action
try {
    if ($needsDb) {
        $env:JCLOUD_DB_HOST = $cfg.host
        $env:JCLOUD_DB_PORT = "$($cfg.port)"
        $env:JCLOUD_DB_USER = $cfg.user
        $env:JCLOUD_DB_NAME = $cfg.database
        $env:PGPASSWORD = Get-DpapiPlain (Join-Path $Bk 'db.cred')
        $env:PGSSLMODE = 'require'
    }
    switch ($Action) {
        'current' { Invoke-Alembic @('current', '--verbose') }
        'history' { Invoke-Alembic @('history', '--verbose') }
        'preview' { Invoke-Alembic @('upgrade', $Range, '--sql') }
        'verify' {
            $psql = (Get-Command psql -ErrorAction SilentlyContinue).Source
            if (-not $psql) { $psql = 'C:\Program Files\PostgreSQL\17\bin\psql.exe' }
            $sql = "begin read only; " +
                "select 'version: ' || coalesce((select string_agg(version_num, ',') from public.alembic_version), '(none)') where to_regclass('public.alembic_version') is not null " +
                "union all select 'version: (no alembic_version table)' where to_regclass('public.alembic_version') is null; " +
                "select c.relname || '  rls=' || c.relrowsecurity || '  anon_select=' || coalesce(has_table_privilege('anon', c.oid, 'SELECT'), false) || '  authenticated_select=' || coalesce(has_table_privilege('authenticated', c.oid, 'SELECT'), false) " +
                "from pg_class c join pg_namespace n on n.oid = c.relnamespace where n.nspname = 'public' and c.relkind = 'r' order by c.relname; " +
                "select n.nspname || '.' || c.relname || '  rls=' || c.relrowsecurity || '  anon_select=' || coalesce(has_table_privilege('anon', c.oid, 'SELECT'), false) || '  authenticated_select=' || coalesce(has_table_privilege('authenticated', c.oid, 'SELECT'), false) " +
                "from pg_class c join pg_namespace n on n.oid = c.relnamespace where n.nspname like 'jcloud%' and c.relkind = 'r' order by n.nspname, c.relname; " +
                "commit;"
            $rows = Invoke-Native $psql @('-h', $cfg.host, '-p', "$($cfg.port)", '-U', $cfg.user, '-d', $cfg.database, '-At', '-c', $sql)
            $rows | Where-Object { $_ -notmatch '^(BEGIN|COMMIT)$' } | ForEach-Object { Write-Host $_ }
            if ($LASTEXITCODE -ne 0) { throw 'verify query failed' }
            # A dedicated schema must stay RLS-locked: row level security on and
            # nothing granted to the Data API roles. `public` is deliberately
            # excluded - its tables are declared outside this script.
            $opened = @($rows) | Where-Object { $_ -match '^[^ ]+\.' -and ($_ -match 'rls=False' -or $_ -match 'anon_select=True' -or $_ -match 'authenticated_select=True') }
            if ($opened.Count -gt 0) {
                Write-Host ''
                Write-Host "RLS/GRANT CHECK FAILED - a non-public schema table is reachable by the Data API roles:" -ForegroundColor Red
                $opened | ForEach-Object { Write-Host ('  ' + $_) }
                throw "Unlocked table(s) outside public: $($opened -join '; ')"
            }
            Write-Host ''
            Write-Host 'RLS/GRANT CHECK PASSED (non-public schemas: RLS on, no anon/authenticated grants)' -ForegroundColor Green
        }
        'stamp-baseline' {
            $cur = Invoke-Alembic @('current') -Capture
            if (($cur | Where-Object { $_ -match '^\s*\w+' }).Count -gt 0) { throw ("The database already has a version: " + ($cur -join ' ') + ". Not stamping.") }
            Confirm-Change 'record the live database as being at migration 0001 (creates the alembic_version table, one row; no other change)'
            Invoke-Backup
            Invoke-Alembic @('stamp', '0001')
            Invoke-Alembic @('current', '--verbose')
        }
        'upgrade' {
            # Listing only (no database connection before the backup).
            Write-Host 'Migrations in this folder (run verify to see which one the database is at):'
            Invoke-Alembic @('history')
            Confirm-Change 'apply all new migrations to the live database'
            Invoke-Backup
            Invoke-Alembic @('upgrade', 'head')
            Invoke-Alembic @('current', '--verbose')
        }
        'downgrade-one' {
            Confirm-Change 'UNDO the most recent migration on the live database'
            Invoke-Backup
            Invoke-Alembic @('downgrade', '-1')
            Invoke-Alembic @('current', '--verbose')
        }
    }
} finally {
    Remove-Item Env:PGPASSWORD, Env:JCLOUD_DB_HOST, Env:JCLOUD_DB_PORT, Env:JCLOUD_DB_USER, Env:JCLOUD_DB_NAME -ErrorAction SilentlyContinue
}
