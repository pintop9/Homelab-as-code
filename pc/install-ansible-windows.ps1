# ==============================================================================
#  install-ansible-windows.ps1: let the Pi's Ansible (the handheld remote) run jobs on this Windows
#
#    Run in PowerShell as Administrator, from the repo folder, after pc\install-windows.ps1 (/pc)
#    and after scripts/install-pc-remote.sh on the Pi:
#      powershell -ExecutionPolicy Bypass -File pc\install-ansible-windows.ps1            set up (safe to re-run)
#      powershell -ExecutionPolicy Bypass -File pc\install-ansible-windows.ps1 -Remove    undo
#
#  1. the Pi's Ansible key (made on the Pi) in administrators_authorized_keys, only from the Pi's
#     address. Unlike /pc's key it is NOT locked to one script: Ansible runs PowerShell as you
#     (an Administrator). sshd, its port (2222) and its firewall rule (only the Pi) stay as /pc set them.
#  2. this network card's MAC address on the Pi (~/.ssh/pc_wol) for Wake-on-LAN, and a check of
#     the Windows side of Wake-on-LAN (the BIOS side is yours to turn on)
#  3. a test from the Pi: Ansible's win_ping
# ==============================================================================
param(
  [string]$PiHost = '192.168.1.3',
  [string]$PiUser = 'admin',
  [switch]$EnableWakeOnLan,
  [switch]$Remove
)
$ErrorActionPreference = 'Stop'
$Tag = 'gsbot-pc-ansible'
$AK = 'C:\ProgramData\ssh\administrators_authorized_keys'
function Ok($m) { Write-Host "OK  $m" -ForegroundColor Green }
function Warn($m) { Write-Host "!   $m" -ForegroundColor Yellow }
function Die($m) { Write-Host "ERR $m" -ForegroundColor Red; exit 1 }
# The Pi, through WSL (where the Hermes key for the Pi lives), the same way pc\install-windows.ps1 does
function Pi([string]$remote) {
  $out = wsl.exe -e ssh -i '~/.ssh/hermes_pi_ed25519' -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=8 "$PiUser@$PiHost" $remote
  if ($LASTEXITCODE -ne 0) { Die "couldn't run that on $PiUser@$PiHost through WSL's ~/.ssh/hermes_pi_ed25519" }
  $out
}
function Write-NoBom($path, $lines) { [IO.File]::WriteAllLines($path, [string[]]$lines, (New-Object Text.UTF8Encoding $false)) }

$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { Die 'Run PowerShell as Administrator.' }

if ($Remove) {
  if (Test-Path $AK) { Write-NoBom $AK (Get-Content $AK | Where-Object { $_ -notmatch " $Tag$" }) }
  Pi 'rm -f ~/.ssh/pc_wol' | Out-Null
  Ok 'removed the Ansible key and the Wake-on-LAN address (/pc stays as it is)'; exit 0
}

if (-not (Test-Path 'C:\ProgramData\pc-power\pc-power.ps1')) { Die 'Set up /pc first: pc\install-windows.ps1' }

# 1) the Ansible key, made on the Pi by scripts/install-pc-remote.sh
$pub = (Pi 'cat ~/.ssh/pc_ansible_ed25519.pub 2>/dev/null || echo missing' | Select-Object -Last 1)
$parts = "$pub".Trim() -split '\s+'
if ($parts[0] -eq 'missing') { Die 'no Ansible key on the Pi yet: run sudo bash scripts/install-pc-remote.sh there first' }
if ($parts.Count -lt 2 -or $parts[0] -ne 'ssh-ed25519') { Die "unexpected key from the Pi: $pub" }
$line = "from=`"$PiHost`",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty $($parts[0]) $($parts[1]) $Tag"
$keep = @(); if (Test-Path $AK) { $keep = @(Get-Content $AK | Where-Object { $_ -and $_ -notmatch " $Tag$" }) }
Write-NoBom $AK ($keep + $line)
icacls.exe $AK /inheritance:r /grant:r 'Administrators:F' 'SYSTEM:F' | Out-Null    # sshd ignores the file otherwise
Ok "Ansible key in $AK (only from $PiHost)"

# 2) Wake-on-LAN: the MAC of the card that reaches the Pi, and the network's broadcast address
$route = Find-NetRoute -RemoteIPAddress $PiHost | Where-Object IPAddress | Select-Object -First 1
if (-not $route) { Die "can't find this PC's network card towards $PiHost" }
$nic = Get-NetAdapter -InterfaceIndex $route.InterfaceIndex
$mac = $nic.MacAddress -replace '-', ':'
$ip = [Net.IPAddress]::Parse($route.IPAddress).GetAddressBytes()
$bits = [int]$route.PrefixLength
$bcast = for ($i = 0; $i -lt 4; $i++) {
  $keepBits = [Math]::Max(0, [Math]::Min(8, $bits - 8 * $i))
  $ip[$i] -bor (255 -shr $keepBits)
}
$bcast = $bcast -join '.'
if ($mac -notmatch '^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$') { Die "unexpected MAC address: $mac" }
if ($bcast -notmatch '^(\d{1,3}\.){3}\d{1,3}$') { Die "unexpected broadcast address: $bcast" }
Pi "umask 077 && echo '$mac $bcast' > ~/.ssh/pc_wol" | Out-Null
Ok "Wake-on-LAN on the Pi: $mac via $bcast ($($nic.Name))"
if ($nic.InterfaceDescription -match 'Wi-?Fi|Wireless|802\.11') { Warn "$($nic.Name) is Wi-Fi: most PCs only wake from a cable" }
$pm = Get-NetAdapterPowerManagement -Name $nic.Name -ErrorAction SilentlyContinue
if ($pm -and "$($pm.WakeOnMagicPacket)" -ne 'Enabled') {
  if ($EnableWakeOnLan) { Set-NetAdapterPowerManagement -Name $nic.Name -WakeOnMagicPacket Enabled; Ok "turned on Wake on Magic Packet for $($nic.Name)" }
  else { Warn "Wake on Magic Packet is off for $($nic.Name). Re-run with -EnableWakeOnLan to turn it on." }
}
$fast = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power' -ErrorAction SilentlyContinue).HiberbootEnabled
if ($fast -eq 1) { Warn 'Fast Startup is on: many PCs then ignore Wake-on-LAN after a shut down (sleep is fine). Control Panel > Power Options > Choose what the power buttons do.' }
Warn 'Also turn on Wake-on-LAN (or "Power on by PCI-E") in the BIOS if it is not on yet.'

# 3) test the way the remote will run it
$test = Pi "~/.local/share/pc-remote/bin/pc-remote ping windows 2>&1 | grep -E 'SUCCESS|UNREACHABLE|FAILED|ERROR' | head -3; true"
if ("$test" -match 'SUCCESS') { Ok "the Pi's Ansible reaches this PC. Open the remote page or the handheld app." }
else { Die "the Pi's Ansible couldn't reach this PC: $test" }
