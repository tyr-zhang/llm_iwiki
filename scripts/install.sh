#!/usr/bin/env bash
# One-click install for iwiki on macOS and Linux.
#
# What it does (idempotent — safe to re-run):
#   1. installs uv if missing (official installer)
#   2. provisions a uv-managed Python 3.13 (no system Python needed)
#   3. installs the `iwiki` command with the web + normalize extras
#      (web    -> fastapi/uvicorn for `iwiki serve`
#       normalize -> pymupdf4llm/trafilatura/httpx for Web uploads and PDFs)
#   4. builds the frontend when npm is available (a fresh clone has no
#      src/iwiki/web/static/, since built assets are not committed)
#   5. smoke-tests `iwiki --help`
#
# It does NOT store credentials or create a knowledge base: those are choices
# a human makes, and a double-clicked script must never block on a prompt.
# See the "Next steps" output (and README) for those two commands.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

say()  { printf '\n\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\n\033[1;33m!!\033[0m  %s\n' "$*" >&2; }
die()  { printf '\n\033[1;31mxx\033[0m  %s\n' "$*" >&2; exit 1; }

case "$(uname -s)" in
  Darwin|Linux) ;;
  *) die "This script is for macOS/Linux. On Windows, run scripts\\install.cmd" ;;
esac

# ---- 1. uv ---------------------------------------------------------------- #
if ! command -v uv >/dev/null 2>&1; then
  say "Installing uv (https://docs.astral.sh/uv/) ..."
  command -v curl >/dev/null 2>&1 || die "curl is required to install uv"
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
# The uv installer writes here; make it usable in this shell too.
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
command -v uv >/dev/null 2>&1 || \
  die "uv was installed but is not on PATH. Open a new terminal and re-run this script."

# ---- 2. Python ------------------------------------------------------------ #
say "Provisioning Python 3.13 (uv-managed, no system Python required) ..."
uv python install 3.13

# ---- 3. The iwiki command ------------------------------------------------- #
say "Installing iwiki with the web + normalize extras ..."
uv tool install --editable '.[web,normalize]' --python 3.13 --force

# ---- 4. Frontend ---------------------------------------------------------- #
# Built assets are gitignored, so a fresh clone needs this step for the Web UI.
if command -v npm >/dev/null 2>&1; then
  say "Building the web frontend ..."
  if (cd frontend && npm ci && npm run build); then
    say "Frontend built."
  else
    warn "Frontend build failed. CLI and /api still work; install Node.js 20+ and re-run this script."
  fi
else
  warn "npm not found: the Web UI will not be available. Install Node.js 20+ and re-run this script"
  warn "(or: cd frontend && npm ci && npm run build). CLI and /api work without it."
fi

# ---- 5. Smoke test -------------------------------------------------------- #
say "Checking the installation ..."
if command -v iwiki >/dev/null 2>&1; then
  iwiki --help >/dev/null || die "iwiki --help failed; see the error above."
else
  warn "iwiki is not on this shell's PATH yet. Open a new terminal (uv installs into ~/.local/bin)."
fi

cat <<'NEXT'

Done. iwiki is installed as an editable tool — keep this repository on disk.

Next steps (one time):
  iwiki auth set OPENAI_API_KEY              # stored in the system keychain
  iwiki auth set OPENAI_BASE_URL            # only for a non-default gateway
  iwiki init ~/my-wiki                      # create a knowledge base
  cd ~/my-wiki && iwiki serve               # http://127.0.0.1:8787

NEXT
