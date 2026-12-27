<#
.SYNOPSIS
  One command: Hermes on Windows, the same Hermes as on Omarchy (dual boot).

.DESCRIPTION
  Run from the repo folder in an Administrator PowerShell:

    powershell -ExecutionPolicy Bypass -File hermes\wsl\install.ps1

  What it does (safe to re-run, each step skips what's done):
   1. WSL 2 + the distro (Debian by default, kept if it exists), systemd on, NAT networking (the default).
      Not mirrored: in mirrored mode WSL puts a seccomp listener on PID 1 that every process inherits,
      and gVisor's systrap platform (Hermes's sandbox) then fails with "creating process: out of memory"
      (agent-substrate/substrate#4163). The Pi's bot still reaches Hermes at http://<LanIp>:8083 (step 4b).
   2. Ollama for Windows (uses the GPU), listening on the network, models qwen3:8b and qwen3.5:9b
   3. Firewall: Ollama from the Pi + WSL, Hermes's A2A port only from the Pi; the home Wi-Fi set to Private
   4. Inside WSL: hermes/wsl/setup.sh (Docker Engine, minikube, kagent, the manifests from
      git + Argo CD, start-at-boot units; long steps print a heartbeat every 30 s)
   4b. Windows relays <LanIp>:8083 to Hermes in WSL (127.0.0.1:18083, WSL's localhost forwarding):
       the LAN can't reach WSL's NAT address directly
   5. Task Scheduler "Hermes WSL" (keep-wsl-running.ps1): at Windows startup and user logon, starts WSL hidden,
      keeps it running and starts it again within 5 minutes if it stops

.NOTES
  Needs Windows 11 22H2+. Keep the PC awake when plugged in.
  Config comes from git (Argo CD), memory from the Pi (kagent-db): see hermes/README.md.
#>
[CmdletBinding()]
param(
  [string]$PiHost = "192.168.1.3",
  [string]$PiUser = "admin",
  [string]$LanIp = "",
  [string]$Distro = "Debian",           # any existing WSL distro works (Debian, Ubuntu-24.04)
  [int]$WslMemoryGB = 0,
  [int]$MinikubeCpus = 0,
  [string]$MinikubeMemory = "",
  [int]$WslA2aPort = 18083,             # where Hermes listens inside WSL; Windows relays 8083 to it
  [int]$WslStatusPort = 18084,          # hermes-status inside WSL; Windows relays 8084 to it
  # -NpuAgent: the standby Hermes on the laptop (hermes/npu-agent/README.md): Phi-4-mini on the NPU through
  # OVMS instead of Ollama, small minikube, no Argo CD; on the LAN only OVMS, for the Pi. Admin only for the firewall rules.
  [switch]$NpuAgent,
  [string]$NpuRoot = (Join-Path $env:USERPROFILE "hermes-npu"),
  [int]$OvmsMaxPromptLen = 8192
)
$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
function Say($m) { Write-Host "> $m" -ForegroundColor Cyan }
function Ok($m)  { Write-Host "OK $m" -ForegroundColor Green }
function Die($m) { Write-Host "X $m" -ForegroundColor Red; exit 1 }
function Wsl-Root([string]$cmd) { & wsl.exe -d $Distro -u root -- bash -c $cmd; if ($LASTEXITCODE) { Die "WSL: $cmd" } }

if ($NpuAgent) {
  # ---------------------------------------------------------------- NPU agent (laptop, NPU)
  $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
  if ([Environment]::OSVersion.Version.Build -lt 22621) { Die "Needs Windows 11 22H2 or newer." }
  # small, so the laptop stays usable: minikube 4 CPUs / 6 GB inside a WSL capped at 8 GB
  if ($WslMemoryGB -le 0) { $WslMemoryGB = 8 }
  if ($MinikubeCpus -le 0) { $MinikubeCpus = 4 }
  if (-not $MinikubeMemory) { $MinikubeMemory = "6g" }
  Ok "npu profile: WSL ${WslMemoryGB} GB; minikube $MinikubeCpus CPUs, $MinikubeMemory; model from $NpuRoot"

  Say "1) WSL 2 + $Distro"
  $have = (wsl.exe -l -q) -replace "`0", "" | Where-Object { $_.Trim() -eq $Distro }
  if (-not $have) {
    wsl.exe --install -d $Distro --no-launch
    if ($LASTEXITCODE) { Die "wsl --install -d $Distro failed" }
  }
  Wsl-Root "command -v sudo >/dev/null || (apt-get update -qq && apt-get install -y -qq sudo >/dev/null)"
  $WslUser = ((& wsl.exe -d $Distro -- id -un) -replace "`0", "").Trim()
  if (-not $WslUser -or $WslUser -eq "root") {
    $WslUser = ($env:USERNAME.ToLower() -replace '[^a-z0-9_-]', '')
    Wsl-Root "id -u $WslUser >/dev/null 2>&1 || useradd -m -s /bin/bash -G sudo $WslUser"
  }
  Wsl-Root "usermod -aG sudo $WslUser; echo '$WslUser ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/90-hermes; chmod 440 /etc/sudoers.d/90-hermes"
  Wsl-Root "cp -n /etc/wsl.conf /etc/wsl.conf.bak-hermes 2>/dev/null; printf '[boot]\nsystemd=true\n[user]\ndefault=$WslUser\n[interop]\nappendWindowsPath=false\n' > /etc/wsl.conf"
  $cfg = Join-Path $env:USERPROFILE ".wslconfig"
  $want = "[wsl2]`r`nnetworkingMode=nat`r`nmemory=${WslMemoryGB}GB`r`nvmIdleTimeout=-1`r`n"
  if (-not (Test-Path $cfg) -or (Get-Content -Raw $cfg) -ne $want) {
    if (Test-Path $cfg) { Copy-Item $cfg "$cfg.bak-$(Get-Date -Format yyyyMMddHHmm)" }
    Set-Content -Path $cfg -Value $want -Encoding ascii -NoNewline
    wsl.exe --shutdown
    Ok ".wslconfig: NAT networking, ${WslMemoryGB} GB for all WSL distros (old file kept as .wslconfig.bak-*)"
  }
  & wsl.exe -d $Distro -- test -d /run/systemd/system
  if ($LASTEXITCODE) { wsl.exe --shutdown; Start-Sleep 3 }
  Ok "WSL user: $WslUser"

  Say "2) OVMS with Phi-4-mini on the NPU (Task Scheduler: 'NPU agent OVMS', at logon)"
  $ovmsExe = Join-Path $NpuRoot "ovms\ovms.exe"
  $model = Join-Path $NpuRoot "ovms\models\local\Phi-4-mini-instruct-int4-cw-awq-ov"
  if (-not (Test-Path $ovmsExe) -or -not (Test-Path (Join-Path $model "openvino_model.xml"))) {
    Die "No OVMS or model under ${NpuRoot}: build them first (hermes/npu-agent/ovms/README.md)"
  }
  Copy-Item (Join-Path $PSScriptRoot "..\npu-agent\ovms\chat_template.jinja") (Join-Path $model "chat_template.jinja") -Force
  $env:PATH = "$NpuRoot\ovms;$NpuRoot\ovms\python;$env:PATH"; $env:PYTHONHOME = "$NpuRoot\ovms\python"
  & $ovmsExe --configure --model_path $model --task text_generation --target_device NPU --tool_parser phi4 `
    --max_prompt_len $OvmsMaxPromptLen 2>&1 | Out-Null
  if ($LASTEXITCODE) { Die "ovms --configure failed" }
  # the task runs a copy, so it doesn't depend on where this repo is checked out
  New-Item -ItemType Directory -Force (Join-Path $NpuRoot "run") | Out-Null
  $launcher = Join-Path $NpuRoot "run\start-ovms.ps1"
  Copy-Item (Join-Path $PSScriptRoot "..\npu-agent\ovms\start-ovms.ps1") $launcher -Force
  $me = "$env:USERDOMAIN\$env:USERNAME"
  $userPrincipal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
  $userSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
  $ovmsAction = New-ScheduledTaskAction -Execute "conhost.exe" `
    -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$launcher`" -Root `"$NpuRoot`" -Distro $Distro"
  Register-ScheduledTask -TaskName "NPU agent OVMS" -Action $ovmsAction -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $me) `
    -Settings $userSettings -Principal $userPrincipal -Force | Out-Null

  Say "3) keep WSL running while you're logged on (Task Scheduler: 'NPU agent WSL')"
  $wslAction = New-ScheduledTaskAction -Execute "conhost.exe" `
    -Argument "--headless wsl.exe -d $Distro -u $WslUser -- sh -c `"exec sleep infinity`""
  Register-ScheduledTask -TaskName "NPU agent WSL" -Action $wslAction -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $me) `
    -Settings $userSettings -Principal $userPrincipal -Force | Out-Null
  Start-ScheduledTask -TaskName "NPU agent WSL"

  # Before OVMS starts: a program listening off-loopback with no rule makes Windows ask, and a prompt
  # answered without admin (or cancelled) leaves "Query User" Block rules for ovms.exe, which beat any Allow.
  # OVMS listens on every address (start-ovms.ps1); these two rules are what let anyone in: WSL's adapter
  # (the agent in minikube) and the Pi (the bot's daily backup check, scripts/gsbot/backup_check.py).
  # The hand-made relay from before (a netsh portproxy on 8765 and its rule) would hold the port: removed.
  Say "4) firewall: OVMS from WSL and the Pi ($PiHost) only"
  $fwCmd = "Get-NetFirewallRule -Name '*Query User*ovms.exe' -ErrorAction SilentlyContinue | Remove-NetFirewallRule; " +
           "Remove-NetFirewallRule -DisplayName 'NPU agent OVMS (WSL)', 'NPU agent OVMS (Pi)', 'NPU agent OVMS (Pi backup check)' -ErrorAction SilentlyContinue; " +
           "New-NetFirewallRule -DisplayName 'NPU agent OVMS (WSL)' -Direction Inbound -Protocol TCP -LocalPort 8765 " +
           "-Program '$ovmsExe' -InterfaceAlias (Get-NetAdapter -IncludeHidden | Where-Object Name -like 'vEthernet (WSL*').Name -Action Allow; " +
           "New-NetFirewallRule -DisplayName 'NPU agent OVMS (Pi)' -Direction Inbound -Protocol TCP -LocalPort 8765 " +
           "-Program '$ovmsExe' -RemoteAddress $PiHost -Action Allow; " +
           "@(netsh interface portproxy show v4tov4) -match '^\S+\s+8765\s' | ForEach-Object { " +
           "netsh interface portproxy delete v4tov4 listenaddress=`$((`$_ -split '\s+')[0]) listenport=8765 }"
  $blocked = @(Get-NetFirewallRule -Name "*Query User*ovms.exe" -ErrorAction SilentlyContinue | Where-Object Action -eq Block)
  $allowed = (Get-NetFirewallRule -DisplayName "NPU agent OVMS (WSL)" -ErrorAction SilentlyContinue) -and
             (Get-NetFirewallRule -DisplayName "NPU agent OVMS (Pi)" -ErrorAction SilentlyContinue)
  $relay = @(netsh interface portproxy show v4tov4 2>$null) -match '^\S+\s+8765\s'
  if ($allowed -and -not $blocked -and -not $relay) { Ok "rules exist" }
  elseif ($isAdmin) { Invoke-Expression $fwCmd | Out-Null; Ok "rules 'NPU agent OVMS (WSL)' and 'NPU agent OVMS (Pi)' added$(if ($blocked) { ', Windows''s ovms.exe block rules removed' })" }
  else { Write-Host "! Not elevated: in an Administrator PowerShell run once:`n  $fwCmd" -ForegroundColor Yellow }
  Start-ScheduledTask -TaskName "NPU agent OVMS"

  Say "5) Hermes inside WSL (Docker, minikube, kagent, hermes/npu-agent; takes a while the first time)"
  $wslRepo = (& wsl.exe -d $Distro -- wslpath -a ($Repo -replace '\\', '/')).Trim()
  & wsl.exe -d $Distro -u $WslUser -- env "HERMES_PROFILE=npu" "PI_HOST=$PiHost" "PI_USER=$PiUser" `
    "MINIKUBE_CPUS=$MinikubeCpus" "MINIKUBE_MEMORY=$MinikubeMemory" "WSL_A2A_PORT=$WslA2aPort" `
    bash "$wslRepo/hermes/wsl/setup.sh"
  if ($LASTEXITCODE) { Die "setup inside WSL failed (see above). Fix it and run this again." }
  Ok "NPU agent installed. Next steps by hand (Pi SSH key, shared memory): hermes/npu-agent/README.md"
  exit 0
}

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
  [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Die "Run this in an Administrator PowerShell (WSL, firewall and the task need it)." }
if ([Environment]::OSVersion.Version.Build -lt 22621) { Die "Needs Windows 11 22H2 or newer." }
try {
  $ramGB = [math]::Floor((Get-CimInstance Win32_ComputerSystem -ErrorAction Stop).TotalPhysicalMemory / 1GB)
} catch { Die "Couldn't read this PC's RAM/CPU inventory for safe WSL defaults: $($_.Exception.Message)" }
$logical = [Environment]::ProcessorCount
if ($WslMemoryGB -le 0) { $WslMemoryGB = [int][math]::Min(16, [math]::Max(6, [math]::Floor($ramGB * 0.45))) }
if ($MinikubeCpus -le 0) { $MinikubeCpus = [int][math]::Max(2, [math]::Min(6, $logical - 2)) }
if (-not $MinikubeMemory) { $MinikubeMemory = "$( [math]::Max(4, $WslMemoryGB - 4) )g" }
Ok "resource profile: Windows ${ramGB} GB RAM / $logical logical CPUs; WSL ${WslMemoryGB} GB; minikube $MinikubeCpus CPUs, $MinikubeMemory"
if (-not $LanIp) {
  try { $LanIp = (Find-NetRoute -RemoteIPAddress $PiHost -ErrorAction Stop | Select-Object -First 1).IPAddress } catch {}
}
if (-not $LanIp) { Die "Can't tell this PC's LAN address: run with -LanIp 192.168.1.x" }
Ok "PC on the LAN as $LanIp, Pi at $PiHost"

# ------------------------------------------------------------------ 1) WSL
Say "1) WSL 2 + $Distro (checking for a WSL update first)"
wsl.exe --update
$have = (wsl.exe -l -q) -replace "`0", "" | Where-Object { $_.Trim() -eq $Distro }
if (-not $have) {
  wsl.exe --install -d $Distro --no-launch
  if ($LASTEXITCODE) { Die "wsl --install failed. If it asked for a restart: restart Windows, then run this again." }
  & wsl.exe -d $Distro -u root -- true 2>$null
  if ($LASTEXITCODE) { Die "WSL was just enabled: restart Windows, then run this again." }
}
# Use the distro's existing user (the one it logs in as); a new distro gets one named after
# the Windows user. sudo without a password: it's this PC's own VM.
Wsl-Root "command -v sudo >/dev/null || (apt-get update -qq && apt-get install -y -qq sudo >/dev/null)"
$WslUser = ((& wsl.exe -d $Distro -- id -un) -replace "`0", "").Trim()
if (-not $WslUser -or $WslUser -eq "root") {
  $WslUser = ($env:USERNAME.ToLower() -replace '[^a-z0-9_-]', '')
  Wsl-Root "id -u $WslUser >/dev/null 2>&1 || useradd -m -s /bin/bash -G sudo $WslUser"
}
Ok "WSL user: $WslUser"
Wsl-Root "usermod -aG sudo $WslUser; echo '$WslUser ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/90-hermes; chmod 440 /etc/sudoers.d/90-hermes"
Wsl-Root "cp -n /etc/wsl.conf /etc/wsl.conf.bak-hermes 2>/dev/null; printf '[boot]\nsystemd=true\n[user]\ndefault=$WslUser\n[interop]\nappendWindowsPath=false\n' > /etc/wsl.conf"

$cfg = Join-Path $env:USERPROFILE ".wslconfig"
# NAT, never mirrored: mirrored mode breaks gVisor's systrap platform (see step 1 above).
$want = "[wsl2]`r`nnetworkingMode=nat`r`nmemory=${WslMemoryGB}GB`r`nvmIdleTimeout=-1`r`n"
if (-not (Test-Path $cfg) -or (Get-Content -Raw $cfg) -ne $want) {
  if (Test-Path $cfg) { Copy-Item $cfg "$cfg.bak-$(Get-Date -Format yyyyMMddHHmm)" }
  Set-Content -Path $cfg -Value $want -Encoding ascii -NoNewline
  wsl.exe --shutdown
  Ok ".wslconfig: NAT networking, ${WslMemoryGB} GB (old file kept as .wslconfig.bak-*)"
}
& wsl.exe -d $Distro -- test -d /run/systemd/system
if ($LASTEXITCODE) { wsl.exe --shutdown; Start-Sleep 3 }

# ------------------------------------------------------------------ 2) Ollama on Windows
Say "2) Ollama (Windows, GPU; starts before sign-in)"
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
  winget install --id Ollama.Ollama -e --accept-package-agreements --accept-source-agreements
  $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
}
# Listen on the network; flash attention + 8-bit KV cache so qwen3.5:9b at 24k context fits in 8 GB VRAM;
# keep the model loaded for 24 h after its last use (Ollama's default is 5 min, so most chats started cold).
$ollamaEnv = @{ OLLAMA_HOST = "0.0.0.0:11434"; OLLAMA_FLASH_ATTENTION = "1"; OLLAMA_KV_CACHE_TYPE = "q8_0"
                OLLAMA_KEEP_ALIVE = "24h" }
