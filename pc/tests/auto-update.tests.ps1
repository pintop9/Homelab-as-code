# Tests for pc\auto-update.ps1: a Windows copy of the repo follows GitHub's main by fast-forward only,
# never loses a local edit or commit, leaves other branches alone and says once when it can't update.
# Each check builds a throwaway "GitHub" (a bare repo) and a "PC" clone holding the real auto-update.ps1,
# then runs it in a new PowerShell like the task does. Pure git + PowerShell: runs on Windows PowerShell 5.1
# and on PowerShell 7 on Linux (the PC's CI runners).
$ErrorActionPreference = 'Stop'
$Script = Join-Path $PSScriptRoot '..\auto-update.ps1'
$Shell = (Get-Process -Id $PID).Path

function Assert-True([bool]$Cond, [string]$Name, [string]$Detail = '') {
  if (-not $Cond) { throw "$Name failed. $Detail" }
  Write-Host "ok $Name"
}

$Tmp = Join-Path ([IO.Path]::GetTempPath()) ("pcau-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $Tmp | Out-Null
$env:GIT_AUTHOR_NAME = 't'; $env:GIT_AUTHOR_EMAIL = 't@t'
$env:GIT_COMMITTER_NAME = 't'; $env:GIT_COMMITTER_EMAIL = 't@t'
$env:GIT_CONFIG_NOSYSTEM = '1'
$emptyCfg = Join-Path $Tmp 'gitconfig'; Set-Content -Path $emptyCfg -Value ''
$env:GIT_CONFIG_GLOBAL = $emptyCfg
$env:PC_AUTO_UPDATE_CONF = Join-Path $Tmp 'conf'
$env:PC_AUTO_UPDATE_STATE = Join-Path $Tmp 'state'
$env:PC_AUTO_UPDATE_NOTIFY_FILE = Join-Path $Tmp 'notes'
New-Item -ItemType Directory -Path $env:PC_AUTO_UPDATE_CONF | Out-Null

function G([string]$Dir) {   # git in $Dir; throws on failure
  $ErrorActionPreference = 'Continue'
  $out = & git -C $Dir @args 2>&1 | ForEach-Object { "$_" }
  if ($LASTEXITCODE -ne 0) { throw "git $args in $Dir failed: $out" }
  ($out -join "`n").Trim()
}

function New-Remote([string]$Name, [hashtable]$Files) {   # returns @{ Origin; Pc; Dev }
  $origin = Join-Path $Tmp "$Name.git"; $seed = Join-Path $Tmp "seed-$Name"
  G $Tmp init -q --bare -b main $origin | Out-Null
  G $Tmp init -q -b main $seed | Out-Null
  foreach ($k in $Files.Keys) {
    $p = Join-Path $seed $k
    New-Item -ItemType Directory -Force -Path (Split-Path $p) | Out-Null
    Set-Content -Path $p -Value $Files[$k] -NoNewline
  }
  G $seed add -A | Out-Null
  G $seed commit -qm first | Out-Null
  G $seed push -q $origin main | Out-Null
  $pc = Join-Path $Tmp "pc-$Name"; $dev = Join-Path $Tmp "dev-$Name"
  G $Tmp clone -q $origin $pc | Out-Null
  G $Tmp clone -q $origin $dev | Out-Null
  @{ Origin = $origin; Pc = $pc; Dev = $dev }
}

function Push-Change($R, [string]$Rel, [string]$Text) {   # a merge on "GitHub"; returns the new commit
  G $R.Dev pull -q | Out-Null
  Set-Content -Path (Join-Path $R.Dev $Rel) -Value $Text -NoNewline
  G $R.Dev add -A | Out-Null
  G $R.Dev commit -qm "change $Rel" | Out-Null
  G $R.Dev push -q | Out-Null
  G $R.Dev rev-parse HEAD
}

function Invoke-Update($R) {   # runs the PC copy of auto-update.ps1; returns @{ Code; Text }
  $ErrorActionPreference = 'Continue'
  $s = Join-Path $R.Pc 'pc\auto-update.ps1'
  $out = & $Shell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $s 2>&1 | ForEach-Object { "$_" }
  @{ Code = $LASTEXITCODE; Text = ($out -join "`n") }
}
function Get-Notes { $f = $env:PC_AUTO_UPDATE_NOTIFY_FILE; if (Test-Path $f) { @(Get-Content $f) } else { @() } }

try {
  $code = Get-Content -Raw $Script
  $R = New-Remote 'homelab-as-code' @{ 'pc/auto-update.ps1' = $code; 'README.md' = "v1`n" }

  # 1. nothing new
  $res = Invoke-Update $R
  Assert-True ($res.Code -eq 0 -and $res.Text -match 'OK .*up to date') 'up to date' $res.Text

  # 2. a merge on GitHub: fast-forwarded
  $new = Push-Change $R 'README.md' "v2`n"
  $res = Invoke-Update $R
  Assert-True ($res.Code -eq 0 -and $res.Text -match 'updated .* -> ') 'fast-forward reported' $res.Text
  Assert-True ((G $R.Pc rev-parse HEAD) -eq $new) 'fast-forward done'
  Assert-True ((Get-Content -Raw (Join-Path $R.Pc 'README.md')) -eq "v2`n") 'new file content'

  # 3. a local edit blocks the update, is kept, and is reported once
  Set-Content -Path (Join-Path $R.Pc 'README.md') -Value "mine`n" -NoNewline
  $new = Push-Change $R 'other.txt' "x`n"
  $res = Invoke-Update $R
  Assert-True ($res.Code -eq 1 -and $res.Text -match 'FAIL .*local edits') 'local edit blocks' $res.Text
  Assert-True ((Get-Content -Raw (Join-Path $R.Pc 'README.md')) -eq "mine`n") 'local edit kept'
  Assert-True ((G $R.Pc rev-parse HEAD) -ne $new) 'not moved with a local edit'
  $res = Invoke-Update $R
  $n = @(Get-Notes | Where-Object { $_ -match 'failed for' }).Count
  Assert-True ($n -eq 1) 'failure sent once' "sent $n times"

  # 4. edit gone: updates again and says it works again
  G $R.Pc checkout -q -- README.md | Out-Null
  $res = Invoke-Update $R
  Assert-True ($res.Code -eq 0 -and (G $R.Pc rev-parse HEAD) -eq $new) 'updates after the edit is gone' $res.Text
  Assert-True (@(Get-Notes | Where-Object { $_ -match 'works again' }).Count -eq 1) 'works-again note'

  # 5. a local commit GitHub doesn't have: left alone
  Set-Content -Path (Join-Path $R.Pc 'local.txt') -Value "l`n" -NoNewline
  G $R.Pc add -A | Out-Null; G $R.Pc commit -qm local | Out-Null
  $mine = G $R.Pc rev-parse HEAD
  $res = Invoke-Update $R
  Assert-True ($res.Code -eq 0 -and $res.Text -match 'SKIP .*local commits' -and (G $R.Pc rev-parse HEAD) -eq $mine) 'local commit kept' $res.Text

  # 6. gone different ways: refused, nothing rewritten
  Push-Change $R 'other.txt' "y`n" | Out-Null
  $res = Invoke-Update $R
  Assert-True ($res.Code -eq 1 -and $res.Text -match 'FAIL .*different ways' -and (G $R.Pc rev-parse HEAD) -eq $mine) 'diverged refused' $res.Text
  G $R.Pc reset -q --hard origin/main | Out-Null   # (the test's own clean-up, not the script's)

  # 7. on another branch: left alone
  G $R.Pc checkout -q -b work | Out-Null
  $head = G $R.Pc rev-parse HEAD
  Push-Change $R 'other.txt' "z`n" | Out-Null
  $res = Invoke-Update $R
  Assert-True ($res.Code -eq 0 -and $res.Text -match 'SKIP .*tracks nothing' -and (G $R.Pc rev-parse HEAD) -eq $head) 'other branch left alone' $res.Text
  G $R.Pc checkout -q main | Out-Null

  # 8. an extra repo from the list is updated too
  $X = New-Remote 'other' @{ 'a.txt' = "1`n" }
  Set-Content -Path (Join-Path $env:PC_AUTO_UPDATE_CONF 'repos') -Value "# extra`n$($X.Pc)"
  $xnew = Push-Change $X 'a.txt' "2`n"
  $res = Invoke-Update $R
  Assert-True ($res.Code -eq 0 -and (G $X.Pc rev-parse HEAD) -eq $xnew) 'extra repo updated' $res.Text

  # 9. a missing folder in the list fails without stopping the others
  Add-Content -Path (Join-Path $env:PC_AUTO_UPDATE_CONF 'repos') -Value (Join-Path $Tmp 'gone')
  $xnew = Push-Change $X 'a.txt' "3`n"
  $res = Invoke-Update $R
  Assert-True ($res.Code -eq 1 -and $res.Text -match 'FAIL .*not a git repo' -and (G $X.Pc rev-parse HEAD) -eq $xnew) 'missing folder reported, others still updated' $res.Text

  # 10. a repo in a folder with a non-ASCII name (a German user name, say), listed with a trailing
  #     backslash on Windows, is still found and updated
  $H = New-Remote ('heb-' + [string][char]0x05D0 + [char]0x05D1) @{ 'a.txt' = "1`n" }
  Set-Content -Path (Join-Path $env:PC_AUTO_UPDATE_CONF 'repos') -Value ($H.Pc + [IO.Path]::DirectorySeparatorChar) -Encoding UTF8
  $hnew = Push-Change $H 'a.txt' "2`n"
  $res = Invoke-Update $R
  Assert-True ($res.Code -eq 0 -and (G $H.Pc rev-parse HEAD) -eq $hnew) 'non-ASCII folder updated' $res.Text

  # 11. the installer's -Drop finds what -Add saved, also with a trailing slash, and says when nothing matched
  $inst = Join-Path $PSScriptRoot '..\install-auto-update.ps1'
  function Invoke-Installer {
    $ErrorActionPreference = 'Continue'
    $out = & $Shell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $inst @args 2>&1 | ForEach-Object { "$_" }
    @{ Code = $LASTEXITCODE; Text = ($out -join "`n") }
  }
  Set-Content -Path (Join-Path $env:PC_AUTO_UPDATE_CONF 'repos') -Value '# none'
  $res = Invoke-Installer -Add $X.Pc
  Assert-True ($res.Code -eq 0 -and @(Get-Content (Join-Path $env:PC_AUTO_UPDATE_CONF 'repos')).Count -eq 2) 'installer -Add saves the repo' $res.Text
  $res = Invoke-Installer -Drop ($X.Pc + [IO.Path]::DirectorySeparatorChar)
  $left = @(Get-Content (Join-Path $env:PC_AUTO_UPDATE_CONF 'repos') | Where-Object { $_ -and $_ -notmatch '^\s*#' })
  Assert-True ($res.Code -eq 0 -and $left.Count -eq 0) 'installer -Drop with a trailing slash removes it' $res.Text
  $res = Invoke-Installer -Drop $X.Pc
  Assert-True ($res.Code -eq 1 -and $res.Text -match "isn't in the list") 'installer -Drop says when nothing matched' $res.Text

  Write-Host 'Auto-update checks passed.'
  $global:LASTEXITCODE = 0   # the last check ran a command that fails on purpose; the step exits with its code
} finally {
  Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $Tmp
}
