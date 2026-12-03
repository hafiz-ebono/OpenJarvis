#!/usr/bin/env bash
# Set up a clone for the work assistant. Usage: install.sh [--check] [--local-npm] [--skip-rust] [--skip-web]
# Never runs jarvis and never writes under ~/.openjarvis.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${OJW_REPO:-$(cd "$HERE/../.." && pwd)}"
CHECK=0 LOCAL_NPM=0 SKIP_RUST=0 SKIP_WEB=0
for a in "$@"; do
  case "$a" in
    --check) CHECK=1 ;;
    --local-npm) LOCAL_NPM=1 ;;
    --skip-rust) SKIP_RUST=1 ;;
    --skip-web) SKIP_WEB=1 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

TODO=()
say() { printf '[%s] %s\n' "$1" "$2"; }
todo() { TODO+=("$1"); }

# 1. uv
if ! command -v uv >/dev/null 2>&1; then
  say fix "uv is missing. Install it, then re-run:"
  echo "curl -LsSf https://astral.sh/uv/install.sh | sh"
  exit 1
fi
say ok "uv found"

# 2. Python environment
if [ "$CHECK" = 1 ]; then
  if [ -d "$REPO/.venv" ]; then say ok "python environment present"; else say fix "run uv sync (re-run without --check)"; todo "python environment"; fi
else
  (cd "$REPO" && uv sync --extra server --extra inference-cloud --extra speech) >/dev/null
  say did "uv sync finished"
fi

# 3. Rust extension
if [ "$SKIP_RUST" = 1 ]; then
  say skip "Rust extension (--skip-rust)"
elif ! command -v cargo >/dev/null 2>&1; then
  say fix "install Rust: https://rustup.rs"
  todo "Rust extension"
elif [ "$CHECK" = 1 ]; then
  say skip "Rust build not run (--check)"
else
  VIRTUAL_ENV="$REPO/.venv" uvx maturin develop --uv -m "$REPO/rust/crates/openjarvis-python/Cargo.toml" >/dev/null
  say did "Rust extension built"
fi

# 4. Web build
web() {
  local node_v npm_bin npm_v range rc
  if ! command -v node >/dev/null 2>&1; then
    say fix "Install Node 22.22 or newer (for example: brew install node)"
    todo "Node"; return
  fi
  node_v="$(node --version)"
  rc=0; range="$(node "$HERE/engines.js" node "$node_v")" || rc=$?
  if [ "$rc" = 2 ]; then say fix "cannot read the node range in frontend/package.json"; todo "Node check"; return; fi
  if [ "$rc" != 0 ]; then
    say fix "Install Node 22.22 or newer (for example: brew install node)"
    todo "Node"; return
  fi
  say ok "node $node_v ($range)"
  npm_bin=npm
  if ! command -v npm >/dev/null 2>&1; then
    say fix "npm is missing. It comes with Node (for example: brew install node)"
    todo "npm"; return
  fi
  npm_v="$(npm --version)"
  rc=0; range="$(node "$HERE/engines.js" npm "$npm_v")" || rc=$?
  if [ "$rc" = 2 ]; then say fix "cannot read the npm range in frontend/package.json"; todo "npm check"; return; fi
  if [ "$rc" != 0 ]; then
    local prefix="$REPO/.work-tools/npm"
    if [ "$LOCAL_NPM" = 0 ] && [ "$CHECK" = 0 ] && [ -t 0 ]; then
      read -r -p "npm $npm_v is outside $range. Install a local copy? [y/N] " ans || ans=n
      [ "$ans" = y ] && LOCAL_NPM=1
    fi
    if [ "$LOCAL_NPM" = 0 ] || [ "$CHECK" = 1 ]; then
      say fix "npm $npm_v is outside $range. Run: npm install --prefix \"$prefix\" \"npm@$range\" (or re-run with --local-npm)"
      todo "npm"; return
    fi
    (cd "$REPO" && npm install --prefix "$prefix" "npm@$range") >/dev/null
    say did "local npm installed in $prefix"
    npm_bin="$prefix/node_modules/.bin/npm"
    if ! node "$HERE/engines.js" npm "$("$npm_bin" --version)" >/dev/null; then
      say fix "local npm is still outside $range"; todo "npm"; return
    fi
  else
    say ok "npm $npm_v ($range)"
  fi
  if [ "$CHECK" = 1 ]; then say skip "web build not run (--check)"; return; fi
  (cd "$REPO/frontend" && "$npm_bin" ci && "$npm_bin" run build) >/dev/null
  say did "web app built"
}
if [ "$SKIP_WEB" = 1 ]; then say skip "web build (--skip-web)"; else web; fi

if [ ${#TODO[@]} -gt 0 ]; then
  echo "Not finished: $(IFS=,; echo "${TODO[*]}" | sed 's/,/, /g')"
  exit 1
fi
echo "Next: uv run jarvis work setup"
