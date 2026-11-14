# jcloud_server_task.ps1  (F5)
#
# Manages the scheduled task "J-Cloud Server", which starts
# run_server_background.ps1 when you sign in to Windows.
#
#   .\jcloud_server_task.ps1 install     create or update the task
#   .\jcloud_server_task.ps1 start       start it now
#   .\jcloud_server_task.ps1 status      task, server process, ports, log
#   .\jcloud_server_task.ps1 stop        forced stop (prefer tray Quit)
#   .\jcloud_server_task.ps1 uninstall   remove the task

param(
    [ValidateSet('install', 'start', 'status', 'stop', 'uninstall')]
    [string]$Action = 'status'
)

$ErrorActionPreference = 'Stop'

$TaskName  = 'J-Cloud Server'
$Root      = Split-Path -Parent $MyInvocation.MyCommand.Path
$Runner    = Join-Path $Root 'run_server_background.ps1'
$Logs      = Join-Path $Root 'logs'
$PidFile   = Join-Path $Logs 'server.pid'
$StopFlag  = Join-Path $Logs 'stop_requested.flag'
$RunnerLog = Join-Path $Logs 'background_runner.log'
$User      = "$env:USERDOMAIN\$env:USERNAME"

function Get-ServerPid {
    if (-not (Test-Path $PidFile)) { return $null }
    $text = (Get-Content -Path $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    $value = 0
    if ([int]::TryParse([string]$text, [ref]$value)) { return $value }
    return $null
}

switch ($Action) {

    'install' {
        if (-not (Test-Path $Runner)) { throw "Not found: $Runner" }

        $hasPython = (Test-Path (Join-Path $Root 'venv\Scripts\python.exe')) -or
                     (Test-Path (Join-Path $Root '.venv\Scripts\python.exe'))
        if (-not $hasPython) { throw "venv Python not found in $Root (venv or .venv)." }

        # Use -WindowStyle Normal (default) so user can see the window if something goes wrong
        # Do not use -ExecutionPolicy Bypass - let the system's execution policy apply
        $arg = '-NoProfile -File "' + $Runner + '"'
        $taskAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arg -WorkingDirectory $Root

        $taskTrigger = New-ScheduledTaskTrigger -AtLogOn -User $User
        $taskTrigger.Delay = 'PT30S'   # give Wi-Fi a moment after sign-in

        $taskPrincipal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited

        $taskSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable

        Register-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $taskTrigger `
            -Principal $taskPrincipal -Settings $taskSettings -Force | Out-Null

        Write-Host "Installed task '$TaskName' for $User (starts 30 s after sign-in)."
        Write-Host 'Start it now with: .\jcloud_server_task.ps1 start'
    }

    'start' {
        Start-ScheduledTask -TaskName $TaskName
        Write-Host "Started '$TaskName'. Check in ~15 s with: .\jcloud_server_task.ps1 status"
    }

    'status' {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($task) {
            $info = Get-ScheduledTaskInfo -TaskName $TaskName
            Write-Host ('Task: ' + $task.State + '  last run ' + $info.LastRunTime + '  result ' + $info.LastTaskResult)
        } else {
            Write-Host 'Task: not installed'
        }

        $serverPid = Get-ServerPid
        if ($serverPid -and (Get-Process -Id $serverPid -ErrorAction SilentlyContinue)) {
            Write-Host ('Server: running (pid ' + $serverPid + ')')
        } else {
            Write-Host 'Server: not running under the task'
        }

        foreach ($port in @(8000, 8443)) {
            $l = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
                Select-Object -First 1
            if ($l) { Write-Host ('Port ' + $port + ': listening on ' + $l.LocalAddress) }
            else    { Write-Host ('Port ' + $port + ': not listening') }
        }

        if (Test-Path $RunnerLog) {
            Write-Host '--- last runner log lines ---'
            Get-Content -Path $RunnerLog -Tail 8
        }
    }

    'stop' {
        if (-not (Test-Path $Logs)) { New-Item -ItemType Directory -Path $Logs | Out-Null }
        New-Item -ItemType File -Path $StopFlag -Force | Out-Null

        $serverPid = Get-ServerPid
        if ($serverPid) {
            Stop-Process -Id $serverPid -Force -ErrorAction SilentlyContinue
            Write-Host ('Stopped server (pid ' + $serverPid + ').')
        } else {
            Write-Host 'No server pid recorded.'
        }

        $procs = Get-CimInstance Win32_Process -Filter "Name = 'cloudflared.exe'" -ErrorAction SilentlyContinue
        foreach ($p in @($procs)) {
            if ($p -and $p.CommandLine -and $p.CommandLine -like '*http://127.0.0.1:8000*') {
                Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
                Write-Host ('Stopped cloudflared (pid ' + $p.ProcessId + ').')
            }
        }

        Write-Host 'Runner will not restart it. Next sign-in (or "start") runs it again.'
    }

    'uninstall' {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "Removed task '$TaskName' (if it existed). The server itself was not stopped."
    }
}
