# Downloads Python and OpenSCAD into this folder, once. Nothing is installed system-wide.
# Every download is checked against a SHA-256. Messages are ASCII on purpose.
$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = 'Tls12'
$root = $PSScriptRoot; $env:PYTHONNOUSERSITE = '1'  # ignore packages the user installed elsewhere
# The service runs under its own account, which cannot see personal folders (Downloads, Desktop, Documents, OneDrive)
if ("$root\".StartsWith("$env:USERPROFILE\", 'OrdinalIgnoreCase')) { exit 2 }
function Get-Package($Url, $Sha256, $Target, $Inner) {
    if (Test-Path $Target) { return }
    Write-Host " Downloading $(Split-Path $Url -Leaf) ..."
    $work = Join-Path $root ("download-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory $work | Out-Null
    try {
        $zip = Join-Path $work 'package.zip'
        Invoke-WebRequest $Url -OutFile $zip -UseBasicParsing
        if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne $Sha256) { throw "checksum mismatch: $Url" }
        New-Item -ItemType Directory "$work\files" | Out-Null
        & "$env:SystemRoot\System32\tar.exe" -xf $zip -C "$work\files"
        if ($LASTEXITCODE) { throw "cannot extract $Url" }
        New-Item -ItemType Directory -Force (Split-Path $Target) | Out-Null
        Move-Item (Join-Path "$work\files" $Inner) $Target
    } finally { Remove-Item $work -Recurse -Force -Confirm:$false }
}
function Find-NewestOpenScad {
    $base = 'https://files.openscad.org/snapshots/'
    $name = [regex]::Matches((Invoke-WebRequest $base -UseBasicParsing).Content, 'OpenSCAD-[0-9.]+-x86-64\.zip(?=")') | ForEach-Object Value | Sort-Object | Select-Object -Last 1
    $line = (New-Object Net.WebClient).DownloadString("$base$name.sha256")
    return "$base$name", ($line.Trim() -split '\s+')[0]
}
try {
    Get-Package 'https://api.nuget.org/v3-flatcontainer/python/3.13.17/python.3.13.17.nupkg' 'dce409744b088f94c6e37ba41f8100c384c27e029e843237364c602d30d475e5' "$root\runtime\python" 'tools'
    $scad = 'https://files.openscad.org/snapshots/OpenSCAD-2026.12.27-x86-64.zip'; $sum = '6eb8326ae07a3c3efe5b0d53c97a13fba4ebe0b462a715a50462561298586735'
    if (-not (Test-Path "$root\tools\openscad")) {
        # snapshots are deleted after about a year; then use the newest one and the checksum published next to it
        try { Invoke-WebRequest $scad -Method Head -UseBasicParsing | Out-Null } catch { $scad, $sum = Find-NewestOpenScad }
    }
    Get-Package $scad $sum "$root\tools\openscad" '.'
    $python = "$root\runtime\python\python.exe"; $done = "$root\runtime\installed.txt"; $want = "$root\requirements.txt"
    if (-not (Test-Path $done) -or (Get-FileHash $done).Hash -ne (Get-FileHash $want).Hash) {
        Write-Host ' Installing Python packages ...'
        & $python -m pip install --quiet --disable-pip-version-check --no-warn-script-location --only-binary :all: -r $want
        if ($LASTEXITCODE) { throw 'pip failed' }
        Copy-Item $want $done
    }
} catch { Write-Host " ERROR: $_"; exit 1 }
