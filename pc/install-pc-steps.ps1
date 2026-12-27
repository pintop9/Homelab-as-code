# ==============================================================================
#  install-pc-steps.ps1: let the Pi's bot run approved admin steps on this PC (/steps, after your tap)
#
#    Once per PC, in PowerShell as Administrator, from the repo folder (the WSL copy, where the CI
#    runners or Hermes run). -Name says which PC this is; the steps list (scripts/steps/steps.tsv)
#    uses it for steps meant for one PC only (wsl@pad, windows@gaming):
#      powershell -ExecutionPolicy Bypass -File pc\install-pc-steps.ps1 -Name gaming   the gaming PC
#      powershell -ExecutionPolicy Bypass -File pc\install-pc-steps.ps1 -Name pad      NpuLaptop
#      powershell -ExecutionPolicy Bypass -File pc\install-pc-steps.ps1 -Status        what's installed, last runs
#      powershell -ExecutionPolicy Bypass -File pc\install-pc-steps.ps1 -Remove        undo
#    -Refresh (what the bot's own refresh step runs) only copies the runner files again.
#
#  1. C:\ProgramData\pc-steps\pc-step.ps1 + pc-steps.conf + logs\, Administrators and SYSTEM only
#  2. inside WSL, as root: /usr/local/lib/pc-steps/{pc_step_run.py,pi_step_run.py} (root-owned copies)
#     and /etc/pc-steps.conf (this repo, its owner, this PC's name, /var/log/pc-steps)
#  3. OpenSSH Server for the Pi. With /pc set up (pc\install-windows.ps1) its sshd, port and firewall
#     rule are used as they are. Otherwise: installed if missing (on -Port, 2222) and a firewall rule
#     that lets only the Pi in. An sshd you already run keeps its port
#  4. this PC's own bot key, made on the Pi (~/.ssh/pc_steps_<name>_windows_ed25519, the private half never
#     leaves it), in administrators_authorized_keys, locked to pc-step.ps1 and to the Pi's address
#  5. on the Pi: this PC's SSH host key (pinned as pcsteps-<name>-windows, no trust-on-first-use) and a line in
#     ~/.ssh/pc_steps_hosts: "<name> windows <ip> <port> <user> <mac> <broadcast>", so the bot can
#     reach this PC and wake it when it's off
#  6. a test the way the bot runs it: "check" over SSH from the Pi
#  It talks to the Pi through WSL: with the Hermes key (~/.ssh/hermes_pi_ed25519) when WSL has it,
#  otherwise ssh asks for the Pi's password once.
#  The bot's refresh step runs this from a checked copy (pc-step.ps1's run\ folder, never the
#  checkout), so it reads the repo's path from pc-steps.conf, and the files below come with it:
# pc-steps-needs: pc/pc-step.ps1 scripts/steps/pi_step_run.py scripts/steps/pc_step_run.py
# ==============================================================================
param(
  [string]$Name = '',
  [string]$PiHost = '192.168.1.3',
  [string]$PiUser = 'admin',
  [string]$Distro = '',
  [int]$Port = 2222,
  [switch]$Refresh,
  [switch]$Status,
  [switch]$Remove
)
$ErrorActionPreference = 'Stop'
$Tag = 'gsbot-pc-steps'
$Dir = 'C:\ProgramData\pc-steps'
$PowerDir = 'C:\ProgramData\pc-power'
$AK = 'C:\ProgramData\ssh\administrators_authorized_keys'
$Cfg = 'C:\ProgramData\ssh\sshd_config'
$Rule = 'PC steps (Pi)'
$Lib = '/usr/local/lib/pc-steps'
$NameRe = '^[a-z0-9][a-z0-9-]{0,15}$'
function Ok($m) { Write-Host "OK  $m" -ForegroundColor Green }
function Warn($m) { Write-Host "!   $m" -ForegroundColor Yellow }
function Die($m) { Write-Host "ERR $m" -ForegroundColor Red; exit 1 }
function Write-NoBom($path, $lines) {
  # nothing left (say, the bot key was the only line) writes an empty file, not a null that throws
  $arr = [string[]]@($lines | Where-Object { $null -ne $_ })
  [IO.File]::WriteAllLines($path, $arr, (New-Object Text.UTF8Encoding $false))
}

