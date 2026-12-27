<#
.SYNOPSIS
  Keeps this Windows PC's git repos up to date with GitHub, like pc/auto-update.sh does in WSL,
  on Omarchy and (pi-deploy.sh) on the Pi.

.DESCRIPTION
  Run every 5 minutes and at logon by the Task Scheduler task "Repo auto-update"
  (install once, as your normal user: powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1).
  Or by hand:
      powershell -ExecutionPolicy Bypass -File pc\auto-update.ps1           update now
      powershell -ExecutionPolicy Bypass -File pc\auto-update.ps1 -Status   what the last run did, and any step left for you
      powershell -ExecutionPolicy Bypass -File pc\auto-update.ps1 -Done     you've done those steps: clear the list

  Repos: this one, plus one folder per line in %LOCALAPPDATA%\pc-auto-update\repos
  (pc\install-auto-update.ps1 -Add C:\some\repo). For each one it:
   1. leaves it alone if it's on another branch than the remote's default one (main): your work there is yours
   2. refuses if tracked files have local edits (nothing is lost; it retries on the next run)
   3. fetches and fast-forwards (never merges, never resets); a repo with local commits that GitHub
      doesn't have, or that has gone a different way, is left alone and reported
  For this repo, after an update that changed them, it also:
   4. copies a new NPU model server launcher (start-ovms.ps1) where the NPU agent's task runs it from
   5. re-registers its own task if pc\install-auto-update.ps1 changed
   6. lists the steps it doesn't do by itself because they need an Administrator PowerShell
      (keep-wsl-running.ps1, /pc power control) or a restart you choose the time of: -Status shows them,
      and Telegram if set up

  Telegram (optional): TELEGRAM_BOT_TOKEN= and TELEGRAM_CHAT_ID= in %LOCALAPPDATA%\pc-auto-update\env.
  A failure is sent once (again after 6 h), a step for you once per update.

  Env: PC_AUTO_UPDATE_CONF and PC_AUTO_UPDATE_STATE (both %LOCALAPPDATA%\pc-auto-update),
       PC_AUTO_UPDATE_FETCH_TIMEOUT (120 seconds). ASCII only: Windows PowerShell 5.1 reads this file.
#>
[CmdletBinding()]
param(
  [switch]$Status,
  [switch]$Done
)
$ErrorActionPreference = 'Continue'

# ------------------------------------------------------------------ settings
$base = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'pc-auto-update' } else { Join-Path $HOME '.local/state/pc-auto-update' }
$Conf = if ($env:PC_AUTO_UPDATE_CONF) { $env:PC_AUTO_UPDATE_CONF } else { $base }
$State = if ($env:PC_AUTO_UPDATE_STATE) { $env:PC_AUTO_UPDATE_STATE } else { $base }
$FetchTimeout = 120
if ("$env:PC_AUTO_UPDATE_FETCH_TIMEOUT" -match '^[0-9]+$' -and [int]$env:PC_AUTO_UPDATE_FETCH_TIMEOUT -gt 0) {
  $FetchTimeout = [int]$env:PC_AUTO_UPDATE_FETCH_TIMEOUT
}
New-Item -ItemType Directory -Force -Path $State | Out-Null

