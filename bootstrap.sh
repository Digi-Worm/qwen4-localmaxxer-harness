#!/usr/bin/env bash
# bootstrap.sh — True single-command installer for Qwen 4 LocalMaxxer Harness
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Digi-Worm/qwen4-localmaxxer-harness/main/bootstrap.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/Digi-Worm/qwen4-localmaxxer-harness/main/bootstrap.sh | bash -s -- --model-dir ~/models --with-dsh --start
set -euo pipefail

REPO_URL="${QWEN4_HARNESS_REPO:-https://github.com/Digi-Worm/qwen4-localmaxxer-harness.git}"
DEST="${QWEN4_HARNESS_DIR:-$HOME/.local/share/qwen4-localmaxxer-harness}"

if ! command -v git >/dev/null 2>&1; then
  echo "Installing git first…"
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -qq && sudo apt-get install -y --no-install-recommends git
  elif command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y git
  elif command -v pacman >/dev/null 2>&1; then
    sudo pacman -Sy --needed --noconfirm git
  else
    echo "Please install git and re-run." >&2
    exit 1
  fi
fi

mkdir -p "$(dirname "$DEST")"
if [ -d "$DEST/.git" ]; then
  echo "Updating existing harness repo in $DEST…"
  git -C "$DEST" pull --ff-only
else
  echo "Cloning $REPO_URL -> $DEST…"
  git clone --depth 1 "$REPO_URL" "$DEST"
fi

chmod +x "$DEST/install.sh"
exec "$DEST/install.sh" "$@"
