<#
.SYNOPSIS
  OpenVINO Model Server with the NPU agent's model (Phi-4-mini on the NPU), reachable from WSL only.

.DESCRIPTION
  Started at logon by the Task Scheduler task "NPU agent OVMS" (hermes/wsl/install.ps1 -NpuAgent).
  OVMS listens on Windows's WSL adapter ("vEthernet (WSL ...)") and on nothing else, so the LAN never
  reaches it; the firewall rule "NPU agent OVMS (WSL)" lets only that adapter in. Inside WSL,
  npu-ovms-relay forwards minikube's 192.168.49.1:8765 to it (hermes/wsl/setup.sh).

  The adapter's address can change when WSL restarts, so this keeps watching: if the address moves or
  OVMS stops, it starts OVMS again on the current address. Runs until the task is stopped.

  Everything lives in -Root (default %USERPROFILE%\hermes-npu): ovms\ (the server), the model, cache\
  (NPU compile cache: the first start compiles for ~2 min, later starts take ~10 s) and logs\.
#>
[CmdletBinding()]
param(
  [string]$Root = (Join-Path $env:USERPROFILE "hermes-npu"),
  [string]$Model = "ovms\models\local\Phi-4-mini-instruct-int4-cw-awq-ov",
  [string]$Distro = "Debian",
  [int]$Port = 8765,
  [int]$GrpcPort = 8766            # localhost only; outside Hyper-V's reserved ranges (9256-10155 here)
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
$proc = $null; $boundIp = $null
while ($true) {
  $ip = Get-WslIp
  if (-not $ip) {
    # The adapter exists only while WSL runs: start it (the "Hermes WSL" task keeps it running).
    & wsl.exe -d $Distro -- true 2>$null | Out-Null
    Start-Sleep -Seconds 10
    continue
  }
  if ($proc -and -not $proc.HasExited -and $ip -eq $boundIp) { Start-Sleep -Seconds 30; continue }
  if ($proc -and -not $proc.HasExited) { Note "WSL adapter moved ${boundIp} -> ${ip}: restarting OVMS"; $proc.Kill(); $proc.WaitForExit() }
  elseif ($proc) { Note "OVMS exited ($($proc.ExitCode)): restarting" }
  # an OVMS left over from an earlier run of this script would hold the ports
  Get-Process ovms -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe } | Stop-Process -Force
  if (Test-Path $log) { Move-Item -Force $log "$log.1" }
  $ovmsArgs = @("--rest_port", $Port, "--rest_bind_address", $ip, "--port", $GrpcPort, "--grpc_bind_address", "127.0.0.1",
            "--model_name", "phi4", "--model_path", "`"$modelPath`"", "--cache_dir", "`"$(Join-Path $Root 'cache')`"",
            "--log_level", "INFO")
  $proc = Start-Process -FilePath $exe -ArgumentList $ovmsArgs -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput $log -RedirectStandardError "$log.err"
  $boundIp = $ip
  Note "OVMS started (pid $($proc.Id)) on ${ip}:$Port"
  Start-Sleep -Seconds 30
}