# a re-run with no flags (the bot's refresh step) keeps what the first run was given
$saved = @{}
if (Test-Path "$Dir\pc-steps.conf") {
  foreach ($l in Get-Content "$Dir\pc-steps.conf") { if ($l -match '^\s*([A-Za-z]+)\s*=\s*(.*?)\s*$') { $saved[$Matches[1]] = $Matches[2] } }
}
if (-not $PSBoundParameters.ContainsKey('PiHost') -and $saved.PiHost) { $PiHost = $saved.PiHost }
if (-not $PSBoundParameters.ContainsKey('PiUser') -and $saved.PiUser) { $PiUser = $saved.PiUser }
if (-not $Name -and $saved.Name) { $Name = $saved.Name }
if (-not $Distro -and $saved.Distro) { $Distro = $saved.Distro }
if ($PiHost -notmatch '^[A-Za-z0-9.:-]{1,253}$') { Die "bad -PiHost: $PiHost" }
if ($PiUser -notmatch '^[a-z_][a-z0-9_-]{0,31}$') { Die "bad -PiUser: $PiUser" }

$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { Die 'Run PowerShell as Administrator.' }
if (-not $Distro) {
  $f = Join-Path $PowerDir 'wsl-distro.txt'
  $Distro = if (Test-Path $f) { (Get-Content $f -Raw).Trim() } else { 'Debian' }
}
if ($Distro -notmatch '^[A-Za-z0-9._-]{1,64}$') { Die "bad distro name: $Distro" }

# The Pi, through WSL. One connection for the whole run (ControlMaster), so a password is asked once.
$script:PiKeyArgs = $null
function Pi([string]$remote, [switch]$Soft) {
  if ($null -eq $script:PiKeyArgs) {
    & wsl.exe -d $Distro -e sh -c 'test -f ~/.ssh/hermes_pi_ed25519' 2>$null | Out-Null
    $script:PiKeyArgs = if ($LASTEXITCODE -eq 0) { @('-i', '~/.ssh/hermes_pi_ed25519') } else { @() }
    if (-not $script:PiKeyArgs) { Write-Host "WSL $Distro has no Hermes key for the Pi: ssh asks for ${PiUser}'s password on the Pi once." }
  }
  $opts = $script:PiKeyArgs + @('-o', 'ControlMaster=auto', '-o', 'ControlPath=/tmp/pc-steps-%C', '-o', 'ControlPersist=120',
                                '-o', 'ConnectTimeout=8')
  $out = & wsl.exe -d $Distro -e ssh @opts "$PiUser@$PiHost" $remote
  if ($LASTEXITCODE -ne 0) {
    if ($Soft) { return $null }
    Die "couldn't run that on $PiUser@$PiHost through WSL $Distro"
  }
  $out
}
function Root([string]$sh) {
  $out = wsl.exe -d $Distro -u root -- sh -c $sh
  if ($LASTEXITCODE -ne 0) { Die "this failed as root in WSL ${Distro}: $sh" }
  $out
}
# A file from this script's own copy of the repo into WSL as root (0644, root-owned), as base64 on
# stdin: a refresh runs from a folder only Administrators can read, which WSL may not see.
function Put-Root([string]$src, [string]$dest) {
  $bytes = [IO.File]::ReadAllBytes($src)
  $want = -join ([Security.Cryptography.SHA256]::Create().ComputeHash($bytes) | ForEach-Object { $_.ToString('x2') })
  $got = [Convert]::ToBase64String($bytes) | & wsl.exe -d $Distro -u root -- sh -c ("set -e; base64 -di > $dest.new; " +
         "chown root:root $dest.new; chmod 0644 $dest.new; mv -f $dest.new $dest; sha256sum $dest | cut -c1-64")
  if ($LASTEXITCODE -ne 0 -or "$got".Trim() -ne $want) { Die "couldn't copy $src into WSL $Distro as root" }
}

