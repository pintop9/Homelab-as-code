# Post-merge steps for the PC on Windows, from PRs #99-#143 (Nov 29 - Dec 5 2026).
# Run in PowerShell as Administrator, from the repo folder:
#   powershell -ExecutionPolicy Bypass -File scripts\post-merge\windows.ps1
# Re-runs the Hermes WSL installer (#110 #111 #116 #117 #122 #130 #133: NAT networking, boot task,
# port 8084, Ollama settings, models) and the /pc power installer (#99 #111), then restarts WSL.
# Both installers are safe to re-run. Keep this file ASCII-only (Windows PowerShell 5.1).
param(
  [string]$PiHost = "192.168.1.3",
  [string]$PiUser = "admin",
  [switch]$NoWslRestart
)
$ErrorActionPreference = "Stop"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  Write-Host "Run this in PowerShell as Administrator." -ForegroundColor Red
  exit 1
}

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $repo

Write-Host "== Hermes WSL installer" -ForegroundColor Cyan
& powershell -ExecutionPolicy Bypass -File (Join-Path $repo "hermes\wsl\install.ps1") -PiHost $PiHost -PiUser $PiUser
if ($LASTEXITCODE -ne 0) { Write-Host "hermes\wsl\install.ps1 failed (exit $LASTEXITCODE). Stopping." -ForegroundColor Red; exit 1 }

Write-Host "== /pc power control" -ForegroundColor Cyan
& powershell -ExecutionPolicy Bypass -File (Join-Path $repo "pc\install-windows.ps1") -PiHost $PiHost -PiUser $PiUser
if ($LASTEXITCODE -ne 0) { Write-Host "pc\install-windows.ps1 failed (exit $LASTEXITCODE). Stopping." -ForegroundColor Red; exit 1 }

Write-Host "== Ollama models" -ForegroundColor Cyan
if (Get-Command ollama -ErrorAction SilentlyContinue) {
  $have = (& ollama list) -join "`n"
  foreach ($m in @("qwen3:8b", "qwen3.5:9b", "nomic-embed-text")) {
    if ($have -match [regex]::Escape($m)) { Write-Host "  OK    $m" } else { Write-Host "  pull  $m"; & ollama pull $m }
  }
} else { Write-Host "  ollama not found on Windows; the installer should have set it up." -ForegroundColor Yellow }

if (-not $NoWslRestart) {
  Write-Host "== Restarting WSL so NAT networking takes effect (#117)" -ForegroundColor Cyan
  & wsl --shutdown
  if ($LASTEXITCODE -ne 0) { Write-Host "wsl --shutdown failed (exit $LASTEXITCODE): NAT networking isn't applied yet. Run it again." -ForegroundColor Red; exit 1 }
  Write-Host "  WSL stopped. The 'Hermes WSL' task starts it again at boot; reboot once to check that (#111)."
}

Write-Host ""
Write-Host "Next: inside WSL, run  bash scripts/post-merge/cluster.sh  (Hermes cluster checks)."
