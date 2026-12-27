<#
.SYNOPSIS
  OpenVINO Model Server with the NPU agent's model (Phi-4-mini on the NPU), for WSL and the Pi only.

.DESCRIPTION
  Started at logon by the Task Scheduler task "NPU agent OVMS" (hermes/wsl/install.ps1 -NpuAgent).
  OVMS listens on every address (-Bind all, the default), so the Pi's bot can run its daily check of the
  backup model (scripts/gsbot/backup_check.py) without a relay that breaks when WSL's address moves.
  The firewall is what keeps the LAN out: "NPU agent OVMS (WSL)" lets in Windows's WSL adapter and
  "NPU agent OVMS (Pi)" lets in the Pi's address, both for ovms.exe on this port only; nothing else
  on the LAN gets in. Inside WSL, npu-ovms-relay forwards minikube's 192.168.49.1:8765 to it
  (hermes/wsl/setup.sh).

  -Bind wsl keeps the older setup: OVMS on the WSL adapter ("vEthernet (WSL ...)") only, restarted when
  that address moves. It's also used, with a note in start-ovms.log, while a netsh portproxy still holds
  this port (the hand-made relay from before): delete it in an Administrator PowerShell and the next
  check moves OVMS to every address by itself.

  Keeps watching and starts OVMS again if it stops. Runs until the task is stopped.

  Everything lives in -Root (default %USERPROFILE%\hermes-npu): ovms\ (the server), the model, cache\
  (NPU compile cache: the first start compiles for ~2 min, later starts take ~10 s) and logs\.
#>
[CmdletBinding()]
param(
  [string]$Root = (Join-Path $env:USERPROFILE "hermes-npu"),
  [string]$Model = "ovms\models\local\Phi-4-mini-instruct-int4-cw-awq-ov",
  [string]$Distro = "Debian",
  [int]$Port = 8765,
  [int]$GrpcPort = 8766,           # localhost only; outside Hyper-V's reserved ranges (9256-10155 here)
  [ValidateSet("all", "wsl")]
  [string]$Bind = "all"             # all: every address, the firewall lets in only WSL and the Pi; wsl: WSL adapter only
)
$ErrorActionPreference = "Stop"
$bin = Join-Path $Root "ovms"
$exe = Join-Path $bin "ovms.exe"
$modelPath = Join-Path $Root $Model
$logs = Join-Path $Root "logs"
New-Item -ItemType Directory -Force $logs, (Join-Path $Root "cache") | Out-Null
$log = Join-Path $logs "ovms-npu-agent.log"
function Note($m) { Add-Content -Path (Join-Path $logs "start-ovms.log") -Value "$(Get-Date -Format s) $m" }
foreach ($p in $exe, (Join-Path $modelPath "graph.pbtxt")) { if (-not (Test-Path $p)) { Note "missing $p"; exit 1 } }

function Get-WslIp {
  (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.InterfaceAlias -like "vEthernet (WSL*" } | Select-Object -First 1).IPAddress
}

$env:PATH = "$bin;$bin\python;$env:PATH"
$env:PYTHONHOME = "$bin\python"
# A netsh portproxy on this port (the hand-made relay to the WSL adapter) would take the port from an
# OVMS on every address. Reading the list needs no admin; deleting it does, so it's only noted.
function Test-PortProxy([int]$p) {
  [bool](@(netsh interface portproxy show v4tov4 2>$null) | Where-Object { $_ -match "^\S+\s+$p\s" })
}

$proc = $null; $boundIp = $null; $noted = $false
while ($true) {
  $ip = Get-WslIp
  if (-not $ip) {
    # The adapter exists only while WSL runs: start it (the "Hermes WSL" task keeps it running).
    & wsl.exe -d $Distro -- true 2>$null | Out-Null
    Start-Sleep -Seconds 10
    continue
  }
  $want = "0.0.0.0"
  if ($Bind -eq "wsl") { $want = $ip }
  elseif (Test-PortProxy $Port) {
    $want = $ip
    if (-not $noted) { Note "a netsh portproxy holds port ${Port}: OVMS stays on the WSL adapter until it's deleted"; $noted = $true }
  }
  if ($proc -and -not $proc.HasExited -and $want -eq $boundIp) { Start-Sleep -Seconds 30; continue }
  if ($proc -and -not $proc.HasExited) { Note "listen address ${boundIp} -> ${want}: restarting OVMS"; $proc.Kill(); $proc.WaitForExit() }
  elseif ($proc) { Note "OVMS exited ($($proc.ExitCode)): restarting" }
  # an OVMS left over from an earlier run of this script would hold the ports
  Get-Process ovms -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe } | Stop-Process -Force
  if (Test-Path $log) { Move-Item -Force $log "$log.1" }
  $ovmsArgs = @("--rest_port", $Port, "--rest_bind_address", $want, "--port", $GrpcPort, "--grpc_bind_address", "127.0.0.1",
            "--model_name", "phi4", "--model_path", "`"$modelPath`"", "--cache_dir", "`"$(Join-Path $Root 'cache')`"",
            "--log_level", "INFO")
  $proc = Start-Process -FilePath $exe -ArgumentList $ovmsArgs -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput $log -RedirectStandardError "$log.err"
  $boundIp = $want
  Note "OVMS started (pid $($proc.Id)) on ${want}:$Port"
  Start-Sleep -Seconds 30
}
