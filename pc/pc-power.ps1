# ==============================================================================
#  pc-power.ps1: what the Pi's bot (/pc) may do on Windows. Installed by pc\install-windows.ps1
#  in C:\ProgramData\pc-power\ (writable only by Administrators). The bot's SSH key is locked
#  to running this file (forced command); the request comes in SSH_ORIGINAL_COMMAND and must be
#  one of: status | wsl-start | wsl-stop | wsl-restart | reboot-linux | reboot-windows | reboot | shutdown
#  Answers one line: "OK ..." or "ERR ...".
#  reboot-linux sets the firmware's one-time boot sequence ({fwbootmgr} bootsequence) to the
#  Linux entry, so the normal boot order is unchanged.
# ==============================================================================
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'firmware.ps1')
$cmd = "$env:SSH_ORIGINAL_COMMAND".Trim()
if (-not $cmd) { $cmd = 'status' }

function Later([string]$what) {   # give the SSH reply time to reach the Pi first (/t > 0 implies /f)
  if ($what -eq 'off') { shutdown.exe /s /t 5 /c "Shut down from the Pi (/pc)" | Out-Null }
  else { shutdown.exe /r /t 5 /c "Restart from the Pi (/pc)" | Out-Null }
}

function Wsl-Run([string[]]$wslArgs, [int]$seconds = 10) {
  # wsl.exe hangs forever when WSL is wedged; give up after $seconds. $null = it hung.
  $job = Start-Job -ScriptBlock { param($a) ((wsl.exe @a 2>$null) -join "`n") -replace "`0", "" } -ArgumentList (,$wslArgs)
  if (Wait-Job $job -Timeout $seconds) { $out = Receive-Job $job; Remove-Job $job -Force; return "$out" }
  Stop-Job $job; Remove-Job $job -Force
  return $null
}

function Wsl-IsRunning([string]$distro) {
  # $true / $false, or $null when wsl.exe doesn't answer (WSL stuck)
  $running = Wsl-Run @('--list', '--running', '--quiet')
  if ($null -eq $running) { return $null }
  return $running -match "(?im)^\s*$([regex]::Escape($distro))\s*$"
}

function Wsl-Unstick {
  # WSL is wedged: shut it all down (kills the WSL VM if --shutdown itself hangs)
  if ($null -eq (Wsl-Run @('--shutdown') 30)) {
    Get-Process -Name 'wsl', 'wslhost', 'wslrelay', 'vmmemWSL' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
  }
  Start-Sleep -Seconds 3
}

function Wait-Wsl([bool]$wanted, [string]$distro) {
  $until = (Get-Date).AddSeconds(120)   # time-based: a stuck wsl.exe makes each check slow
  while ((Get-Date) -lt $until) {
    if ((Wsl-IsRunning $distro) -eq $wanted) { return $true }
    Start-Sleep -Seconds 2
  }
  return $false
}

try {
  switch ($cmd) {
    'status' {
      $os = Get-CimInstance Win32_OperatingSystem
      $up = (Get-Date) - $os.LastBootUpTime
      $distroFile = Join-Path $PSScriptRoot 'wsl-distro.txt'
      $distro = if (Test-Path $distroFile) { (Get-Content $distroFile -Raw).Trim() } else { 'Debian' }
      $r = Wsl-IsRunning $distro
      $wsl = if ($null -eq $r) { 'stuck' } elseif ($r) { 'running' } else { 'stopped' }
      $ollama = try { Invoke-RestMethod -TimeoutSec 2 'http://127.0.0.1:11434/api/version' | Out-Null; 'running' } catch { 'stopped' }
      "OK $($os.Caption), up {0}h {1}m; WSL $distro $wsl; Ollama $ollama" -f [int][math]::Floor($up.TotalHours), $up.Minutes
    }
    'wsl-start' {
      $distroFile = Join-Path $PSScriptRoot 'wsl-distro.txt'
      $distro = if (Test-Path $distroFile) { (Get-Content $distroFile -Raw).Trim() } else { 'Debian' }
      $r = Wsl-IsRunning $distro
      if ($r -eq $true) { "OK WSL $distro is already running"; break }
      if ($null -eq $r) { Wsl-Unstick }
      Start-ScheduledTask -TaskName 'Hermes WSL'
      if (Wait-Wsl $true $distro) { "OK WSL $distro started" }
      else { "ERR WSL $distro did not start within 2 minutes"; exit 1 }
    }
    'wsl-stop' {
      $distroFile = Join-Path $PSScriptRoot 'wsl-distro.txt'
      $distro = if (Test-Path $distroFile) { (Get-Content $distroFile -Raw).Trim() } else { 'Debian' }
      Stop-ScheduledTask -TaskName 'Hermes WSL' -ErrorAction SilentlyContinue
      if ($null -eq (Wsl-Run @('--terminate', $distro) 20)) { Wsl-Unstick }
      if (Wait-Wsl $false $distro) { "OK WSL $distro stopped" }
      else { "ERR WSL $distro did not stop within 2 minutes"; exit 1 }
    }
    'wsl-restart' {
      $distroFile = Join-Path $PSScriptRoot 'wsl-distro.txt'
      $distro = if (Test-Path $distroFile) { (Get-Content $distroFile -Raw).Trim() } else { 'Debian' }
      Stop-ScheduledTask -TaskName 'Hermes WSL' -ErrorAction SilentlyContinue
      if ($null -eq (Wsl-Run @('--terminate', $distro) 20)) { Wsl-Unstick }
      if (-not (Wait-Wsl $false $distro)) { Wsl-Unstick }
      if (-not (Wait-Wsl $false $distro)) { "ERR WSL $distro did not stop"; exit 1 }
      Start-ScheduledTask -TaskName 'Hermes WSL'
      if (Wait-Wsl $true $distro) { "OK WSL $distro restarted" }
      else { "ERR WSL $distro did not restart within 2 minutes"; exit 1 }
    }
    'reboot-linux' {
      $firmware = (bcdedit.exe /enum firmware) -join "`n"
      if ($LASTEXITCODE -ne 0) { 'ERR bcdedit could not read the firmware boot list'; exit 1 }
      $configured = Join-Path $PSScriptRoot 'linux-boot-entry.txt'
      try {
        $id = Get-LinuxFirmwareEntryId $firmware $(if (Test-Path $configured) { (Get-Content $configured -Raw).Trim() })
      } catch { "ERR $($_.Exception.Message)"; exit 1 }
      bcdedit.exe /set '{fwbootmgr}' bootsequence $id | Out-Null
      if ($LASTEXITCODE -ne 0) { "ERR bcdedit couldn't set the one-time boot"; exit 1 }
      "OK next boot: $id (Linux), rebooting"; Later 'reboot'
    }
    { $_ -in 'reboot-windows', 'reboot' } { "OK rebooting"; Later 'reboot' }
    'shutdown' { "OK shutting down"; Later 'off' }
    default { "ERR not allowed: $($cmd.Substring(0, [math]::Min(40, $cmd.Length)))"; exit 2 }
  }
} catch { "ERR $($_.Exception.Message)"; exit 1 }
