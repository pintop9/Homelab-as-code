# ==============================================================================
#  pc-step.ps1: the PC side of /steps. Runs ONE step of scripts/steps/steps.tsv after your tap.
#
#  Installed by pc\install-pc-steps.ps1 in C:\ProgramData\pc-steps\ (Administrators and SYSTEM only).
#  This PC's bot key on the Pi (~/.ssh/pc_steps_<name>_ed25519) is locked to this file (forced command, only from
#  the Pi's address), so the request comes in SSH_ORIGINAL_COMMAND and must be exactly one of:
#      check                        "OK ready ..." from the WSL side
#      run <step id> <40-hex>       the step the card showed, at the commit it showed (a Windows step's
#                                   files come with it on stdin)
#
#  Every check is made inside WSL, as root, by /usr/local/lib/pc-steps/pc_step_run.py (a root-owned
#  copy): the step must be a wsl row of steps.tsv as merged on main, and the PC's copy of the repo
#  must be on main with no local edits; it runs there as root.
#  A windows step never goes through WSL (any program of yours can become root there with
#  wsl -u root). The Pi's bot sends it on stdin, built from the Pi's own copy of the repo at the
#  card's commit: the script and the files its "# pc-steps-needs:" line names, with their SHA-256,
#  and its time limit and flags (see Read-Bundle). This file writes them into run\ here
#  (Administrators only), checks each one and runs the script from there as Administrator, with no
#  input, killed at its time limit. Output streams back to the bot; the last line is
#  "RESULT <exit code> <seconds>" or "ERR <reason>". Logs: C:\ProgramData\pc-steps\logs (Windows
#  steps), /var/log/pc-steps in WSL (WSL steps).
# ==============================================================================
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
$Dir = $PSScriptRoot
$Logs = Join-Path $Dir 'logs'
$RunDir = Join-Path $Dir 'run'
$Runner = '/usr/local/lib/pc-steps/pc_step_run.py'
$IdRe = '^[a-z0-9][a-z0-9-]{1,47}$'
$ShaRe = '^[0-9a-f]{40}$'
$ScriptRe = '^[A-Za-z0-9_./-]+\.ps1$'
$ArgRe = '^[A-Za-z0-9_./=:,@+-]{1,120}$'
$FileRe = '^FILE ([A-Za-z0-9_][A-Za-z0-9_./-]{0,199}) ([0-9a-f]{64}) ([A-Za-z0-9+/]+={0,2})$'
$MaxFiles = 8
$FirstLineSeconds = 240     # WSL must answer by then (it may update the PC's copy first)
$WslCapMinutes = 130        # a WSL step is killed by the runner at its own limit; this is a backstop

function Say([string]$s) { [Console]::Out.WriteLine($s); [Console]::Out.Flush() }

function Read-Conf {
  $c = @{}
  $path = Join-Path $Dir 'pc-steps.conf'
  if (-not (Test-Path $path)) { throw 'no pc-steps.conf: run pc\install-pc-steps.ps1 as Administrator' }
  foreach ($line in Get-Content $path) {
    if ($line -match '^\s*([A-Za-z]+)\s*=\s*(.*?)\s*$') { $c[$Matches[1]] = $Matches[2] }
  }
  foreach ($k in 'Distro', 'RepoWin') { if (-not $c[$k]) { throw "$k missing in $path" } }
  if ($c.Distro -notmatch '^[A-Za-z0-9._-]{1,64}$') { throw 'bad Distro in pc-steps.conf' }
  return $c
}

function Start-Proc([string]$file, [string]$arguments, [string]$cwd) {
  $psi = New-Object Diagnostics.ProcessStartInfo
  $psi.FileName = $file
  $psi.Arguments = $arguments
  $psi.WorkingDirectory = $cwd
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardInput = $true
  $psi.RedirectStandardOutput = $true
  $psi.StandardOutputEncoding = New-Object Text.UTF8Encoding $false
  $p = [Diagnostics.Process]::Start($psi)
  $p.StandardInput.Close()     # no input: a step that asks a question gets end-of-file
  return $p
}

function Stop-Tree($p) {
  try { & taskkill.exe /T /F /PID $p.Id 2>&1 | Out-Null } catch { }
}