$restartOllama = $false
foreach ($k in $ollamaEnv.Keys) {
  if ([Environment]::GetEnvironmentVariable($k, "User") -ne $ollamaEnv[$k]) {
    [Environment]::SetEnvironmentVariable($k, $ollamaEnv[$k], "User"); $restartOllama = $true
  }
  Set-Item -Path "Env:$k" -Value $ollamaEnv[$k]
}
if ($restartOllama) { Get-Process -Name "ollama*" -ErrorAction SilentlyContinue | Stop-Process -Force }
$ollamaExe = (Get-Command ollama -ErrorAction Stop).Source
$ollamaAction = New-ScheduledTaskAction -Execute $ollamaExe -Argument "serve"
$ollamaTriggers = @(
  (New-ScheduledTaskTrigger -AtStartup),
  (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME)
)
$ollamaPrincipal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited
$ollamaSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 `
  -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "Hermes Ollama" -Action $ollamaAction -Trigger $ollamaTriggers `
  -Settings $ollamaSettings -Principal $ollamaPrincipal -Force | Out-Null
Start-ScheduledTask -TaskName "Hermes Ollama"
$ollamaReady = $false
for ($i = 0; $i -lt 30; $i++) {
  try { Invoke-RestMethod -TimeoutSec 2 "http://127.0.0.1:11434/api/version" | Out-Null; $ollamaReady = $true; break }
  catch { Start-Sleep -Seconds 2 }
}
if (-not $ollamaReady) { Die "Ollama did not answer on 127.0.0.1:11434 after starting the 'Hermes Ollama' task." }
Ok "Ollama starts at Windows boot and user logon (Task Scheduler: 'Hermes Ollama')"
# The agents' models (manifests/01-modelconfig.yaml): Hermes's, and the Coder's (Agent coder; the bot's
# /hermes status switches), and nomic-embed-text (~0.3 GB, runs on CPU) for recall's meaning search in hermes-ssh.
# hermes3-it (ollama\hermes3-it.Modelfile) is only the rollback.
foreach ($m in "qwen3:8b", "qwen3.5:9b", "nomic-embed-text") {
  if (-not ((ollama list) -match "^$([regex]::Escape($m))\s")) { ollama pull $m; if ($LASTEXITCODE) { Die "ollama pull $m failed" } }
}

