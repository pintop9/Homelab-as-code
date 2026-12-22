$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$files = Get-ChildItem -Path (Join-Path $root 'pc') -Recurse -Filter '*.ps1'
$files += Get-Item (Join-Path $root 'hermes\wsl\install.ps1')
foreach ($file in $files) {
  $errors = $null
  [void][System.Management.Automation.Language.Parser]::ParseFile($file.FullName, [ref]$null, [ref]$errors)
  if ($errors) {
    $errors | ForEach-Object { Write-Host "$($file.FullName):$($_.Extent.StartLineNumber) $($_.Message)" }
    exit 1
  }
}
Write-Host 'Changed PowerShell scripts parse successfully.'
