# Publish the latest A-share brief HTML from Desktop to GitHub Pages.
# - cleans local-preview links
# - archives to archive/YYYY-MM-DD.html
# - updates index.html (always the latest issue)
# - rebuilds dates.json for the calendar widget
# - commits + pushes (falls back to the GitHub REST API when git transport is blocked)
# - verifies the live site
[CmdletBinding()]
param(
  [string]$SourceFile = '',
  [string]$RepoDir = 'C:\Users\15871\WorkBuddy\2026-12-12-07-12-20\a-share-brief',
  [string]$DesktopDir = [Environment]::GetFolderPath('Desktop'),
  [string]$TokenFile = (Join-Path $env:USERPROFILE '.config\a-share-brief\token'),
  [string]$RepoSlug = 'ChuboHuang/a-share-brief',
  [string]$SiteUrl = 'https://chubohuang.github.io/a-share-brief/',
  [switch]$NoPush
)

$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)

function Fail([string]$msg) { Write-Output ('RESULT: FAIL ' + $msg); exit 1 }

function Add-Calendar([string]$text, [string]$prefix) {
  $tag = '<script src="' + $prefix + 'assets/calendar.js" defer></script>'
  $i = $text.LastIndexOf('</body>', [System.StringComparison]::OrdinalIgnoreCase)
  if ($i -ge 0) { return $text.Substring(0, $i) + $tag + "`n" + $text.Substring($i) }
  return $text + "`n" + $tag
}

function Get-ContentSha([byte[]]$bytes) {
  $sha1 = [System.Security.Cryptography.SHA1]::Create()
  try {
    $header = [System.Text.Encoding]::ASCII.GetBytes('blob ' + $bytes.Length + [char]0)
    $all = New-Object 'byte[]' ($header.Length + $bytes.Length)
    [Array]::Copy($header, 0, $all, 0, $header.Length)
    [Array]::Copy($bytes, 0, $all, $header.Length, $bytes.Length)
    $hash = $sha1.ComputeHash($all)
    return (($hash | ForEach-Object { $_.ToString('x2') }) -join '')
  } finally { $sha1.Dispose() }
}