# Read a process's output line by line until it ends. $onLine gets each line. Returns $true if it
# ended by itself, $false if it was killed ($firstSeconds without a first line, or $capSeconds in all).
function Read-Lines($p, [int]$firstSeconds, [int]$capSeconds, [scriptblock]$onLine) {
  $start = Get-Date
  $any = $false
  $task = $p.StandardOutput.ReadLineAsync()
  while ($true) {
    # the limits are checked on every pass, so a step that keeps printing is stopped too
    $secs = ((Get-Date) - $start).TotalSeconds
    if ((-not $any -and $firstSeconds -gt 0 -and $secs -gt $firstSeconds) -or $secs -gt $capSeconds) {
      Stop-Tree $p
      return $false
    }
    if ($task.Wait(1000)) {
      $line = $task.Result
      if ($null -eq $line) { $p.WaitForExit(); return $true }
      $any = $true
      & $onLine $line
      $task = $p.StandardOutput.ReadLineAsync()
    }
  }
}

function Invoke-Wsl($conf, [string]$cmdArgs, [int]$capSeconds, [scriptblock]$onLine) {
  $wslArgs = "-d $($conf.Distro) -u root -- /usr/bin/python3 $Runner $cmdArgs"
  $p = Start-Proc 'wsl.exe' $wslArgs $Dir
  return (Read-Lines $p $FirstLineSeconds $capSeconds $onLine)
}

