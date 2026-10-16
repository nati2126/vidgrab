# Builds vidgrab's installer: installer\output\vidgrab-setup-<version>.exe
#
#   powershell -ExecutionPolicy Bypass -File installer\build.ps1
#
# Needs Inno Setup 6 (winget install JRSoftware.InnoSetup) and uv. Uses the
# files git knows about (committed or not, minus ignored ones), so a local
# build matches what a release would ship.
param(
    [string]$UvVersion = "0.11.17",
    [string]$Iscc = ""
)
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$root = Split-Path $here
$stage = Join-Path $here "stage"
$work = Join-Path $here "work"

$version = (& uv run --no-sync --project $root python -c "import tomllib;print(tomllib.load(open(r'$root\pyproject.toml','rb'))['project']['version'])").Trim()
Write-Host "vidgrab $version"

Remove-Item -Recurse -Force $stage, $work -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $stage, $work | Out-Null

# vidgrab's own files. Tests, CI and the dev-only launcher stay out.
$skip = '^(tests/|\.github/|installer/|vidgrab\.bat$|\.gitignore$)'
$files = git -C $root ls-files --cached --others --exclude-standard | Where-Object { $_ -notmatch $skip }
foreach ($f in $files) {
    $src = Join-Path $root $f
    if (-not (Test-Path $src -PathType Leaf)) { continue }  # deleted but not yet committed
    $dst = Join-Path $stage $f
    New-Item -ItemType Directory -Force (Split-Path $dst) | Out-Null
    Copy-Item $src $dst
}
Copy-Item (Join-Path $here "setup.cmd") $stage

# uv, pinned: the installed copy builds and updates itself with it.
$uvZip = Join-Path $work "uv.zip"
Invoke-WebRequest "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-x86_64-pc-windows-msvc.zip" -OutFile $uvZip
$sumFile = Join-Path $work "uv.zip.sha256"
Invoke-WebRequest "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-x86_64-pc-windows-msvc.zip.sha256" -OutFile $sumFile
$want = (Get-Content $sumFile -Raw).Trim().Split()[0].ToLower()
$got = (Get-FileHash $uvZip -Algorithm SHA256).Hash.ToLower()
if ($want -ne $got) { throw "uv download didn't match its checksum" }
Expand-Archive $uvZip (Join-Path $work "uv") -Force
Copy-Item (Join-Path $work "uv\uv.exe") $stage

# The icon, drawn by vidgrab itself.
& uv run --no-sync --project $root python -c "from pathlib import Path; from vidgrab.icon import save_ico; save_ico(Path(r'$stage\vidgrab.ico'))"

if (-not $Iscc) {
    $Iscc = @(
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $Iscc) { throw "Inno Setup 6 not found. Install it: winget install JRSoftware.InnoSetup" }
& $Iscc "/DAppVersion=$version" "/DSourceDir=$stage" (Join-Path $here "vidgrab.iss")
if ($LASTEXITCODE) { throw "Inno Setup failed" }
Remove-Item -Recurse -Force $work
Get-Item (Join-Path $here "output\vidgrab-setup-$version.exe")
