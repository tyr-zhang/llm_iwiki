# One-click install for iwiki on Windows (PowerShell 5.1 or PowerShell 7).
#
# Keep this file ASCII-only: Windows PowerShell 5.1 reads BOM-less .ps1 files
# as ANSI, so non-ASCII output would be mojibake. This is intentional.
#
# What it does (idempotent - safe to re-run):
#   1. installs uv if missing (official installer)
#   2. provisions a uv-managed Python 3.13 (no system Python needed)
#   3. installs the `iwiki` command with the web + normalize extras
#      (web    -> fastapi/uvicorn for `iwiki serve`
#       normalize -> pymupdf4llm/trafilatura/httpx for Web uploads and PDFs)
#   4. builds the frontend when npm is available (a fresh clone has no
#      src\iwiki\web\static\, since built assets are not committed)
#   5. smoke-tests `iwiki --help`
#
# It does NOT store credentials or create a knowledge base: those are choices
# a human makes, and a double-clicked script must never block on a prompt.

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

function Write-Step { param([string]$Message) Write-Host ''; Write-Host "==> $Message" -ForegroundColor Green }
function Write-Notice { param([string]$Message) Write-Host ''; Write-Host "!!  $Message" -ForegroundColor Yellow }

# ---- 1. uv ---------------------------------------------------------------- #
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Step 'Installing uv (https://docs.astral.sh/uv/) ...'
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
}
$uvBin = Join-Path $env:USERPROFILE '.local\bin'
$env:Path = "$uvBin;$env:Path"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw 'uv was installed but is not on PATH. Open a new terminal and re-run this script.'
}

# ---- 2. Python ------------------------------------------------------------ #
Write-Step 'Provisioning Python 3.13 (uv-managed, no system Python required) ...'
& uv python install 3.13
if ($LASTEXITCODE -ne 0) { throw 'uv python install failed; see the output above.' }

# ---- 3. The iwiki command ------------------------------------------------- #
Write-Step 'Installing iwiki with the web + normalize extras ...'
& uv tool install --editable '.[web,normalize]' --python 3.13 --force
if ($LASTEXITCODE -ne 0) { throw 'uv tool install failed; see the output above.' }

# ---- 4. Frontend ---------------------------------------------------------- #
# Built assets are gitignored, so a fresh clone needs this step for the Web UI.
if (Get-Command npm -ErrorAction SilentlyContinue) {
    Write-Step 'Building the web frontend ...'
    Push-Location (Join-Path $RepoRoot 'frontend')
    $buildOk = $false
    try {
        & npm ci
        if ($LASTEXITCODE -eq 0) {
            & npm run build
            $buildOk = ($LASTEXITCODE -eq 0)
        }
    } finally {
        Pop-Location
    }
    if ($buildOk) {
        Write-Step 'Frontend built.'
    } else {
        Write-Notice 'Frontend build failed. CLI and /api still work; install Node.js 20+ and re-run.'
    }
} else {
    Write-Notice 'npm not found: the Web UI will not be available. Install Node.js 20+ and re-run'
    Write-Notice '(or: cd frontend; npm ci; npm run build). CLI and /api work without it.'
}

# ---- 5. Smoke test -------------------------------------------------------- #
Write-Step 'Checking the installation ...'
if (Get-Command iwiki -ErrorAction SilentlyContinue) {
    & iwiki --help | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'iwiki --help failed; see the error above.' }
} else {
    Write-Notice 'iwiki is not on this shell''s PATH yet. Open a new terminal (uv installs into %USERPROFILE%\.local\bin).'
}

Write-Host ''
Write-Host 'Done. iwiki is installed as an editable tool - keep this repository on disk.' -ForegroundColor Green
Write-Host ''
Write-Host 'Next steps (one time):'
Write-Host '  iwiki auth set OPENAI_API_KEY       # stored in Windows Credential Manager'
Write-Host '  iwiki auth set OPENAI_BASE_URL     # only for a non-default gateway'
Write-Host '  iwiki init $HOME\my-wiki           # create a knowledge base (PowerShell)'
Write-Host '  iwiki init %USERPROFILE%\my-wiki   # same, from cmd.exe'
Write-Host '  cd <your-wiki>; iwiki serve        # http://127.0.0.1:8787'