if ($Status) {
  if (Test-Path "$Dir\pc-steps.conf") { Get-Content "$Dir\pc-steps.conf" } else { Write-Host 'not installed' }
  $keyed = (Test-Path $AK) -and (Select-String -Path $AK -Pattern " $Tag$" -Quiet)
  Write-Host "bot key in administrators_authorized_keys: $keyed"
  if (Test-Path "$Dir\logs\audit.log") { Write-Host 'last Windows steps:'; Get-Content "$Dir\logs\audit.log" -Tail 10 }
  Write-Host 'last WSL steps:'; wsl.exe -d $Distro -u root -- sh -c 'tail -n 10 /var/log/pc-steps/audit.log 2>/dev/null || echo none'
  exit 0
}

if ($Remove) {
  if (Test-Path $AK) { Write-NoBom $AK (Get-Content $AK | Where-Object { $_ -notmatch " $Tag$" }) }
  Remove-NetFirewallRule -DisplayName $Rule -ErrorAction SilentlyContinue
  $prior = Join-Path $Dir 'prior.json'
  if (Test-Path $prior) {   # sshd as it was before this installer set it up
    $p = Get-Content $prior -Raw | ConvertFrom-Json
    if ($p.SetPort) { Write-NoBom $Cfg (Get-Content $Cfg | Where-Object { $_ -notmatch '^\s*Port\s+\d+' }) }
    if ($p.RuleEnabled) { Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue | Enable-NetFirewallRule }
    if ($p.Startup) { Set-Service sshd -StartupType $p.Startup }
    if ($p.Running) { Restart-Service sshd } else { Stop-Service sshd -ErrorAction SilentlyContinue }
  }
  Remove-Item -Recurse -Force $Dir -ErrorAction SilentlyContinue
  wsl.exe -d $Distro -u root -- sh -c "rm -rf $Lib /etc/pc-steps.conf" | Out-Null
  if ($Name -match $NameRe) {
    $gone = Pi ("sed -i '/^$Name windows /d' ~/.ssh/pc_steps_hosts 2>/dev/null; rm -f ~/.ssh/pc_steps_${Name}_windows_ed25519 ~/.ssh/pc_steps_${Name}_windows_ed25519.pub; " +
                "ssh-keygen -R pcsteps-$Name-windows -f ~/.ssh/pc_known_hosts >/dev/null 2>&1; echo ok") -Soft
    if ($null -eq $gone) { Warn "couldn't reach the Pi: remove the '$Name windows' line from ~/.ssh/pc_steps_hosts there yourself" }
  }
  Ok 'removed (OpenSSH Server stays installed; logs in WSL /var/log/pc-steps stay)'
  exit 0
}

if ($Name -notmatch $NameRe) { Die 'say which PC this is: -Name gaming (the gaming PC) or -Name pad (NpuLaptop)' }

