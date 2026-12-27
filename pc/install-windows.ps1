# ==============================================================================
#  install-windows.ps1: let the Pi's bot (/pc) see and switch this Windows install
#
#    Run in PowerShell as Administrator, from the repo folder:
#      powershell -ExecutionPolicy Bypass -File pc\install-windows.ps1            set up (safe to re-run)
#      powershell -ExecutionPolicy Bypass -File pc\install-windows.ps1 -Remove    undo
#
#  1. OpenSSH Server on port 2222 (Omarchy uses 22 on the same address), firewall: only the Pi
#  2. C:\ProgramData\pc-power\pc-power.ps1, writable only by Administrators
#  3. the bot's key (made on the Pi, fetched through WSL's Hermes SSH key) in
#     administrators_authorized_keys, locked to pc-power.ps1 and to the Pi's address
#  4. this PC's SSH host key + "windows <ip> 2222 <you>" written to the Pi (no trust-on-first-use)
# ==============================================================================
param(
  [string]$PiHost = '192.168.1.3',
  [string]$PiUser = 'admin',
  [int]$Port = 2222,
  [string]$WslDistro = 'Debian',
  [string]$LinuxBootEntryId = '',
  [switch]$Remove
)
$ErrorActionPreference = 'Stop'
$Tag = 'gsbot-pc-power'
$Dir = 'C:\ProgramData\pc-power'
$AK = 'C:\ProgramData\ssh\administrators_authorized_keys'
function Ok($m) { Write-Host "OK  $m" -ForegroundColor Green }
function Die($m) { Write-Host "ERR $m" -ForegroundColor Red; exit 1 }
# The Pi, through WSL (where the Hermes key for the Pi lives)
function Pi([string]$remote) {
  $out = wsl.exe -e ssh -i '~/.ssh/hermes_pi_ed25519' -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=8 "$PiUser@$PiHost" $remote
  if ($LASTEXITCODE -ne 0) { Die "couldn't run that on $PiUser@$PiHost through WSL's ~/.ssh/hermes_pi_ed25519" }
  $out
}
function Write-NoBom($path, $lines) { [IO.File]::WriteAllLines($path, [string[]]$lines, (New-Object Text.UTF8Encoding $false)) }

$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { Die 'Run PowerShell as Administrator.' }
$User = $env:USERNAME

if ($Remove) {
  $prior = Join-Path $Dir 'prior.json'
  if (Test-Path $prior) {   # put sshd's port, its default firewall rule and its startup back as they were
    $p = Get-Content $prior -Raw | ConvertFrom-Json
    $cfg = 'C:\ProgramData\ssh\sshd_config'
    $rest = Get-Content $cfg | Where-Object { $_ -notmatch '^\s*#?\s*Port\s+\d+' }
    $portLine = if ($p.Port) { "Port $($p.Port)" } else { '#Port 22' }
    Write-NoBom $cfg (@($portLine) + $rest)
    if ($p.RuleEnabled) { Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue | Enable-NetFirewallRule }
    if ($p.Startup) { Set-Service sshd -StartupType $p.Startup }
    if ($p.Running) { Restart-Service sshd } else { Stop-Service sshd -ErrorAction SilentlyContinue }
  }
  if (Test-Path $AK) { Write-NoBom $AK (Get-Content $AK | Where-Object { $_ -notmatch " $Tag$" }) }
  Remove-Item -Recurse -Force $Dir -ErrorAction SilentlyContinue
  Remove-NetFirewallRule -DisplayName 'PC power (Pi)' -ErrorAction SilentlyContinue
  Pi "sed -i '/^windows /d' ~/.ssh/pc_hosts 2>/dev/null; true" | Out-Null
  Ok 'removed (OpenSSH Server stays installed)'; exit 0
}

