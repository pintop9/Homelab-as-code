function Get-LinuxFirmwareEntryId {
  [CmdletBinding()]
  param(
    [Parameter(Mandatory = $true)][string]$FirmwareOutput,
    [string]$ConfiguredId
  )

  $blocks = $FirmwareOutput -split "`r?`n\s*`r?`n"
  $entries = @()
  foreach ($block in $blocks) {
    if ($block -match '\{fwbootmgr\}') { continue }
    $guid = [regex]::Match($block, '\{[0-9a-fA-F-]{36}\}')
    if (-not $guid.Success) { continue }
    $entries += [pscustomobject]@{ Id = $guid.Value; Text = $block }
  }

  if ($ConfiguredId) {
    if ($ConfiguredId -notmatch '^\{?[0-9a-fA-F-]{36}\}?$') {
      throw "configured Linux boot entry ID is not a GUID: $ConfiguredId"
    }
    $id = if ($ConfiguredId.StartsWith('{')) { $ConfiguredId } else { "{$ConfiguredId}" }
    $entry = $entries | Where-Object { $_.Id -eq $id } | Select-Object -First 1
    if (-not $entry) {
      throw "configured Linux boot entry $id is missing from the firmware list"
    }
    if ($entry.Text -match '(?i)(systemd-bootx64|limine_x64|shimx64|grubx64)\.efi') { return $id }
    if ($entry.Text -notmatch '(?i)\\EFI\\(systemd|limine|linux)[^\\]*\\(systemd-bootx64|limine_x64|shimx64|grubx64)\.efi' -and
        $entry.Text -notmatch '(?i)Omarchy|Limine|Linux Boot Manager|systemd-boot') {
      throw "configured firmware entry $id is not recognized as a Linux loader"
    }
    return $id
  }

  # Prefer the EFI loader path, which is independent of the Windows display language.
  # Descriptions are a fallback for firmware that omits its EFI path.
  $candidates = @($entries | Where-Object {
    $_.Text -match '(?i)(systemd-bootx64|limine_x64|shimx64|grubx64)\.efi' -or
    $_.Text -match '(?i)\\EFI\\(systemd|limine|linux)[^\\]*\\(systemd-bootx64|limine_x64|shimx64|grubx64)\.efi' -or
    $_.Text -match '(?i)Omarchy|Limine|Linux Boot Manager|systemd-boot'
  })
  if ($candidates.Count -eq 0) {
    throw "no Linux firmware entry was recognized; pass -LinuxBootEntryId with its identifier from bcdedit /enum firmware"
  }
  if ($candidates.Count -gt 1) {
    $ids = ($candidates | ForEach-Object { $_.Id }) -join ', '
    throw "multiple Linux firmware entries matched ($ids); pass -LinuxBootEntryId to choose one"
  }
  return $candidates[0].Id
}