# the repo: this file's folder, as WSL sees it; a refresh runs from a checked copy, so it keeps the
# checkout the first run recorded (pc-steps.conf is Administrators only)
# (ProviderPath: for \\wsl.localhost\... .Path has a "Microsoft.PowerShell.Core\FileSystem::" prefix)
$Src = (Resolve-Path (Join-Path $PSScriptRoot '..')).ProviderPath.TrimEnd('\')
if ($Refresh) {
  if (-not $saved.RepoWin) { Die 'no pc-steps.conf here yet: run this once by hand (see the top of this file)' }
  $RepoWin = $saved.RepoWin
} else {
  $RepoWin = $Src
}
if ($RepoWin -match '^\\\\wsl(\.localhost|\$)\\([^\\]+)(\\.*)?$') {
  # the WSL copy seen from Windows: the Linux path is the rest, in that distro
  if ($Matches[2] -ne $Distro) { Die "this repo is in WSL distro '$($Matches[2])', not '$Distro': re-run with -Distro $($Matches[2])" }
  $Repo = if ($Matches[3]) { $Matches[3] -replace '\\', '/' } else { '/' }
} else {
  $Repo = "$(& wsl.exe -d $Distro -- wslpath -a ($RepoWin -replace '\\', '/'))".Trim()
}
if ($Repo -notmatch '^/[A-Za-z0-9_./-]+$') { Die "can't see this repo from WSL $Distro ($RepoWin -> '$Repo')" }
$Owner = "$(& wsl.exe -d $Distro -- stat -c %U $Repo)".Trim()
if ($Owner -notmatch '^[a-z_][a-z0-9_-]{0,31}$' -or $Owner -eq 'root') { Die "the repo's owner in WSL should be your user, not '$Owner'" }
$branch = "$(& wsl.exe -d $Distro -- git -C $Repo symbolic-ref --short HEAD)".Trim()
if ($branch -ne 'main') { Warn "the repo is on '$branch': steps run only while it's on main" }

# 1) Windows side
# Anyone can make a folder in ProgramData, and one a normal program made first stays its own (icacls
# changes neither its owner nor other entries). So the folder must be owned by Administrators or SYSTEM
# and let in no one else; otherwise it is moved aside and made again, Administrators-only from the start.
$AdminSid = New-Object Security.Principal.SecurityIdentifier 'S-1-5-32-544'
$SystemSid = New-Object Security.Principal.SecurityIdentifier 'S-1-5-18'
function Test-AdminOnly([string]$path) {
  $acl = Get-Acl -LiteralPath $path
  if (@($AdminSid, $SystemSid) -notcontains $acl.GetOwner([Security.Principal.SecurityIdentifier])) { return $false }
  foreach ($r in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
    if (@($AdminSid, $SystemSid) -notcontains $r.IdentityReference) { return $false }
  }
  return $true
}
if ((Test-Path -LiteralPath $Dir) -and -not (Test-AdminOnly $Dir)) {
  $aside = "pc-steps.untrusted-$(Get-Date -Format yyyyMMddHHmmss)"
  Rename-Item -LiteralPath $Dir -NewName $aside      # a rename, never a delete: it may hold links elsewhere
  Warn "$Dir wasn't Administrators-only (another program may have made it): moved to C:\ProgramData\$aside. Look at it, then delete it."
}
if (-not (Test-Path -LiteralPath $Dir)) {
  $acl = New-Object Security.AccessControl.DirectorySecurity
  $acl.SetOwner($AdminSid)
  $acl.SetAccessRuleProtection($true, $false)
  foreach ($sid in $AdminSid, $SystemSid) {
    $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
  }
  [IO.Directory]::CreateDirectory($Dir, $acl) | Out-Null    # made with its rules, no moment open to others
}
if (-not (Test-AdminOnly $Dir)) { Die "$Dir isn't Administrators-only: fix its owner and permissions, then re-run" }
New-Item -ItemType Directory -Force "$Dir\logs" | Out-Null
Copy-Item -Force (Join-Path $PSScriptRoot 'pc-step.ps1') "$Dir\pc-step.ps1"
Write-NoBom "$Dir\pc-steps.conf" @("Name=$Name", "Distro=$Distro", "RepoWin=$RepoWin", "PiHost=$PiHost", "PiUser=$PiUser")
Ok "$Dir\pc-step.ps1 (Administrators only)"

# 2) WSL side, as root (the runner is Python 3: installed with apt if the distro lacks it)
Root ("test -x /usr/bin/python3 || { command -v apt-get >/dev/null && apt-get update -qq && " +
      "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 >/dev/null; }; test -x /usr/bin/python3") | Out-Null
Root "set -e; install -d -o root -g root -m 0755 $Lib" | Out-Null
foreach ($f in 'pi_step_run.py', 'pc_step_run.py') { Put-Root (Join-Path $Src "scripts\steps\$f") "$Lib/$f" }
Root ("set -e; umask 077; printf 'REPO=%s\nOWNER=%s\nLOG_DIR=/var/log/pc-steps\nPC=%s\nKIND=wsl\n' $Repo $Owner $Name > /etc/pc-steps.conf; " +
      "install -d -m 0700 /var/log/pc-steps") | Out-Null
Ok "WSL ${Distro}: $Lib (root), /etc/pc-steps.conf (repo $Repo, owner $Owner, PC $Name)"

if ($Refresh) { Ok 'refreshed (SSH, the key and the Pi side left as they are)'; exit 0 }

# 3) OpenSSH Server, reachable from the Pi only
if (Test-Path "$PowerDir\pc-power.ps1") {
  $SshPort = [int]((Get-Content $Cfg | Where-Object { $_ -match '^\s*Port\s+(\d+)' } | Select-Object -First 1) -replace '^\s*Port\s+', '')
  Ok "OpenSSH Server: /pc's, port $SshPort and its firewall rule (only $PiHost)"
} else {
  $cap = Get-WindowsCapability -Online -Name 'OpenSSH.Server*' | Select-Object -First 1
  $fresh = $cap.State -ne 'Installed'
  if ($fresh) { Add-WindowsCapability -Online -Name $cap.Name | Out-Null }
  if (-not (Test-Path $Cfg)) { Start-Service sshd; Stop-Service sshd }    # first start writes the default config + host keys
  $svc = Get-Service sshd
  $wasRunning = (-not $fresh) -and $svc.Status -eq 'Running'
  $defRule = Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue
  $portLine = Get-Content $Cfg | Where-Object { $_ -match '^\s*Port\s+(\d+)' } | Select-Object -First 1
  $setPort = $false
  if ($portLine) {
    $SshPort = [int]($portLine -replace '^\s*Port\s+', '')   # an sshd you already set up keeps its port
  } elseif (-not $wasRunning) {
    $SshPort = $Port
    Write-NoBom $Cfg (@("Port $Port") + @(Get-Content $Cfg | Where-Object { $_ -notmatch '^\s*#?\s*Port\s+\d+' }))
    $setPort = $true
  } else {
    $SshPort = 22                                            # already running on its default port: left as is
  }
  if (-not (Test-Path "$Dir\prior.json")) {   # what -Remove puts back
    @{ SetPort = $setPort; RuleEnabled = [bool]($defRule -and $defRule.Enabled -eq 'True' -and -not $fresh)
       Startup = if ($fresh) { 'Manual' } else { "$($svc.StartType)" }; Running = $wasRunning } |
      ConvertTo-Json | Set-Content "$Dir\prior.json"
  }
  if ($fresh) {   # the default rule lets anyone in: this installer's rule lets only the Pi in
    Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue | Disable-NetFirewallRule
  }
  Set-Service sshd -StartupType Automatic
  if ($setPort -or (Get-Service sshd).Status -ne 'Running') { Restart-Service sshd }
  Remove-NetFirewallRule -DisplayName $Rule -ErrorAction SilentlyContinue
  New-NetFirewallRule -DisplayName $Rule -Direction Inbound -Protocol TCP -LocalPort $SshPort `
    -RemoteAddress $PiHost -Action Allow -Profile Any | Out-Null
  Ok "OpenSSH Server on :$SshPort, firewall rule '$Rule': only $PiHost"
}
if ($SshPort -lt 1 -or $SshPort -gt 65535) { Die "can't read sshd's port from $Cfg" }

# 4) this PC's bot key, made on the Pi
$Key = "pc_steps_${Name}_windows_ed25519"
$Alias = "pcsteps-$Name-windows"
$pub = (Pi "mkdir -p ~/.ssh && chmod 700 ~/.ssh && { test -f ~/.ssh/$Key || ssh-keygen -q -t ed25519 -N '' -C $Tag-$Name -f ~/.ssh/$Key; } && cat ~/.ssh/$Key.pub" | Select-Object -Last 1)
$parts = "$pub".Trim() -split '\s+'
if ($parts.Count -lt 2 -or $parts[0] -ne 'ssh-ed25519') { Die "unexpected key from the Pi: $pub" }
$cmd = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $Dir\pc-step.ps1"
$line = "from=`"$PiHost`",restrict,command=`"$cmd`" $($parts[0]) $($parts[1]) $Tag"
$keep = @(); if (Test-Path $AK) { $keep = @(Get-Content $AK | Where-Object { $_ -and $_ -notmatch " $Tag$" }) }
Write-NoBom $AK ($keep + $line)
icacls.exe $AK /inheritance:r /grant:r 'Administrators:F' 'SYSTEM:F' | Out-Null    # sshd ignores the file otherwise
Ok "bot key in $AK (only pc-step.ps1, only from $PiHost)"

# 5) tell the Pi how to reach and wake this PC, and which host key to expect
$addr = Find-NetRoute -RemoteIPAddress $PiHost | Where-Object IPAddress | Select-Object -First 1
if (-not $addr) { Die "can't find this PC's address towards $PiHost" }
$ip = $addr.IPAddress
$mac = '-'; $bcast = '255.255.255.255'
try {
  $ad = Get-NetAdapter -InterfaceIndex $addr.InterfaceIndex
  $mac = ($ad.MacAddress -replace '-', ':').ToLower()
  if ($ad.PhysicalMediaType -match '802\.11' -or $ad.InterfaceDescription -match 'Wi-?Fi|Wireless') {
    Warn 'this PC reaches the Pi over Wi-Fi: waking it from off usually works only over a cable'
  }
  $b = ([Net.IPAddress]$ip).GetAddressBytes()
  $pl = [int]$addr.PrefixLength
  if ($pl -ge 8 -and $pl -le 30) {
    $bcast = (0..3 | ForEach-Object {
      $bits = [Math]::Max(0, [Math]::Min(8, $pl - 8 * $_))
      $mask = (256 - [int][Math]::Pow(2, 8 - $bits)) % 256
      $b[$_] -bor (255 -bxor $mask)
    }) -join '.'
  }
} catch { Warn "no MAC address for Wake-on-LAN: $($_.Exception.Message)" }
if ($mac -notmatch '^([0-9a-f]{2}:){5}[0-9a-f]{2}$') { $mac = '-' }
$hk = ((Get-Content 'C:\ProgramData\ssh\ssh_host_ed25519_key.pub' -Raw).Trim() -split '\s+')[0..1] -join ' '
$User = $env:USERNAME
if ($User -notmatch '^[A-Za-z0-9._-]{1,64}$') { Die "can't use this Windows user name over SSH: $User" }
Pi ("touch ~/.ssh/pc_known_hosts ~/.ssh/pc_steps_hosts && chmod 600 ~/.ssh/pc_known_hosts ~/.ssh/pc_steps_hosts && " +
    "{ ssh-keygen -R $Alias -f ~/.ssh/pc_known_hosts >/dev/null 2>&1; true; } && echo '$Alias $hk' >> ~/.ssh/pc_known_hosts && " +
    "sed -i '/^$Name windows /d' ~/.ssh/pc_steps_hosts && echo '$Name windows $ip $SshPort $User $mac $bcast' >> ~/.ssh/pc_steps_hosts") | Out-Null
Ok "the Pi knows $Name (Windows): $User@${ip}:$SshPort, host key pinned, wakes with $mac"

# 6) test it the way the bot runs it
$test = Pi ("ssh -i ~/.ssh/$Key -p $SshPort -o BatchMode=yes -o IdentitiesOnly=yes -o UserKnownHostsFile=~/.ssh/pc_known_hosts -o HostKeyAlias=$Alias " +
            "-o StrictHostKeyChecking=yes -o ConnectTimeout=5 $User@$ip check || true")
if ("$test" -match 'OK ready') { Ok "the Pi can reach pc-step on $Name. In Telegram: /steps  ($("$test".Trim()))" }
else { Die "the Pi couldn't run pc-step here: $test" }