# ------------------------------------------------------------------ helpers
# git with a time limit, no prompts and no windows. Returns @{ Code; Text } (stdout + stderr, trimmed).
function Invoke-Git([string]$Repo, [string[]]$GitArgs, [int]$Seconds = 600) {
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = 'git'
  # Windows command-line quoting: backslashes before a quote, or at the end, are doubled (C:\other\ stays one argument)
  $quoted = foreach ($a in (@('-C', $Repo) + $GitArgs)) { '"' + (($a -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"' }
  $psi.Arguments = $quoted -join ' '
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.StandardOutputEncoding = [Text.Encoding]::UTF8   # git prints paths as UTF-8 (e.g. a German user name)
  $psi.StandardErrorEncoding = [Text.Encoding]::UTF8
  $psi.EnvironmentVariables['GIT_TERMINAL_PROMPT'] = '0'   # never wait for a password
  $psi.EnvironmentVariables['GCM_INTERACTIVE'] = 'never'   # Git Credential Manager: no sign-in window
  try { $p = [System.Diagnostics.Process]::Start($psi) } catch { return @{ Code = 127; Text = "git not found: $_" } }
  $out = $p.StandardOutput.ReadToEndAsync()
  $err = $p.StandardError.ReadToEndAsync()
  if (-not $p.WaitForExit($Seconds * 1000)) {
    try { $p.Kill() } catch { }
    return @{ Code = 124; Text = "timed out after $Seconds s" }
  }
  $p.WaitForExit()
  @{ Code = $p.ExitCode; Text = ("$($out.Result)`n$($err.Result)").Trim() }
}
function Git-Out([string]$Repo, [string[]]$GitArgs) { (Invoke-Git $Repo $GitArgs).Text }
function Git-Ok([string]$Repo, [string[]]$GitArgs) { (Invoke-Git $Repo $GitArgs).Code -eq 0 }

function Get-SelfRepo {
  $up = Join-Path $PSScriptRoot '..'
  $r = Invoke-Git $up @('rev-parse', '--show-toplevel')
  if ($r.Code -eq 0 -and $r.Text) { return $r.Text } else { return (Resolve-Path $up).Path }
}

function Read-Env {   # Telegram settings only; any other line is ignored
  $script:TgToken = ''; $script:TgChat = ''
  $f = Join-Path $Conf 'env'
  if (-not (Test-Path $f)) { return }
  foreach ($line in Get-Content $f) {
    if ($line -match '^TELEGRAM_BOT_TOKEN=(.*)$') { $script:TgToken = ($Matches[1] -replace '["''\s]', '') }
    if ($line -match '^TELEGRAM_CHAT_ID=(.*)$') { $script:TgChat = ($Matches[1] -replace '["''\s]', '') }
  }
}

function Send-Note([string]$Text) {   # Telegram message, only when set up
  if ($env:PC_AUTO_UPDATE_NOTIFY_FILE) { Add-Content -Path $env:PC_AUTO_UPDATE_NOTIFY_FILE -Value $Text; return }
  if (-not $script:TgToken -or -not $script:TgChat) { return }
  try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    Invoke-RestMethod -Method Post -TimeoutSec 15 -Uri "https://api.telegram.org/bot$($script:TgToken)/sendMessage" `
      -Body @{ chat_id = $script:TgChat; text = $Text } | Out-Null
  } catch { }
}

function Get-Key([string]$s) {
  $md5 = [System.Security.Cryptography.MD5]::Create()
  $bytes = $md5.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($s))
  (($bytes | ForEach-Object { $_.ToString('x2') }) -join '').Substring(0, 16)
}
function Get-Now { [int64](([DateTime]::UtcNow - [DateTime]'1970-01-01').TotalSeconds) }
function Get-Name([string]$Repo) { Split-Path -Leaf ($Repo.TrimEnd('/', '\')) }

# The same failure for a repo is sent once, and again after 6 h; a later good run says it works again.
function Report-Failure([string]$Repo, [string]$Msg) {
  $f = Join-Path $State ("error-" + (Get-Key $Repo))
  $sig = Get-Key $Msg
  $old = if (Test-Path $f) { (Get-Content $f -Raw).Trim() -split ' ' } else { @('', '0') }
  $age = (Get-Now) - [int64]("0" + $old[1])
  if ($old[0] -ne $sig -or $age -gt 21600) {
    Send-Note "PC auto-update (Windows, $env:COMPUTERNAME) failed for $(Get-Name $Repo): $Msg"
    Set-Content -Path $f -Value "$sig $(Get-Now)"
  }
}
function Report-Ok([string]$Repo) {
  $f = Join-Path $State ("error-" + (Get-Key $Repo))
  if (Test-Path $f) {
    Remove-Item -Force $f
    Send-Note "PC auto-update (Windows, $env:COMPUTERNAME) works again for $(Get-Name $Repo)."
  }
}

function Get-RepoList {   # this repo first, then the extra ones, each once
  $all = @($script:SelfRepo)
  $f = Join-Path $Conf 'repos'
  if (Test-Path $f) {
    foreach ($line in Get-Content -Encoding UTF8 $f) {   # UTF-8: a folder name may not be ASCII
      $p = ($line -replace '#.*$', '').Trim()
      if ($p) { $all += [Environment]::ExpandEnvironmentVariables($p) }
    }
  }
  $seen = @{}
  foreach ($p in $all) { if (-not $seen.ContainsKey($p)) { $seen[$p] = 1; $p } }
}

function Get-DefaultBranch([string]$Repo, [string]$Remote) {   # origin/HEAD, else main or master
  $r = Invoke-Git $Repo @('symbolic-ref', '-q', '--short', "refs/remotes/$Remote/HEAD")
  if ($r.Code -eq 0 -and $r.Text) { return $r.Text.Substring($Remote.Length + 1) }
  foreach ($b in 'main', 'master') {
    if (Git-Ok $Repo @('show-ref', '-q', '--verify', "refs/remotes/$Remote/$b")) { return $b }
  }
  'main'
}

# One repo: writes one result line ("OK|SKIP|FAIL <repo>: text"); returns $false only on FAIL.
function Update-Repo([string]$Repo) {
  $name = $Repo
  $top = Invoke-Git $Repo @('rev-parse', '--show-toplevel')
  if (-not (Test-Path $Repo) -or $top.Code -ne 0) {
    Write-Output "FAIL ${name}: not a git repo"
    Report-Failure $Repo "not a git repo (fix $(Join-Path $Conf 'repos'))"
    return $false
  }
  $Repo = $top.Text
  $b = Invoke-Git $Repo @('symbolic-ref', '-q', '--short', 'HEAD')
  if ($b.Code -ne 0) { Write-Output "SKIP ${name}: detached HEAD, left alone"; return $true }
  $branch = $b.Text
  $u = Invoke-Git $Repo @('rev-parse', '-q', '--abbrev-ref', '--symbolic-full-name', '@{u}')
  if ($u.Code -ne 0 -or -not $u.Text) { Write-Output "SKIP ${name}: branch $branch tracks nothing, left alone"; return $true }
  $upstream = $u.Text
  $remote = $upstream.Split('/')[0]
  $rbranch = $upstream.Substring($remote.Length + 1)
  $want = Get-DefaultBranch $Repo $remote
  if ($rbranch -ne $want) { Write-Output "SKIP ${name}: on $branch, not ${want}: left alone"; return $true }

  $dirty = Git-Out $Repo @('status', '--porcelain', '--untracked-files=no')
  if ($dirty) {
    $files = ((Git-Out $Repo @('status', '--short', '--untracked-files=no')) -split "`n" | Select-Object -First 5) -join ' '
    Write-Output "FAIL ${name}: local edits block the update: $files (commit or git stash them)"
    Report-Failure $Repo "local edits block the update: $files`nCommit or stash them (git stash); it tries again by itself."
    return $false
  }

  $f = Invoke-Git $Repo @('fetch', '--quiet', $remote, $rbranch) $FetchTimeout
  if ($f.Code -ne 0) {
    $why = (($f.Text -split "`n" | Select-Object -Last 2) -join ' ').Trim()
    Write-Output "FAIL ${name}: can't fetch ${remote}/${rbranch}: $why"
    Report-Failure $Repo "can't fetch ${remote}/${rbranch}: $why"
    return $false
  }

  $old = Git-Out $Repo @('rev-parse', 'HEAD')
  $new = Git-Out $Repo @('rev-parse', '@{u}')
  if ($old -eq $new) {
    Report-Ok $Repo
    Write-Output "OK ${name}: up to date ($($old.Substring(0, 7)))"
    return $true
  }
  if (Git-Ok $Repo @('merge-base', '--is-ancestor', $new, $old)) {
    Report-Ok $Repo
    Write-Output "SKIP ${name}: has local commits that $upstream doesn't, left alone"
    return $true
  }
  if (-not (Git-Ok $Repo @('merge-base', '--is-ancestor', $old, $new))) {
    Write-Output "FAIL ${name}: $branch and $upstream have gone different ways: sort it out by hand (git status)"
    Report-Failure $Repo "$branch and $upstream have gone different ways, so it isn't updated. Sort it out by hand."
    return $false
  }
  $m = Invoke-Git $Repo @('merge', '--ff-only', '--quiet', '@{u}')
  if ($m.Code -ne 0) {
    $why = (($m.Text -split "`n" | Select-Object -Last 3) -join ' ').Trim()
    Write-Output "FAIL ${name}: fast-forward refused: $why"
    Report-Failure $Repo "fast-forward refused: $why"
    return $false
  }
  Report-Ok $Repo
  $n = Git-Out $Repo @('rev-list', '--count', "$old..$new")
  Write-Output "OK ${name}: updated $($old.Substring(0, 7)) -> $($new.Substring(0, 7)) ($n commits)"
  if ($Repo -eq $script:SelfRepo) { After-SelfUpdate $Repo $old $new }
  return $true
}

function Test-Task([string]$Name) {
  if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) { return $false }
  [bool](Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue)
}

# This repo's follow-ups. Writes indented lines under its result line; steps for you start "  TODO".
function After-SelfUpdate([string]$Repo, [string]$Old, [string]$New) {
  $changed = @((Git-Out $Repo @('diff', '--name-only', $Old, $New)) -split "`n" | Where-Object { $_ })
  $todo = @()

  # the NPU agent's model server starts from a copy of start-ovms.ps1 (hermes\wsl\install.ps1 -NpuAgent)
  $launcher = if ($env:USERPROFILE) { Join-Path $env:USERPROFILE 'hermes-npu\run\start-ovms.ps1' } else { '' }
  if ($changed -contains 'hermes/npu-agent/ovms/start-ovms.ps1' -and $launcher -and (Test-Path $launcher)) {
    try {
      Copy-Item -Force -ErrorAction Stop (Join-Path $Repo 'hermes\npu-agent\ovms\start-ovms.ps1') $launcher
      Write-Output "  copied the NPU model server launcher"
      $todo += "The NPU model server's launcher changed. Restart it when it suits you: Stop-ScheduledTask 'NPU agent OVMS'; Start-ScheduledTask 'NPU agent OVMS'"
    } catch {
      Write-Output "  ! couldn't copy the NPU model server launcher: $_"
      $todo += "The NPU model server's launcher changed but couldn't be copied. Copy it, then restart it: Copy-Item -Force hermes\npu-agent\ovms\start-ovms.ps1 `"$launcher`"; Stop-ScheduledTask 'NPU agent OVMS'; Start-ScheduledTask 'NPU agent OVMS'"
    }
  }
  # only when the task is installed: a manual run never turns 5-minute updates on
  if ($changed -contains 'pc/install-auto-update.ps1' -and (Test-Task 'Repo auto-update')) {
    $inst = Join-Path $Repo 'pc\install-auto-update.ps1'
    & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $inst -Refresh *> $null
    if ($LASTEXITCODE -eq 0) { Write-Output "  re-registered the auto-update task" }
    else {
      Write-Output "  ! couldn't re-register the auto-update task"
      $todo += "The auto-update task's setup changed but couldn't be re-registered: powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1"
    }
  }

  # Steps that need an Administrator PowerShell: listed, never run from here.
  if ($changed -contains 'hermes/wsl/keep-wsl-running.ps1' -and ((Test-Task 'Hermes WSL') -or (Test-Task 'NPU agent WSL'))) {
    $todo += "keep-wsl-running.ps1 changed. In an Administrator PowerShell: powershell -ExecutionPolicy Bypass -File hermes\wsl\keep-wsl-running.ps1"
  }
  if (($changed | Where-Object { $_ -match '^pc/(install-windows|pc-power|firmware)\.ps1$' }) -and (Test-Path 'C:\ProgramData\pc-power')) {
    $todo += "/pc power control changed. In an Administrator PowerShell: powershell -ExecutionPolicy Bypass -File pc\install-windows.ps1"
  }

  $pending = Join-Path $State 'todo'
  $have = if (Test-Path $pending) { @(Get-Content $pending) } else { @() }
  foreach ($t in $todo) {
    Write-Output "  TODO $t"
    if ($have -notcontains $t) { Add-Content -Path $pending -Value $t }
  }
  if ($todo.Count) {
    Send-Note ("PC (Windows, $env:COMPUTERNAME) updated to $($New.Substring(0, 7)). One step for you, in the repo folder:`n" +
      (($todo | ForEach-Object { "- $_" }) -join "`n"))
  }
}

function Show-Status {
  $last = Join-Path $State 'last-run'
  if (Test-Path $last) { Get-Content $last } else { 'No run yet.' }
  $pending = Join-Path $State 'todo'
  if ((Test-Path $pending) -and (Get-Content $pending)) {
    ''; "Steps for you (in $($script:SelfRepo), then: pc\auto-update.ps1 -Done):"
    Get-Content $pending | ForEach-Object { "  - $_" }
  }
  ''
  if (Test-Task 'Repo auto-update') {
    $i = Get-ScheduledTaskInfo -TaskName 'Repo auto-update'
    "task 'Repo auto-update': last run $($i.LastRunTime), next run $($i.NextRunTime), last result 0x{0:X}" -f $i.LastTaskResult
  } else {
    'Task not installed: powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1'
  }
}

# ------------------------------------------------------------------ main
$script:SelfRepo = Get-SelfRepo
if ($Status) { Show-Status; exit 0 }
if ($Done) { Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $State 'todo'); 'Steps list cleared.'; exit 0 }

# one run at a time (a slow fetch must not overlap the next run): an exclusive handle on a lock file
try {
  $lock = [System.IO.File]::Open((Join-Path $State 'lock'), 'OpenOrCreate', 'ReadWrite', 'None')
} catch {
  'another run is still going'
  exit 0
}
try {
  Read-Env
  $failed = $false
  $lines = @("run $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')")
  foreach ($r in Get-RepoList) {
    $res = @(Update-Repo $r)
    $ok = $res[-1]
    $lines += @($res | Select-Object -SkipLast 1)
    if ($ok -ne $true) { $failed = $true }
  }
  Set-Content -Path (Join-Path $State 'last-run') -Value $lines
  $lines
} finally {
  $lock.Close()
}
if ($failed) { exit 1 } else { exit 0 }
