#!/usr/bin/env bash
# start-qwen4-localmaxxer.sh — serve uncensored Qwen4-35B-A3B via LocalMaxxer Rust+Vulkan + DFlash2 Turbo on 127.0.0.1:3982
set -euo pipefail
DEFAULT_THREADS=$(nproc 2>/dev/null || echo 8)
if [ "$DEFAULT_THREADS" -gt 16 ]; then DEFAULT_THREADS=16; fi
export LMX_HOST="${LMX_HOST:-127.0.0.1}"
export LMX_PORT="${LMX_PORT:-3982}"
export LMX_BIN="${LMX_BIN:-$HOME/.local/bin/lmx-engine}"
export LMX_MODELS="${LMX_MODELS:-$HOME/models/lmx-root}"
export LMX_MODEL_ID="${LMX_MODEL_ID:-qwen4-35b-a3b}"
export LMX_ALIAS="${LMX_ALIAS:-Qwen4-35B-A3B-Uncensored-AD-Q4_K_M}"
export LMX_CTX="${LMX_CTX:-65536}"
export LMX_TURBO_ON="${LMX_TURBO_ON:-1}"
export LMX_MARGIN_MB="${LMX_MARGIN_MB:-200}"
export LMX_THREADS="${LMX_THREADS:-$DEFAULT_THREADS}"
export LMX_WARMT="${LMX_WARMT:-4}"
exec /usr/bin/python3 -u "$HOME/scripts/lmx-openai-bridge.py"