$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\firmware.ps1')

function Assert-Equal([string]$Expected, [string]$Actual, [string]$Name) {
  if ($Expected -ne $Actual) { throw "$Name`: expected $Expected, got $Actual" }
}

function Assert-Throws([scriptblock]$Action, [string]$Contains, [string]$Name) {
  try { & $Action; throw "$Name`: expected an error" }
  catch {
    if ($_.Exception.Message -notlike "*$Contains*") { throw "$Name`: wrong error: $($_.Exception.Message)" }
  }
}

$manager = @'
Windows Boot Manager
--------------------
identifier              {fwbootmgr}
displayorder            {11111111-1111-1111-1111-111111111111}
'@
$pop = @'
Firmware Application (101fffff)
------------------------------
identifier              {11111111-1111-1111-1111-111111111111}
description             Pop!_OS
device                  partition=\\Device\\HarddiskVolume4
path                    \\EFI\\systemd\\systemd-bootx64.efi
'@
$windows = @'
Firmware Application (101fffff)
------------------------------
identifier              {22222222-2222-2222-2222-222222222222}
description             Windows Boot Manager
path                    \\EFI\\Microsoft\\Boot\\bootmgfw.efi
'@
$output = "$manager`r`n`r`n$pop`r`n`r`n$windows"

Assert-Equal '{11111111-1111-1111-1111-111111111111}' (Get-LinuxFirmwareEntryId $output) 'Pop!_OS entry'
Assert-Equal '{11111111-1111-1111-1111-111111111111}' (Get-LinuxFirmwareEntryId "$manager`r`n`r`n$pop`r`n`r`n$windows" -ConfiguredId '{11111111-1111-1111-1111-111111111111}') 'configured entry'

$localized = $pop -replace 'description             Pop!_OS', 'description             Sistema operativo'
Assert-Equal '{11111111-1111-1111-1111-111111111111}' (Get-LinuxFirmwareEntryId "$manager`r`n`r`n$localized") 'EFI path fallback'

$secondLinux = $pop -replace '11111111', '33333333'
Assert-Throws { Get-LinuxFirmwareEntryId "$manager`r`n`r`n$pop`r`n`r`n$secondLinux" } 'multiple Linux firmware entries' 'ambiguous entries'
Assert-Throws { Get-LinuxFirmwareEntryId "$manager`r`n`r`n$pop" -ConfiguredId '{22222222-2222-2222-2222-222222222222}' } 'is missing from the firmware list' 'stale configured entry'
Assert-Throws { Get-LinuxFirmwareEntryId "$manager`r`n`r`n$windows" -ConfiguredId '{22222222-2222-2222-2222-222222222222}' } 'not recognized as a Linux loader' 'configured Windows entry'

Write-Host 'Firmware entry checks passed.'
