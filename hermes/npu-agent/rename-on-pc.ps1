<#
.SYNOPSIS
  Move a PC installed as the "backup Hermes" (install.ps1 -Backup) to the NPU agent names.

.DESCRIPTION
  powershell -ExecutionPolicy Bypass -File hermes\npu-agent\rename-on-pc.ps1

  Windows:
    - tasks "Hermes backup OVMS" / "Hermes backup WSL" -> "NPU agent OVMS" / "NPU agent WSL"
      (the new ones are registered and started before the old ones are removed, so WSL keeps running)
    - the launcher copy in <NpuRoot>\run\start-ovms.ps1 is refreshed (its log is now ovms-npu-agent.log)
    - firewall rule "Hermes backup OVMS (WSL)" -> "NPU agent OVMS (WSL)" (admin; otherwise the command
      is printed and the old rule keeps working meanwhile)
    - firewall rule "NPU agent OVMS (Pi)": the refreshed launcher listens on every address, and this
      rule lets the Pi (-PiHost) in for the bot's daily backup check, like install.ps1 -NpuAgent
  WSL (rename-on-pc.sh): relay unit hermes-ovms-relay -> npu-ovms-relay, and in kagent the Agent
  hermes -> npu-agent (AgentTemplate/ConfigMap hermes-backup* -> npu-agent*), kagent controller untouched.

  Safe to re-run: every step checks what is already there. Changes nothing on the Pi.
#>
[CmdletBinding()]
param(
  [string]$Distro = "Debian",
  [string]$NpuRoot = (Join-Path $env:USERPROFILE "hermes-npu"),
  [string]$PiHost = "192.168.1.3"   # same default as hermes/wsl/install.ps1
)
$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
function Say($m) { Write-Host "> $m" -ForegroundColor Cyan }
function Ok($m)  { Write-Host "OK $m" -ForegroundColor Green }
function Die($m) { Write-Host "X $m" -ForegroundColor Red; exit 1 }
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
  [Security.Principal.WindowsBuiltInRole]::Administrator)

$ovmsExe = Join-Path $NpuRoot "ovms\ovms.exe"
if (-not (Test-Path $ovmsExe)) { Die "No OVMS under $NpuRoot (is this the NPU agent's PC?)" }
$WslUser = ((& wsl.exe -d $Distro -- id -un) -replace "`0", "").Trim()
if (-not $WslUser -or $WslUser -eq "root") { Die "WSL distro $Distro has no default user (install.ps1 -NpuAgent sets one)" }

# ------------------------------------------------------------------ 1) tasks (same definitions as install.ps1)
Say "1) Task Scheduler: 'NPU agent OVMS' and 'NPU agent WSL'"
New-Item -ItemType Directory -Force (Join-Path $NpuRoot "run") | Out-Null
$launcher = Join-Path $NpuRoot "run\start-ovms.ps1"
Copy-Item (Join-Path $PSScriptRoot "ovms\start-ovms.ps1") $launcher -Force
$me = "$env:USERDOMAIN\$env:USERNAME"
$userPrincipal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
$userSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 `
  -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$ovmsAction = New-ScheduledTaskAction -Execute "conhost.exe" `
  -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$launcher`" -Root `"$NpuRoot`" -Distro $Distro"
$wslAction = New-ScheduledTaskAction -Execute "conhost.exe" `
  -Argument "--headless wsl.exe -d $Distro -u $WslUser -- sh -c `"exec sleep infinity`""
Register-ScheduledTask -TaskName "NPU agent WSL" -Action $wslAction -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $me) `
  -Settings $userSettings -Principal $userPrincipal -Force | Out-Null
Start-ScheduledTask -TaskName "NPU agent WSL"
Register-ScheduledTask -TaskName "NPU agent OVMS" -Action $ovmsAction -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $me) `
  -Settings $userSettings -Principal $userPrincipal -Force | Out-Null