# ------------------------------------------------------------------ 3) firewall
Say "3) firewall"
Get-NetFirewallRule -DisplayName "Hermes *" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName "Hermes Ollama" -Direction Inbound -Protocol TCP -LocalPort 11434 `
  -RemoteAddress $PiHost, $LanIp, "127.0.0.1", "192.168.49.0/24" -Action Allow | Out-Null
# The A2A port is opened on Windows (relayed to WSL in step 4b), not in WSL's Hyper-V firewall:
# inbound LAN traffic to WSL timed out even with an Allow rule there. Drop that old rule.
Get-NetFirewallHyperVRule -Name "Hermes-A2A" -ErrorAction SilentlyContinue | Remove-NetFirewallHyperVRule
New-NetFirewallRule -DisplayName "Hermes A2A" -Direction Inbound -Protocol TCP -LocalPort 8083 `
  -RemoteAddress $PiHost -Action Allow | Out-Null
# hermes-status: read-only cluster / Argo CD state for the bot's /hermes status (relayed in step 4b)
New-NetFirewallRule -DisplayName "Hermes status" -Direction Inbound -Protocol TCP -LocalPort 8084 `
  -RemoteAddress $PiHost -Action Allow | Out-Null
# Windows treats a new Wi-Fi as Public, which blocks the Pi; this is the home network.
$ifIndex = (Find-NetRoute -RemoteIPAddress $PiHost | Select-Object -First 1).InterfaceIndex
$prof = Get-NetConnectionProfile -InterfaceIndex $ifIndex -ErrorAction SilentlyContinue
if ($prof -and $prof.NetworkCategory -eq "Public") {
  Set-NetConnectionProfile -InterfaceIndex $ifIndex -NetworkCategory Private
  Ok "network '$($prof.Name)' was Public: set to Private (home network, so the Pi can connect)"
}
Ok "11434 from the Pi + WSL/minikube, 8083 and 8084 from the Pi only"

# ------------------------------------------------------------------ 4) Hermes inside WSL
Say "4) Hermes inside WSL (Docker, minikube, kagent, manifests: takes a while the first time)"
$wslRepo = (& wsl.exe -d $Distro -- wslpath -a ($Repo -replace '\\', '/')).Trim()
& wsl.exe -d $Distro -u $WslUser -- env "LAN_IP=$LanIp" "PI_HOST=$PiHost" "PI_USER=$PiUser" `
  "MINIKUBE_CPUS=$MinikubeCpus" "MINIKUBE_MEMORY=$MinikubeMemory" "WSL_A2A_PORT=$WslA2aPort" `
  "WSL_STATUS_PORT=$WslStatusPort" bash "$wslRepo/hermes/wsl/setup.sh"
if ($LASTEXITCODE) { Die "setup inside WSL failed (see above). Fix it and run this again." }

# ------------------------------------------------------------------ 4b) relay 8083 to WSL
Say "4b) relay ${LanIp}:8083 -> Hermes in WSL (127.0.0.1:$WslA2aPort)"
Set-Service iphlpsvc -StartupType Automatic          # the service that runs netsh portproxy
Start-Service iphlpsvc
cmd /c "netsh interface portproxy delete v4tov4 listenaddress=0.0.0.0 listenport=8083 >nul 2>&1"
netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport=8083 connectaddress=127.0.0.1 connectport=$WslA2aPort | Out-Null
if ($LASTEXITCODE) { Die "netsh portproxy failed" }   # takes effect at once while iphlpsvc runs
# and 8084 to hermes-status (cluster / Argo CD state for the bot's /hermes status)
cmd /c "netsh interface portproxy delete v4tov4 listenaddress=0.0.0.0 listenport=8084 >nul 2>&1"
netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport=8084 connectaddress=127.0.0.1 connectport=$WslStatusPort | Out-Null
if ($LASTEXITCODE) { Die "netsh portproxy (8084) failed" }
Start-Sleep 2
$card = "http://127.0.0.1:8083/agents/kagent/hermes/.well-known/agent-card.json"
try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 $card | Out-Null; Ok "Hermes answers on ${LanIp}:8083" }
catch { Write-Host "! Hermes doesn't answer on 8083 yet (the agent may still be starting): $($_.Exception.Message)" -ForegroundColor Yellow }

# ------------------------------------------------------------------ 5) start at Windows boot and user logon
Say "5) start WSL at Windows boot and user logon (Task Scheduler: 'Hermes WSL')"
# WSL stops a distro when no wsl.exe is open in it: the task keeps one open, hidden; systemd in WSL starts the rest.
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "keep-wsl-running.ps1") -Distro $Distro -User $WslUser
if ($LASTEXITCODE) { Die "keep-wsl-running.ps1 couldn't keep WSL running (see above)." }

Write-Host ""
Ok "Install finished. Whether the Hermes agent is Ready is in step 8's lines above."
Write-Host "  - the bot reaches it at http://${LanIp}:8083 (the same address as on Omarchy)"
Write-Host "  - kagent UI: http://localhost:8082"
Write-Host "  - add the deploy key printed above on GitHub, so Argo CD keeps Windows equal to main"
Write-Host "  - keep the PC awake when plugged in: Settings -> System -> Power -> Sleep -> Never"
