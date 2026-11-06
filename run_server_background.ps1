# run_server_background.ps1  (F5)
#
# Runs server.py in the background for the signed-in user, so the
# tray icon and the pairing pop-up still work.
#
#  * Keeps the laptop from sleeping on its own while the server runs
#    (screen may still turn off). Lid close / power button still sleep.
#  * Restarts server.py if it crashes (non-zero exit).
#  * Does NOT restart after tray Quit (exit 0) or a forced stop.
#  * Stops trying after 5 crashes in 10 minutes and leaves a note on
#    the Desktop.
#
# Started by the scheduled task "J-Cloud Server" (jcloud_server_task.ps1).
# server.py itself is not changed.

$ErrorActionPreference = 'Stop'

$Root      = Split-Path -Parent $MyInvocation.MyCommand.Path
$Logs      = Join-Path $Root 'logs'
$RunnerLog = Join-Path $Logs 'background_runner.log'
$PidFile   = Join-Path $Logs 'server.pid'
$StopFlag  = Join-Path $Logs 'stop_requested.flag'
$RestartFlag = Join-Path $Logs 'restart_requested.flag'
$Note      = Join-Path ([Environment]::GetFolderPath('Desktop')) 'JCLOUD_SERVER_STOPPED.txt'

if (-not (Test-Path $Logs)) {
    New-Item -ItemType Directory -Path $Logs | Out-Null
}

function Write-RunnerLog([string]$Message) {
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -Path $RunnerLog -Value $line -Encoding UTF8
}

function Stop-OrphanTunnel {
    # Only cloudflared started by server.py (it targets 127.0.0.1:8000).
    $procs = Get-CimInstance Win32_Process -Filter "Name = 'cloudflared.exe'" -ErrorAction SilentlyContinue
    foreach ($p in @($procs)) {
        if ($p -and $p.CommandLine -and $p.CommandLine -like '*http://127.0.0.1:8000*') {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
            Write-RunnerLog ('Stopped leftover cloudflared (pid ' + $p.ProcessId + ').')
        }
    }
}

# ---- Find the venv Python -------------------------------------------
$Python = $null
foreach ($candidate in @('venv\Scripts\python.exe', '.venv\Scripts\python.exe')) {
    $path = Join-Path $Root $candidate
    if (Test-Path $path) { $Python = $path; break }
}

if (-not $Python) {
    Write-RunnerLog 'ERROR: venv Python not found (looked for venv\Scripts\python.exe and .venv\Scripts\python.exe).'
    Set-Content -Path $Note -Encoding UTF8 -Value ('J-Cloud server did not start: venv Python not found in ' + $Root)
    exit 1
}

# ---- Already running? ----------------------------------------------
$listening = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
if ($listening) {
    Write-RunnerLog 'Port 8000 is already in use (server already running?). Not starting a second copy.'
    exit 0
}

# ---- Keep awake ----------------------------------------------------
Add-Type -Namespace JCloud -Name Power -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
public static extern uint SetThreadExecutionState(uint esFlags);
'@

$ES_KEEP  = [uint32]2147483649   # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
$ES_CLEAR = [uint32]2147483648   # ES_CONTINUOUS (back to normal)

$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUNBUFFERED = '1'

Remove-Item $StopFlag -ErrorAction SilentlyContinue
Remove-Item $RestartFlag -ErrorAction SilentlyContinue
Remove-Item $Note -ErrorAction SilentlyContinue

$crashes = New-Object System.Collections.Generic.List[datetime]

try {
    if ([JCloud.Power]::SetThreadExecutionState($ES_KEEP) -eq 0) {
        Write-RunnerLog 'WARNING: Windows refused the stay-awake request.'
    } else {
        Write-RunnerLog 'Keeping the laptop awake while the server runs.'
    }

    while ($true) {
        $out = Join-Path $Logs 'console_out.log'
        $err = Join-Path $Logs 'console_err.log'
        foreach ($f in @($out, $err)) {
            if (Test-Path $f) { Move-Item -Path $f -Destination ($f + '.prev') -Force }
        }

        Write-RunnerLog ('Starting server.py with ' + $Python)

        $proc = Start-Process -FilePath $Python -ArgumentList @('-u', 'server.py') `
            -WorkingDirectory $Root -RedirectStandardOutput $out -RedirectStandardError $err `
            -NoNewWindow -PassThru
        $null = $proc.Handle   # PS 5.1: needed so ExitCode is readable later

        Set-Content -Path $PidFile -Value $proc.Id -Encoding ASCII
        Write-RunnerLog ('Server running (pid ' + $proc.Id + ').')

        $proc.WaitForExit()
        $code = $proc.ExitCode
        Remove-Item $PidFile -ErrorAction SilentlyContinue
        Write-RunnerLog ('Server exited with code ' + $code + '.')

        if (Test-Path $StopFlag) {
            Remove-Item $StopFlag -ErrorAction SilentlyContinue
            Remove-Item $RestartFlag -ErrorAction SilentlyContinue
            Write-RunnerLog 'Stop was requested. Not restarting.'
            break
        }

        # A tray restart rebuilds the server inside its own process, so the
        # flag is normally cleared before the process exits. If the process
        # did stop during that restart, start it again at once and do not
        # count it as a crash: the 5-in-10-minutes limit and the 10 second
        # delay belong to unexpected crashes only.
        if (Test-Path $RestartFlag) {
            Remove-Item $RestartFlag -ErrorAction SilentlyContinue
            Stop-OrphanTunnel
            Write-RunnerLog 'Server stopped during a tray restart. Starting it again now.'
            continue
        }

        if ($code -eq 0) {
            Write-RunnerLog 'Normal exit (tray Quit, or a port could not open - see logs\j_cloud_server.log). Not restarting.'
            break
        }

        Stop-OrphanTunnel

        $now = Get-Date
        $crashes.Add($now)
        $recent = @($crashes | Where-Object { $_ -gt $now.AddMinutes(-10) })
        if ($recent.Count -ge 5) {
            Write-RunnerLog 'Crashed 5 times in 10 minutes. Giving up until next sign-in.'
            Set-Content -Path $Note -Encoding UTF8 -Value @(
                ('J-Cloud server crashed 5 times in 10 minutes and was not restarted (' + (Get-Date) + ').'),
                ('See ' + $Logs + ' : background_runner.log, console_err.log, j_cloud_server.log.'),
                'Start it again with: jcloud_server_task.ps1 start'
            )
            break
        }

        Write-RunnerLog 'Restarting in 10 seconds.'
        Start-Sleep -Seconds 10
    }
}
finally {
    [void][JCloud.Power]::SetThreadExecutionState($ES_CLEAR)
    Remove-Item $PidFile -ErrorAction SilentlyContinue
    Write-RunnerLog 'Runner stopped; normal sleep restored.'
}