foreach ($old in "Hermes backup OVMS", "Hermes backup WSL") {
  if (Get-ScheduledTask -TaskName $old -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $old -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $old -Confirm:$false
    Ok "removed old task '$old'"
  }
}
# the old task's launcher and its OVMS (only ours: by path and command line), so the new task can bind the port.
# Stop the new task first: Task Scheduler ignores a start while an instance is still running or exiting.
Stop-ScheduledTask -TaskName "NPU agent OVMS" -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
  Where-Object { $_.CommandLine -like "*$launcher*" } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Get-Process ovms -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $ovmsExe } | Stop-Process -Force
Start-ScheduledTask -TaskName "NPU agent OVMS"
Ok "tasks running; OVMS restarts with the compile cache (about 10-30 s until it answers)"

# ------------------------------------------------------------------ 2) firewall rule name
Say "2) firewall rule 'NPU agent OVMS (WSL)'"
$new = Get-NetFirewallRule -DisplayName "NPU agent OVMS (WSL)" -ErrorAction SilentlyContinue
$old = Get-NetFirewallRule -DisplayName "Hermes backup OVMS (WSL)" -ErrorAction SilentlyContinue
$fwNew = "New-NetFirewallRule -DisplayName 'NPU agent OVMS (WSL)' -Direction Inbound -Protocol TCP -LocalPort 8765 " +
         "-Program '$ovmsExe' -InterfaceAlias (Get-NetAdapter -IncludeHidden | Where-Object Name -like 'vEthernet (WSL*').Name -Action Allow"
if ($new -and -not $old) { Ok "rule exists" }
elseif ($new -and $old) {
  if ($isAdmin) { $old | Remove-NetFirewallRule; Ok "old rule removed" }
  else { Write-Host "! In an Administrator PowerShell: Remove-NetFirewallRule -DisplayName 'Hermes backup OVMS (WSL)'" -ForegroundColor Yellow }
}
elseif ($old) {
  $cmd = "Set-NetFirewallRule -DisplayName 'Hermes backup OVMS (WSL)' -NewDisplayName 'NPU agent OVMS (WSL)'"
  if ($isAdmin) { Invoke-Expression $cmd; Ok "rule renamed" }
  else { Write-Host "! Not elevated (the old rule keeps working). In an Administrator PowerShell run once:`n  $cmd" -ForegroundColor Yellow }
}
elseif ($isAdmin) { Invoke-Expression $fwNew | Out-Null; Ok "rule added" }
else { Write-Host "! No rule yet: in an Administrator PowerShell run once:`n  $fwNew" -ForegroundColor Yellow }

# The launcher copied in step 1 makes OVMS listen on every address, so without this rule the Pi's daily
# backup check (scripts/gsbot/backup_check.py) is turned away. Same rule as install.ps1 -NpuAgent step 4.
Say "2b) firewall rule 'NPU agent OVMS (Pi)' ($PiHost)"
$fwPi = "New-NetFirewallRule -DisplayName 'NPU agent OVMS (Pi)' -Direction Inbound -Protocol TCP -LocalPort 8765 " +
        "-Program '$ovmsExe' -RemoteAddress $PiHost -Action Allow"
if (Get-NetFirewallRule -DisplayName "NPU agent OVMS (Pi)" -ErrorAction SilentlyContinue) { Ok "rule exists" }
elseif ($isAdmin) { Invoke-Expression $fwPi | Out-Null; Ok "rule added" }
else { Write-Host "! No rule yet (the Pi's backup check can't reach OVMS): in an Administrator PowerShell run once:`n  $fwPi" -ForegroundColor Yellow }

# ------------------------------------------------------------------ 3) inside WSL
Say "3) WSL: relay unit and the kagent Agent"
$wslRepo = ((& wsl.exe -d $Distro -- wslpath -a ($Repo -replace '\\', '/')) -replace "`0", "").Trim()
& wsl.exe -d $Distro -u $WslUser -- bash "$wslRepo/hermes/npu-agent/rename-on-pc.sh"
if ($LASTEXITCODE) { Die "the WSL part failed (see above); fix it and run this again" }
Ok "NPU agent names in place. Check: bash hermes/npu-agent/shared-db.sh check (in WSL)"