function Publish-ViaApi {
  param([string]$RepoDir, [string]$Slug, [string]$Token, [string]$Message)

  $h = @{ Authorization = ('Bearer ' + $Token); 'User-Agent' = 'a-share-brief-publisher'; Accept = 'application/vnd.github+json' }
  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
  $api = 'https://api.github.com/repos/' + $Slug

  $ref = Invoke-RestMethod -Uri ($api + '/git/ref/heads/main') -Headers $h -UseBasicParsing -ErrorAction Stop
  $baseSha = [string]$ref.object.sha
  $baseCommit = Invoke-RestMethod -Uri ($api + '/git/commits/' + $baseSha) -Headers $h -UseBasicParsing -ErrorAction Stop
  $remoteTree = Invoke-RestMethod -Uri ($api + '/git/trees/' + $baseCommit.tree.sha + '?recursive=1') -Headers $h -UseBasicParsing -ErrorAction Stop
  $remote = @{}
  foreach ($t in $remoteTree.tree) { if ($t.type -eq 'blob') { $remote[[string]$t.path] = [string]$t.sha } }

  $rels = New-Object System.Collections.Generic.List[string]
  foreach ($x in @('index.html', 'dates.json', 'assets/calendar.js', 'tools/publish.ps1', '.nojekyll')) { $rels.Add($x) }
  $archDir = Join-Path $RepoDir 'archive'
  if (Test-Path -LiteralPath $archDir) {
    foreach ($f in (Get-ChildItem -LiteralPath $archDir -Filter '*.html' -File)) { $rels.Add('archive/' + $f.Name) }
  }

  $entries = @()
  foreach ($rel in $rels) {
    $full = Join-Path $RepoDir ($rel -replace '/', '\')
    if (-not (Test-Path -LiteralPath $full)) { continue }
    $bytes = [System.IO.File]::ReadAllBytes($full)
    if ($remote.ContainsKey($rel) -and $remote[$rel] -eq (Get-ContentSha $bytes)) { continue }
    $txt = [System.Text.Encoding]::UTF8.GetString($bytes)
    if ($txt.Length -gt 0 -and [int]$txt[0] -eq 0xFEFF) { $txt = $txt.Substring(1) }
    $entries += @{ path = $rel; mode = '100644'; type = 'blob'; content = $txt }
  }
  if ($entries.Count -eq 0) { return @{ status = 'NO_CHANGE'; sha = $baseSha } }

  $treeJson = @{ base_tree = [string]$baseCommit.tree.sha; tree = $entries } | ConvertTo-Json -Depth 6 -Compress
  $treeRes = Invoke-RestMethod -Uri ($api + '/git/trees') -Method Post -Headers $h -Body ($utf8.GetBytes($treeJson)) -ContentType 'application/json; charset=utf-8' -UseBasicParsing -ErrorAction Stop
  $newTreeSha = [string]$treeRes.sha
  if ($newTreeSha -eq [string]$baseCommit.tree.sha) { return @{ status = 'NO_CHANGE'; sha = $baseSha } }

  $commitJson = @{ message = $Message; tree = $newTreeSha; parents = @($baseSha) } | ConvertTo-Json -Depth 4 -Compress
  $commitRes = Invoke-RestMethod -Uri ($api + '/git/commits') -Method Post -Headers $h -Body ($utf8.GetBytes($commitJson)) -ContentType 'application/json; charset=utf-8' -UseBasicParsing -ErrorAction Stop

  $refJson = @{ sha = [string]$commitRes.sha; force = $false } | ConvertTo-Json -Compress
  $null = Invoke-RestMethod -Uri ($api + '/git/refs/heads/main') -Method Patch -Headers $h -Body ($utf8.GetBytes($refJson)) -ContentType 'application/json; charset=utf-8' -UseBasicParsing -ErrorAction Stop

  return @{ status = 'PUBLISHED'; sha = [string]$commitRes.sha }
}

try {
  if (-not (Test-Path -LiteralPath $RepoDir)) { Fail ('repo dir not found: ' + $RepoDir) }

  # 1. locate source html on Desktop
  if (-not $SourceFile) {
    $cands = @(Get-ChildItem -LiteralPath $DesktopDir -Filter '*.html' -File -ErrorAction SilentlyContinue | Where-Object { $_.Name -like '*简报*' })
    if ($cands.Count -eq 0) { Fail 'no brief html found on Desktop' }
    $SourceFile = ($cands | Sort-Object LastWriteTime -Descending | Select-Object -First 1).FullName
  }
  if (-not (Test-Path -LiteralPath $SourceFile)) { Fail ('source file missing: ' + $SourceFile) }
  $name = [System.IO.Path]::GetFileName($SourceFile)

  # 2. resolve issue date from file name, fallback to mtime
  $m = [regex]::Match($name, '(\d{4})\D+(\d{1,2})\D+(\d{1,2})')
  if ($m.Success) {
    $date = '{0}-{1:d2}-{2:d2}' -f $m.Groups[1].Value, [int]$m.Groups[2].Value, [int]$m.Groups[3].Value
  } else {
    $date = (Get-Item -LiteralPath $SourceFile).LastWriteTime.ToString('yyyy-MM-dd')
  }
  $dt = [datetime]::MinValue
  if (-not [datetime]::TryParseExact($date, 'yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::None, [ref]$dt)) {
    Fail ('cannot resolve issue date from ' + $name)
  }

  # 3. clean html
  $html = [System.IO.File]::ReadAllText($SourceFile, [System.Text.Encoding]::UTF8)
  if ($html.Length -gt 0 -and [int]$html[0] -eq 0xFEFF) { $html = $html.Substring(1) }
  $html = [regex]::Replace($html, 'https?://127\.0\.0\.1:\d+/[^"''\s>]*\.html#', '#')
  $html = [regex]::Replace($html, '(?s)<!--\s*saved from url=.*?-->\s*', '')
  $html = [regex]::Replace($html, '<script[^>]*assets/calendar\.js[^>]*>\s*</script>\s*', '')
  if ($html -match '127\.0\.0\.1') { Write-Output 'WARN: 127.0.0.1 still present in cleaned html' }
  $titleMatch = [regex]::Match($html, '(?is)<title>(.*?)</title>')
  $title = if ($titleMatch.Success) { $titleMatch.Groups[1].Value.Trim() } else { '' }

  # 4. write archive + index (different relative script prefix)
  $archiveDir = Join-Path $RepoDir 'archive'
  $assetsDir  = Join-Path $RepoDir 'assets'
  New-Item -ItemType Directory -Path $archiveDir -Force | Out-Null
  New-Item -ItemType Directory -Path $assetsDir -Force | Out-Null
  [System.IO.File]::WriteAllText((Join-Path $archiveDir ($date + '.html')), (Add-Calendar $html '../'), $utf8)
  [System.IO.File]::WriteAllText((Join-Path $RepoDir 'index.html'), (Add-Calendar $html ''), $utf8)
  if (-not (Test-Path -LiteralPath (Join-Path $RepoDir '.nojekyll'))) {
    [System.IO.File]::WriteAllText((Join-Path $RepoDir '.nojekyll'), '', $utf8)
  }

  # 5. rebuild dates.json from archive folder
  $dates = @()
  foreach ($f in (Get-ChildItem -LiteralPath $archiveDir -Filter '*.html' -File)) {
    if ($f.BaseName -match '^\d{4}-\d{2}-\d{2}$') { $dates += $f.BaseName }
  }
  $dates = @($dates | Sort-Object -Unique)
  $json = '[' + (($dates | ForEach-Object { '"' + $_ + '"' }) -join ',') + ']'
  [System.IO.File]::WriteAllText((Join-Path $RepoDir 'dates.json'), $json, $utf8)

  # 6. git commit (+ push, with REST API fallback)
  $ErrorActionPreference = 'Continue'
  $env:GIT_TERMINAL_PROMPT = '0'
  $sha = ''
  $pushed = $false
  $pushErr = ''
  $apiUsed = $false

  Push-Location -LiteralPath $RepoDir
  try {
    & git add -A 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail 'git add failed' }
    $st = & git status --porcelain
    if ($st) {
      & git -c user.name='ChuboHuang' -c user.email='1587131068@qq.com' commit -m ('Publish brief ' + $date) 2>&1 | Out-Null
      if ($LASTEXITCODE -ne 0) { Fail 'git commit failed' }
    }
    $sha = ((& git rev-parse --short HEAD) + '').Trim()

    $ahead = 0
    $cnt = (& git rev-list --count refs/remotes/origin/main..HEAD 2>$null)
    if ($LASTEXITCODE -eq 0 -and $cnt) { $ahead = [int]$cnt } elseif ($st) { $ahead = 1 }

    if (-not $NoPush -and ($ahead -gt 0 -or $st)) {
      if (-not (Test-Path -LiteralPath $TokenFile)) { Fail ('token file not found: ' + $TokenFile) }
      $token = ([System.IO.File]::ReadAllText($TokenFile)).Trim()
      $b64 = [Convert]::ToBase64String([System.Text.Encoding]::ASCII.GetBytes('x-access-token:' + $token))
      $out = (& git -c ('http.extraheader=Authorization: Basic ' + $b64) push origin main 2>&1 | Out-String)
      if ($LASTEXITCODE -eq 0) {
        $pushed = $true
      } else {
        $pushErr = ($out -replace [regex]::Escape($b64), '<hidden>').Trim()
      }
    } elseif (-not $NoPush) {
      Write-Output ('RESULT: NO_CHANGE date=' + $date + ' (nothing to publish)')
      exit 0
    }
  } finally { Pop-Location }

  if ($NoPush) {
    Write-Output ('RESULT: DRYRUN date=' + $date + ' commit=' + $sha + ' title=' + $title)
    exit 0
  }

  if (-not $pushed) {
    $token = ([System.IO.File]::ReadAllText($TokenFile)).Trim()
    try {
      $res = Publish-ViaApi -RepoDir $RepoDir -Slug $RepoSlug -Token $token -Message ('Publish brief ' + $date + ' (api)')
    } catch {
      Fail ('git push failed (' + $pushErr + ') and API fallback failed (' + $_.Exception.Message + ')')
    }
    if ($res.status -eq 'NO_CHANGE') {
      Write-Output ('RESULT: NO_CHANGE date=' + $date + ' (remote already up to date)')
      exit 0
    }
    $sha = ([string]$res.sha).Substring(0, 7)
    $apiUsed = $true
    Push-Location -LiteralPath $RepoDir
    try {
      & git fetch origin main 2>&1 | Out-Null
      if ($LASTEXITCODE -eq 0) { & git reset --soft FETCH_HEAD 2>&1 | Out-Null }
    } finally { Pop-Location }
  }

  # 7. verify live site (Pages build takes a while)
  $ok = $false
  $detail = 'timeout'
  for ($i = 0; $i -lt 9; $i++) {
    Start-Sleep -Seconds 20
    $ts = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    try {
      $r1 = Invoke-WebRequest -Uri ($SiteUrl + '?v=' + $ts) -UseBasicParsing -ErrorAction Stop
      $r2 = Invoke-WebRequest -Uri ($SiteUrl + 'archive/' + $date + '.html?v=' + $ts) -UseBasicParsing -ErrorAction Stop
      $r3 = Invoke-WebRequest -Uri ($SiteUrl + 'dates.json?v=' + $ts) -UseBasicParsing -ErrorAction Stop
      $c1 = ($r1.StatusCode -eq 200 -and $r1.Content -match 'assets/calendar\.js' -and ($title -eq '' -or $r1.Content.Contains($title)))
      $c2 = ($r2.StatusCode -eq 200 -and $r2.Content -match 'calendar\.js')
      $c3 = ($r3.Content -match [regex]::Escape($date))
      if ($c1 -and $c2 -and $c3) { $ok = $true; break }
      $detail = "index=$c1 archive=$c2 dates=$c3"
    } catch {
      $detail = $_.Exception.Message
    }
  }
  $via = if ($apiUsed) { 'api' } else { 'git' }
  if (-not $ok) {
    Write-Output ('RESULT: PUSHED_BUT_UNVERIFIED date=' + $date + ' commit=' + $sha + ' via=' + $via + ' detail=' + $detail + ' url=' + $SiteUrl)
    exit 2
  }
  Write-Output ('RESULT: PUBLISHED date=' + $date + ' commit=' + $sha + ' via=' + $via + ' title=' + $title + ' url=' + $SiteUrl + ' archive=' + $SiteUrl + 'archive/' + $date + '.html')
  exit 0
} catch {
  Write-Output ('RESULT: FAIL ' + $_.Exception.Message)
  exit 1
}