# 1) OpenSSH Server on $Port
$cap = Get-WindowsCapability -Online -Name 'OpenSSH.Server*' | Select-Object -First 1
if ($cap.State -ne 'Installed') { Add-WindowsCapability -Online -Name $cap.Name | Out-Null }
$cfg = 'C:\ProgramData\ssh\sshd_config'
$fresh = $cap.State -ne 'Installed'
if (-not (Test-Path $cfg)) { Start-Service sshd; Stop-Service sshd }    # first start writes the default config + host keys
New-Item -ItemType Directory -Force $Dir | Out-Null
if (-not (Test-Path "$Dir\prior.json")) {   # what -Remove puts back
  $svc = Get-Service sshd
  $rule = Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue
  $oldPort = (Get-Content $cfg | Where-Object { $_ -match '^\s*Port\s+(\d+)' } | Select-Object -First 1) -replace '^\s*Port\s+', ''
  @{ Port = $oldPort; RuleEnabled = [bool]($rule -and $rule.Enabled -eq 'True' -and -not $fresh)
     Startup = if ($fresh) { 'Manual' } else { "$($svc.StartType)" }; Running = (-not $fresh) -and $svc.Status -eq 'Running' } |
    ConvertTo-Json | Set-Content "$Dir\prior.json"
}
$lines = Get-Content $cfg | Where-Object { $_ -notmatch '^\s*#?\s*Port\s+\d+' }
Write-NoBom $cfg (@("Port $Port") + $lines)
Set-Service sshd -StartupType Automatic
Restart-Service sshd
Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue | Disable-NetFirewallRule
Remove-NetFirewallRule -DisplayName 'PC power (Pi)' -ErrorAction SilentlyContinue
New-NetFirewallRule -DisplayName 'PC power (Pi)' -Direction Inbound -Protocol TCP -LocalPort $Port `
  -RemoteAddress $PiHost -Action Allow -Profile Any | Out-Null
Ok "OpenSSH Server on :$Port, firewall: only $PiHost"

# 2) pc-power.ps1, only Administrators/SYSTEM can change it
New-Item -ItemType Directory -Force $Dir | Out-Null
Copy-Item -Force (Join-Path $PSScriptRoot 'pc-power.ps1') "$Dir\pc-power.ps1"
Copy-Item -Force (Join-Path $PSScriptRoot 'firmware.ps1') "$Dir\firmware.ps1"
Set-Content -NoNewline -Path "$Dir\wsl-distro.txt" -Value $WslDistro
if ($LinuxBootEntryId) {
  if ($LinuxBootEntryId -notmatch '^\{?[0-9a-fA-F-]{36}\}?$') { Die 'LinuxBootEntryId must be the Linux firmware entry GUID from bcdedit /enum firmware.' }
  Set-Content -NoNewline -Path "$Dir\linux-boot-entry.txt" -Value $LinuxBootEntryId
}
icacls.exe $Dir /inheritance:r /grant:r 'Administrators:(OI)(CI)F' 'SYSTEM:(OI)(CI)F' 'Users:(OI)(CI)RX' | Out-Null
Ok "$Dir\pc-power.ps1"

# 3) the bot's key, made on the Pi (the private half never leaves it)
$pub = (Pi "mkdir -p ~/.ssh && chmod 700 ~/.ssh && { test -f ~/.ssh/pc_power_ed25519 || ssh-keygen -q -t ed25519 -N '' -C $Tag -f ~/.ssh/pc_power_ed25519; } && cat ~/.ssh/pc_power_ed25519.pub" | Select-Object -Last 1)
$parts = "$pub".Trim() -split '\s+'
if ($parts.Count -lt 2 -or $parts[0] -ne 'ssh-ed25519') { Die "unexpected key from the Pi: $pub" }
$cmd = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $Dir\pc-power.ps1"
$line = "from=`"$PiHost`",restrict,command=`"$cmd`" $($parts[0]) $($parts[1]) $Tag"
$keep = @(); if (Test-Path $AK) { $keep = @(Get-Content $AK | Where-Object { $_ -and $_ -notmatch " $Tag$" }) }
Write-NoBom $AK ($keep + $line)
icacls.exe $AK /inheritance:r /grant:r 'Administrators:F' 'SYSTEM:F' | Out-Null    # sshd ignores the file otherwise
Ok "bot key in $AK (only pc-power.ps1, only from $PiHost)"

# 4) tell the Pi how to reach this OS and which host key to expect
$ip = (Find-NetRoute -RemoteIPAddress $PiHost | Where-Object IPAddress | Select-Object -First 1).IPAddress
if (-not $ip) { Die "can't find this PC's address towards $PiHost" }
$hk = ((Get-Content 'C:\ProgramData\ssh\ssh_host_ed25519_key.pub' -Raw).Trim() -split '\s+')[0..1] -join ' '
Pi ("touch ~/.ssh/pc_known_hosts ~/.ssh/pc_hosts && chmod 600 ~/.ssh/pc_known_hosts ~/.ssh/pc_hosts && " +
    "{ ssh-keygen -R '[$ip]:$Port' -f ~/.ssh/pc_known_hosts >/dev/null 2>&1; true; } && echo '[$ip]:$Port $hk' >> ~/.ssh/pc_known_hosts && " +
    "sed -i '/^windows /d' ~/.ssh/pc_hosts && echo 'windows $ip $Port $User' >> ~/.ssh/pc_hosts") | Out-Null
Ok "the Pi knows Windows: $User@${ip}:$Port (host key pinned)"

# test the way the bot will run it
$test = Pi "ssh -i ~/.ssh/pc_power_ed25519 -p $Port -o BatchMode=yes -o IdentitiesOnly=yes -o UserKnownHostsFile=~/.ssh/pc_known_hosts -o StrictHostKeyChecking=yes -o ConnectTimeout=5 $User@$ip status || true"
if ("$test" -match '^OK') { Ok "the Pi can reach pc-power. In Telegram: /pc  ($test)" }
else { Die "the Pi couldn't run pc-power here: $test" }
