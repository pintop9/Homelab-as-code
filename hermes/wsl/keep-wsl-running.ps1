<#
.SYNOPSIS
  Keeps WSL running on this PC, so what lives inside it (the CI runners, Hermes) stays up.

.DESCRIPTION
  Run once, from the repo folder, in an Administrator PowerShell:

    powershell -ExecutionPolicy Bypass -File hermes\wsl\keep-wsl-running.ps1

  It registers the Task Scheduler task "Hermes WSL" (the one hermes\wsl\install.ps1 makes and /pc starts):
   - starts the distro hidden at Windows startup (before anyone signs in) and at your logon;
   - holds one "sleep infinity" open in it: WSL stops a distro soon after its last wsl.exe ends,
     even while systemd services (the runners) run inside it;
   - looks again every 5 minutes and starts it again if it ended (a WSL update, wsl --shutdown, a crash).
  Then it checks that the task really keeps a wsl.exe open. If Windows won't run WSL from a task
  before sign-in on this PC, it switches the task to start at your logon only and says so.

  Safe to re-run.  -Status shows the task and WSL's state.  -Remove takes the task away.
  -Distro picks the distro (default: the one the task already uses, else WSL's default distro).
#>
[CmdletBinding()]
param(
  [string]$Distro = "",
  [string]$User = "",        # WSL user the keeper runs as (default: the distro's default user)
  [switch]$LogonOnly,        # start at your logon only, not at Windows startup
  [switch]$Status,
  [switch]$Remove
)
$ErrorActionPreference = "Stop"
$TaskName = "Hermes WSL"
function Say($m)  { Write-Host "> $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "OK $m" -ForegroundColor Green }
function Warn($m) { Write-Host "! $m" -ForegroundColor Yellow }
function Die($m)  { Write-Host "X $m" -ForegroundColor Red; exit 1 }

function Get-Distros([switch]$Running) {
  $a = @('--list', '--quiet'); if ($Running) { $a += '--running' }
  $out = (& wsl.exe @a 2>$null) -replace "`0", ""
  @($out | ForEach-Object { $_.Trim() } | Where-Object { $_ -and $_ -notmatch '\s' })
}
function Show-Status {
  $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
  if (-not $t) { Warn "task '$TaskName' isn't installed" }
  else {
    $i = Get-ScheduledTaskInfo -TaskName $TaskName
    $when = if ($t.Principal.LogonType -eq 'S4U') { 'at Windows startup and your logon' } else { 'at your logon' }
    "task '$TaskName': $($t.State), starts $when, last run $($i.LastRunTime), last result 0x{0:X}" -f $i.LastTaskResult
  }
  if ($Distro) {
    $state = if ((Get-Distros -Running) -contains $Distro) { 'running' } else { 'stopped' }
    "WSL ${Distro}: $state"
  }
}

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
  [Security.Principal.WindowsBuiltInRole]::Administrator)

# Which distro: -Distro, else the one the task already starts, else WSL's default distro
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $Distro -and $existing) {
  $m = [regex]::Match(($existing.Actions | Select-Object -First 1).Arguments, '-d\s+"?([^"\s]+)')
  if ($m.Success) { $Distro = $m.Groups[1].Value }
}
if (-not $Distro) {
  $lxss = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss"
  $id = (Get-ItemProperty $lxss -ErrorAction SilentlyContinue).DefaultDistribution
  if ($id) { $Distro = (Get-ItemProperty (Join-Path $lxss $id) -ErrorAction SilentlyContinue).DistributionName }
}

if ($Status) { Show-Status; exit 0 }

if ($Remove) {
  if (-not $isAdmin) { Die "Run this in an Administrator PowerShell." }
  if ($existing) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Ok "task '$TaskName' removed (WSL keeps running until you close it or Windows restarts)"
  } else { Ok "task '$TaskName' wasn't installed" }
  exit 0
}

if (-not $isAdmin) { Die "Run this in an Administrator PowerShell (a task that runs before sign-in needs it)." }
if (-not $Distro) { Die "No WSL distro found. Install one, or run with -Distro <name> (see: wsl -l -v)." }
if ((Get-Distros) -notcontains $Distro) { Die "WSL has no distro named '$Distro' (see: wsl -l -v)." }

function Register-Keeper([bool]$atStartup) {
  $me = "$env:USERDOMAIN\$env:USERNAME"
  $wslExe = Join-Path $env:SystemRoot "System32\wsl.exe"
  $userArg = if ($User) { "-u $User " } else { "" }
  # conhost --headless: no window. "exec sleep infinity" is the open wsl.exe that keeps the distro up.
  $action = New-ScheduledTaskAction -Execute "conhost.exe" `
    -Argument "--headless `"$wslExe`" -d $Distro $userArg-- sh -c `"exec sleep infinity`""
  # every 5 min: starts it again if it ended; while it runs, the new start is ignored (IgnoreNew)
  $triggers = @(
    (New-ScheduledTaskTrigger -AtLogOn -User $me),
    (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5))
  )
  if ($atStartup) {
    $triggers += New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId $me -LogonType S4U -RunLevel Limited
  } else {
    $principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
  }
  $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
  # stop the old keeper first, so the check below sees the new one run
  Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Settings $settings `
    -Principal $principal -Force | Out-Null
  Start-ScheduledTask -TaskName $TaskName
}
function Test-Keeper {
  # the keeper works when its wsl.exe is still open after a while and the distro runs
  for ($i = 0; $i -lt 6; $i++) {
    Start-Sleep -Seconds 5
    $t = Get-ScheduledTask -TaskName $TaskName
    if ($t.State -ne 'Running') { return $false }
  }
  return (Get-Distros -Running) -contains $Distro
}

$startup = -not $LogonOnly
Say "task '$TaskName': keep WSL $Distro running$(if ($startup) { ' from Windows startup' } else { ' from your logon' })"
Register-Keeper $startup
$works = Test-Keeper
if (-not $works -and $startup) {
  $r = (Get-ScheduledTaskInfo -TaskName $TaskName).LastTaskResult
  Warn ("WSL didn't stay up from a task that runs before sign-in (last result 0x{0:X})." -f $r)
  Say "switching '$TaskName' to start at your logon instead"
  $startup = $false
  Register-Keeper $false
  $works = Test-Keeper
  if ($works) { Warn "After a restart WSL now starts when you sign in. Turn on automatic sign-in if the PC should work unattended." }
}
if (-not $works) {
  $r = (Get-ScheduledTaskInfo -TaskName $TaskName).LastTaskResult
  Die ("The task doesn't keep WSL $Distro running (last result 0x{0:X}). Check: wsl -d $Distro -- true" -f $r)
}
Ok "WSL $Distro stays running: the task holds it open and starts it again within 5 minutes if it stops"
Show-Status
