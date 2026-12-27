<#
.SYNOPSIS
  Runs pc\auto-update.ps1 every 5 minutes and at logon, so this Windows copy of the repo pulls by itself.

.DESCRIPTION
  For a repo that Windows itself uses (on NpuLaptop: the NPU agent's copy). A copy inside WSL or on
  Omarchy uses pc/install-auto-update.sh there instead. Set up one side per copy: a WSL copy that lives
  under /mnt/c is the same folder as the Windows one.

  Once, in a normal PowerShell (no Administrator needed), from the repo folder:
      powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1                  install / re-install (safe to re-run)
      powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1 -Every 10        check every 10 minutes (1-1440)
      powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1 -Add C:\other    update another repo too (its default branch)
      powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1 -Drop C:\other   stop updating it
      powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1 -List            the repos it updates
      powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1 -Remove          undo (the repos stay as they are)
  (-Refresh re-registers the task only; auto-update.ps1 uses it when this file changes.)

  Registers the Task Scheduler task "Repo auto-update". It runs as you, with your git sign-in, without a
  window, while you're signed in, and catches up after the PC was off or asleep. No Administrator rights,
  no new account, no service.
#>
[CmdletBinding()]
param(
  [int]$Every = 0,
  [string]$Add = "",
  [string]$Drop = "",
  [switch]$List,
  [switch]$Remove,
  [switch]$Refresh
)
$ErrorActionPreference = "Stop"
$TaskName = "Repo auto-update"
function Ok($m)   { Write-Host "OK $m" -ForegroundColor Green }
function Warn($m) { Write-Host "! $m" -ForegroundColor Yellow }
function Die($m)  { Write-Host "X $m" -ForegroundColor Red; exit 1 }
# git without Windows PowerShell 5.1 turning its stderr into a stopping error. Sets $script:GitCode.
function Run-Git {
  $ErrorActionPreference = 'Continue'
  $enc = [Console]::OutputEncoding
  try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }   # git prints paths as UTF-8 (e.g. a German user name)
  try { $out = & git @args 2>&1 | ForEach-Object { "$_" } } finally { try { [Console]::OutputEncoding = $enc } catch { } }
  $script:GitCode = $LASTEXITCODE
  $out
}

$Repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$top = Run-Git -C $Repo rev-parse --show-toplevel
if ($script:GitCode -eq 0 -and $top) { $Repo = ($top -replace '/', '\') }
$Conf = if ($env:PC_AUTO_UPDATE_CONF) { $env:PC_AUTO_UPDATE_CONF } else { Join-Path $env:LOCALAPPDATA 'pc-auto-update' }
$ListFile = Join-Path $Conf 'repos'
$EveryFile = Join-Path $Conf 'every-minutes'
New-Item -ItemType Directory -Force -Path $Conf | Out-Null

# the list is UTF-8 (a folder name may not be ASCII); comment lines are kept
function Get-Lines { if (Test-Path $ListFile) { @(Get-Content -Encoding UTF8 $ListFile) } else { @() } }
function Get-Listed { @(Get-Lines | Where-Object { $_ -and $_ -notmatch '^\s*#' }) }

if ($List) {
  "$Repo (this repo, always)"
  Get-Listed
  exit 0
}
if ($Add) {
  if (-not (Test-Path $Add)) { Die "no folder $Add" }
  $t = Run-Git -C (Resolve-Path $Add).Path rev-parse --show-toplevel
  if ($script:GitCode -ne 0 -or -not $t) { Die "$Add isn't a git repo" }
  $t = $t -replace '/', '\'
  Run-Git -C $t rev-parse -q --abbrev-ref '@{u}' | Out-Null
  if ($script:GitCode -ne 0) { Warn "its current branch tracks nothing: it's left alone until you check out the default branch" }
  if ($t -eq $Repo -or (Get-Listed) -contains $t) { Ok "already updated: $t" }
  else { Set-Content -Encoding UTF8 -Path $ListFile -Value (@(Get-Lines) + $t); Ok "added: $t" }
  exit 0
}
if ($Drop) {
  # the same form -Add saved: the repo's top folder, no trailing slash
  $p = $Drop.TrimEnd('\', '/')
  if (Test-Path $Drop) {
    $p = (Resolve-Path $Drop).Path.TrimEnd('\', '/')
    $t = Run-Git -C $p rev-parse --show-toplevel
    if ($script:GitCode -eq 0 -and $t) { $p = $t -replace '/', '\' }
  }
  $lines = @(Get-Lines)
  $keep = @($lines | Where-Object { $_.TrimEnd('\', '/') -ne $p })
  if ($keep.Count -eq $lines.Count) { Die "$p isn't in the list (see: -List)" }
  if ($keep.Count) { Set-Content -Encoding UTF8 -Path $ListFile -Value $keep } else { Clear-Content $ListFile }
  Ok "no longer updated: $p"
  exit 0
}
if ($Remove) {
  if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Ok "task '$TaskName' removed (your list in $Conf is kept; delete it if you like)"
  } else { Ok "task '$TaskName' wasn't installed" }
  exit 0
}

# -Every is saved, so a -Refresh later keeps it
if ($Every) {
  if ($Every -lt 1 -or $Every -gt 1440) { Die "-Every takes minutes, 1-1440" }
  Set-Content -Path $EveryFile -Value $Every
}
$mins = 5
if (Test-Path $EveryFile) { $s = (Get-Content $EveryFile -Raw).Trim(); if ($s -match '^[0-9]+$' -and [int]$s -ge 1) { $mins = [int]$s } }

# -Refresh only rewrites a task that's there: it never turns updates on for a PC that hasn't (or has removed) them
if ($Refresh -and -not (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) { exit 0 }

# ------------------------------------------------------------------ the task
$me = "$env:USERDOMAIN\$env:USERNAME"
$ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$updater = Join-Path $Repo 'pc\auto-update.ps1'
# conhost --headless: no window pops up every few minutes
$action = New-ScheduledTaskAction -Execute 'conhost.exe' -WorkingDirectory $Repo `
  -Argument "--headless `"$ps`" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$updater`""
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $mins)
$logon = New-ScheduledTaskTrigger -AtLogOn -User $me
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew `
  -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 7

$withLogon = $true
try {
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($repeat, $logon) -Settings $settings `
    -Principal $principal -Force | Out-Null
} catch {
  # some PCs only let an Administrator add an at-logon trigger: the 5-minute one is enough (it catches up)
  $withLogon = $false
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $repeat -Settings $settings `
    -Principal $principal -Force | Out-Null
}
if ($Refresh) { exit 0 }

# The updates fetch without a prompt: check that works now, so a missing sign-in shows up here.
$env:GIT_TERMINAL_PROMPT = '0'; $env:GCM_INTERACTIVE = 'never'
$err = Run-Git -C $Repo fetch --quiet --dry-run
if ($script:GitCode -ne 0) {
  Warn "git can't fetch $Repo without a password yet:"
  $err | ForEach-Object { "    $_" }
  "  Fix it once (for example: gh auth login, then gh auth setup-git), and the next check picks it up."
}

Ok "auto-update on: every $mins min$(if ($withLogon) { ' and at logon' }) (task '$TaskName')"
"  Updates: $Repo and the repos in $ListFile (-Add <folder>)"
"  First check now:"
& $ps -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $updater | ForEach-Object { "    $_" }
""
"  What it did: powershell -ExecutionPolicy Bypass -File pc\auto-update.ps1 -Status"
"  Telegram (optional): TELEGRAM_BOT_TOKEN= and TELEGRAM_CHAT_ID= in $Conf\env"
