# Installs rclone (AK-63) for the nightly Google Drive backup. Free, open source (rclone.org).
# Downloads the current Windows amd64 zip from rclone's GitHub releases, checks it against
# rclone's published SHA256SUMS, and unzips it into its own folder: %LOCALAPPDATA%\rclone\.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_rclone.ps1
#
# Re-running is safe: it skips the download when that version is already installed.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$dest = Join-Path $env:LOCALAPPDATA "rclone"
$rel = Invoke-RestMethod "https://api.github.com/repos/rclone/rclone/releases/latest" -Headers @{ "User-Agent" = "rclone-installer" }
$ver = $rel.tag_name                                   # e.g. v1.71.2
$zipName = "rclone-$ver-windows-amd64.zip"
$exe = Join-Path $dest "rclone.exe"
if ((Test-Path $exe) -and ((& $exe version) -match [regex]::Escape("rclone $ver"))) { "rclone $ver already installed at $exe"; exit 0 }

$zipAsset = $rel.assets | Where-Object name -eq $zipName
$sumAsset = $rel.assets | Where-Object name -eq "SHA256SUMS"
if (-not $zipAsset -or -not $sumAsset) { throw "Release $ver has no $zipName or SHA256SUMS" }
$tmp = Join-Path $env:TEMP ("rclone-dl-" + [guid]::NewGuid())
New-Item -ItemType Directory $tmp | Out-Null
try {
    $zip = Join-Path $tmp $zipName
    Invoke-WebRequest $zipAsset.browser_download_url -OutFile $zip
    $sums = (Invoke-WebRequest $sumAsset.browser_download_url -UseBasicParsing).Content
    if ($sums -is [byte[]]) { $sums = [Text.Encoding]::UTF8.GetString($sums) }
    $line = ($sums -split "`n") | Where-Object { $_ -match "\s\*?$([regex]::Escape($zipName))\s*$" } | Select-Object -First 1
    if (-not $line) { throw "SHA256SUMS has no line for $zipName" }
    $expected = ($line.Trim() -split "\s+")[0].ToLower()
    $actual = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
    if ($expected -ne $actual) { throw "SHA256 MISMATCH for $zipName (expected $expected, got $actual). Not installed." }
    "SHA256 OK: $actual"
    Expand-Archive $zip -DestinationPath $tmp -Force
    New-Item -ItemType Directory -Force $dest | Out-Null
    Copy-Item (Join-Path $tmp "rclone-$ver-windows-amd64\*") $dest -Recurse -Force
} finally { Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue }
& $exe version | Select-Object -First 1
"Installed to $exe"