# The files WSL sent, written into a fresh folder under run\ (Administrators only, like the rest of
# this folder), each checked against its SHA-256. Returns that folder, or $null after saying ERR.
function Write-StepFiles([hashtable]$files, [string]$id) {
  if (Test-Path -LiteralPath $RunDir) { Remove-Item -LiteralPath $RunDir -Recurse -Force }
  $root = Join-Path $RunDir ("{0}-{1}" -f (Get-Date -Format 'yyyyMMdd-HHmmss'), $id)
  New-Item -ItemType Directory -Force $root | Out-Null
  $sha = [Security.Cryptography.SHA256]::Create()
  foreach ($rel in $files.Keys) {
    $f = $files[$rel]
    $bytes = [Convert]::FromBase64String($f.B64)
    $got = -join ($sha.ComputeHash($bytes) | ForEach-Object { $_.ToString('x2') })
    if ($got -ne $f.Sha) { Say "ERR $rel arrived damaged"; return $null }
    $path = Join-Path $root ($rel -replace '/', '\')
    New-Item -ItemType Directory -Force (Split-Path $path -Parent) | Out-Null
    [IO.File]::WriteAllBytes($path, $bytes)
  }
  return $root
}

# What the Pi's bot sent on stdin for a Windows step, built from its own copy of the repo at the
# card's commit:
#     STEP <id> <pc|any>
#     FILE <path> <sha256> <base64>      the script, then the files its "# pc-steps-needs:" line names
#     WINDOWS <minutes> <commit> <script> <args>
#     END
# Returns $null when nothing was sent (a WSL step). Anything else throws.
function Read-Bundle {
  $files = @{}; $step = $null; $plan = $null; $done = $false; $n = 0; $size = 0
  while ($true) {
    $l = [Console]::In.ReadLine()
    if ($null -eq $l) { break }
    $n++; $size += $l.Length
    if ($done -or $n -gt ($MaxFiles + 3) -or $size -gt 1MB) { throw 'too much on stdin' }
    if ($l -ceq 'END') { $done = $true; continue }
    if (-not $step) {
      if ($l -cmatch '^STEP ([a-z0-9][a-z0-9-]{1,47}) ([a-z0-9][a-z0-9-]{0,15}|any)$') {
        $step = @{ Id = $Matches[1]; Pc = $Matches[2] }; continue
      }
      throw 'bad stdin: expected STEP'
    }
    if (-not $plan -and $l -cmatch $FileRe) {
      $rel = $Matches[1]
      if (($rel -split '/') -contains '..' -or $files.ContainsKey($rel)) { throw "bad file name: $rel" }
      $files[$rel] = @{ Sha = $Matches[2]; B64 = $Matches[3] }; continue
    }
    if (-not $plan -and $l -cmatch '^WINDOWS (\d{1,3}) ([0-9a-f]{40}) (\S+)( .+)?$') {
      $plan = @{ Minutes = [int]$Matches[1]; Commit = $Matches[2]; Script = $Matches[3]
                 Args = @(if ($Matches[4]) { $Matches[4].Trim() -split ' ' }) }
      continue
    }
    throw 'bad stdin line'
  }
  if ($n -eq 0) { return $null }
  if (-not ($step -and $plan -and $done)) { throw 'stdin ended early' }
  return @{ Id = $step.Id; Pc = $step.Pc; Commit = $plan.Commit; Minutes = $plan.Minutes; Script = $plan.Script
            Args = [string[]]$plan.Args; Files = $files }
}

function Invoke-WindowsStep($conf, [string]$id, [int]$minutes, [string]$commit, [string]$script, [string[]]$stepArgs, [hashtable]$files) {
  if ($script -notmatch $ScriptRe -or ($script -split '/') -contains '..') { Say 'ERR bad script path'; return 2 }
  foreach ($a in $stepArgs) { if ($a -notmatch $ArgRe) { Say "ERR argument not allowed: $a"; return 2 } }
  if ($minutes -lt 1 -or $minutes -gt 120) { Say 'ERR bad time limit'; return 2 }
  if (-not $files.ContainsKey($script)) { Say "ERR WSL didn't send $script"; return 2 }
  $root = Write-StepFiles $files $id
  if (-not $root) { return 2 }
  $path = Join-Path $root ($script -replace '/', '\')

  $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
  $log = Join-Path $Logs "$stamp-$id.log"
  Say "running $id at $($commit.Substring(0, 7)): $script $($stepArgs -join ' ')"
  $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
  $inner = "`"$ps`" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$path`" $($stepArgs -join ' ') 2>&1"
  $start = Get-Date
  $w = New-Object IO.StreamWriter($log, $false, (New-Object Text.UTF8Encoding $false))
  try {
    $w.WriteLine("# $id $commit $script $($stepArgs -join ' ')")
    $p = Start-Proc (Join-Path $env:SystemRoot 'System32\cmd.exe') "/d /s /c `"$inner`"" $Dir
    $ended = Read-Lines $p 0 ($minutes * 60) { param($l) $w.WriteLine($l); $w.Flush(); Say $l }
    if ($ended) { $rc = $p.ExitCode } else { $rc = 124; $w.WriteLine("# killed after $minutes min"); Say "killed after $minutes min" }
  } catch {
    $rc = 127; $w.WriteLine("# could not start: $($_.Exception.Message)")
  } finally {
    $w.Close()
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
  }
  $secs = [int]((Get-Date) - $start).TotalSeconds
  Add-Content -Path (Join-Path $Logs 'audit.log') -Value ("{0}`t{1}`t{2}`trc={3}`t{4}s`t{5}" -f (Get-Date -Format s), $id, $commit, $rc, $secs, (Split-Path $log -Leaf))
  Say "RESULT $rc $secs"
  return $rc
}

$req = "$env:SSH_ORIGINAL_COMMAND".Trim()
$lock = $null
try {
  $conf = Read-Conf
  New-Item -ItemType Directory -Force $Logs | Out-Null
  if ($req -eq 'check') {
    $ended = Invoke-Wsl $conf 'check' 120 { param($l) Say $l }
    if (-not $ended) { Say "ERR WSL $($conf.Distro) didn't answer: /pc can restart it" }
    exit 0
  }
  $parts = $req -split ' '
  if ($parts.Count -ne 3 -or $parts[0] -ne 'run' -or $parts[1] -notmatch $IdRe -or $parts[2] -notmatch $ShaRe) {
    Say "ERR expected: run <id> <commit>"; exit 2
  }
  $id = $parts[1]; $sha = $parts[2]
  try { $lock = [IO.File]::Open((Join-Path $Logs '.lock'), 'OpenOrCreate', 'ReadWrite', 'None') }
  catch { Say "ERR another step is running: try again when it's done"; exit 2 }

  # A Windows step's files and plan come from the Pi on stdin, never from WSL: any program of this
  # PC's user can become root in WSL (wsl -u root), so nothing WSL says may decide what runs here
  # as Administrator. With nothing on stdin it is a WSL step, and WSL runs it.
  $b = Read-Bundle
  if ($b) {
    if ($b.Id -ne $id -or $b.Commit -ne $sha) { Say 'ERR the files sent are for another step'; exit 2 }
    if ($b.Pc -ne 'any' -and $b.Pc -ne $conf.Name) { Say "ERR this step is for $($b.Pc), and this PC is $($conf.Name)"; exit 2 }
    $rc = Invoke-WindowsStep $conf $id $b.Minutes $sha $b.Script $b.Args $b.Files
    exit $rc
  }
  $ended = Invoke-Wsl $conf "run $id $sha" ($WslCapMinutes * 60) { param($l) Say $l }
  if (-not $ended) { Say "ERR WSL $($conf.Distro) didn't answer in time: /pc can restart it"; exit 2 }
  exit 0      # it already said RESULT (or ERR)
} catch {
  Say "ERR $($_.Exception.Message)"; exit 1
} finally {
  if ($lock) { $lock.Close() }
}
