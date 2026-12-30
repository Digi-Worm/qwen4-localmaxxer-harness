#!/usr/bin/env bash
# install.sh — One-command installer for the Qwen 4 LocalMaxxer Harness
# Installs ONLY the fast Qwen 4 stack + updated GUI agent harness:
#   1. Patched LocalMaxxer v0.3.0 Rust+Vulkan engine (~/.local/bin/lmx-engine)
#   2. OpenAI-compatible bridge with tool_prep + priority handling (~/scripts/lmx-openai-bridge.py, :3982)
#   3. Qwen 4 Studio v3.1 AUTO responsive mobile/laptop agent UI (~/scripts/qwen4-lan-chat.py, :3990)
#   4. Automatic GPU Boost + Full-Throttle/Idle governor (optional, NVIDIA/ASUS Linux)
#   5. One-click Desktop launcher (Start-Qwen4-Agent)
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="${HOME}"
SCRIPTS_DIR="${HOME_DIR}/scripts"
BIN_DIR="${HOME_DIR}/.local/bin"
WORKSPACE_DIR="${HOME_DIR}/agent-workspace"
MODELS_ROOT="${HOME_DIR}/models/lmx-root"
MODEL_SLOT="${MODELS_ROOT}/qwen4-35b-a3b/custom-uncensored-Q4_K_M"
TURBO_SLOT="${MODELS_ROOT}/qwen4-35b-a3b/turbo"
DESKTOP_DIR="${HOME_DIR}/Desktop"
BUILD_ROOT="${HOME_DIR}/.local/share/qwen4-harness-build"
LMX_TAG="v0.3.0"

SKIP_BUILD=0
SKIP_SUDO=0
SKIP_DESKTOP=0
DOWNLOAD_MODEL=0
DOWNLOAD_TURBO=0
START_AFTER=0
DRY_RUN=0
UNINSTALL=0
MODEL_DIR=""
TURBO_DIR=""

MODEL_HF_BASE="https://huggingface.co/AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF/resolve/main"
MODEL_SHARDS=(
  "Qwen4-35B-A3B-Uncensored-AD-Q4_K_M-00001-of-00002.gguf:24496398624"
  "Qwen4-35B-A3B-Uncensored-AD-Q4_K_M-00002-of-00002.gguf:14080315584"
)
TURBO_HF_BASE="https://huggingface.co/RadixArk/Qwen4-35B-A3B-Dflash2/resolve/162f0a55c9d0649a91eaf7d4514df15f6c5c95c8"
TURBO_FILES=(
  "config.json:2072:62812584d0cb5a1824a8141d7996cd546a97df952fe785a8e6e0c07e96a0801f"
  "model.safetensors:790326352:50dd263ecee4e8e8ec26c1a7c3d3b9630450305483c35cad2f4b60cb7ad3dc9d"
)

GREEN="\033[1;32m"
CYAN="\033[1;36m"
YELLOW="\033[1;33m"
RED="\033[1;31m"
BOLD="\033[1m"
RESET="\033[0m"

log()  { echo -e "${CYAN}▶${RESET} $*"; }
ok()   { echo -e "${GREEN}✔${RESET} $*"; }
warn() { echo -e "${YELLOW}⚠${RESET} $*"; }
err()  { echo -e "${RED}✖${RESET} $*" >&2; }

run_cmd() {
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "  [dry-run] $*"
  else
    "$@"
  fi
}

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --model-dir DIR    Directory containing your Qwen4 GGUF file(s) to symlink
  --turbo-dir DIR    Directory containing your DFlash2 turbo drafter files
  --download-model   Download Qwen4-35B-A3B-Uncensored-AD-Q4_K_M (35.9 GiB) + DFlash2 turbo (754 MiB)
  --download-turbo   Download only the DFlash2 turbo drafter (754 MiB, SHA256-verified)
  --skip-build       Skip cloning & compiling LocalMaxxer Rust+Vulkan engine
  --skip-sudo        Skip apt/package installs, nvidia-powerd, and lmx-autoperf
  --skip-desktop     Skip creating ~/Desktop/Start-Qwen4-Agent.desktop
  --start            Start Qwen 4 harness immediately after install completes
  --dry-run          Print actions without modifying the system
  --uninstall        Remove installed harness files/services (keeps models & workspace)
  -h, --help         Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --model-dir)      MODEL_DIR="${2:-}"; shift 2 ;;
    --turbo-dir)      TURBO_DIR="${2:-}"; shift 2 ;;
    --download-model) DOWNLOAD_MODEL=1; DOWNLOAD_TURBO=1; shift ;;
    --download-turbo) DOWNLOAD_TURBO=1; shift ;;
    --skip-build)     SKIP_BUILD=1; shift ;;
    --skip-sudo)    SKIP_SUDO=1; shift ;;
    --skip-desktop) SKIP_DESKTOP=1; shift ;;
    --start)        START_AFTER=1; shift ;;
    --dry-run)      DRY_RUN=1; shift ;;
    --uninstall)    UNINSTALL=1; shift ;;
    -h|--help)      usage; exit 0 ;;
    *) err "Unknown option: $1"; usage; exit 1 ;;
  esac
done

do_uninstall() {
  log "Uninstalling Qwen 4 LocalMaxxer Harness (keeping models & ~/agent-workspace)…"
  if [ -x "${SCRIPTS_DIR}/qwen4-oneclick.sh" ]; then
    run_cmd "${SCRIPTS_DIR}/qwen4-oneclick.sh" --stop || true
  fi
  if command -v systemctl >/dev/null 2>&1 && [ "$SKIP_SUDO" -eq 0 ] && [ -f /etc/systemd/system/lmx-autoperf.service ]; then
    run_cmd sudo systemctl disable --now lmx-autoperf.service 2>/dev/null || true
    run_cmd sudo rm -f /etc/systemd/system/lmx-autoperf.service /usr/local/bin/lmx-autoperf.sh
    run_cmd sudo systemctl daemon-reload || true
  fi
  for f in lmx-openai-bridge.py qwen4-lan-chat.py start-qwen4-localmaxxer.sh qwen4-oneclick.sh install-lmx-autoperf.sh enable-nvidia-powerd.sh; do
    run_cmd rm -f "${SCRIPTS_DIR}/${f}"
  done
  run_cmd rm -f "${DESKTOP_DIR}/Start-Qwen4-Agent.desktop"
  run_cmd rm -f "${BIN_DIR}/lmx-engine"
  ok "Uninstall complete. Your GGUF models, sessions, and workspace were untouched."
}

if [ "$UNINSTALL" -eq 1 ]; then
  do_uninstall
  exit 0
fi

echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
echo -e "${BOLD}${GREEN}  Qwen 4 LocalMaxxer Harness — Automated Installer${RESET}"
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
log "OS: $(uname -srm) | User: ${USER:-$(id -un)} | Home: ${HOME_DIR}"
log "CPU threads: $(nproc 2>/dev/null || echo '?') | RAM: $(free -h 2>/dev/null | awk '/Mem:/{print $2}' || echo '?')"
if command -v nvidia-smi >/dev/null 2>&1; then
  log "GPU: $(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null | head -1 || echo 'NVIDIA detected')"
else
  warn "nvidia-smi not found — Vulkan/CPU fallback will still work if drivers are installed."
fi

install_system_deps() {
  if [ "$SKIP_SUDO" -eq 1 ]; then
    warn "Skipping system package installation (--skip-sudo)."
    return 0
  fi
  if command -v apt-get >/dev/null 2>&1; then
    log "Installing system dependencies via apt-get…"
    run_cmd sudo apt-get update -qq
    run_cmd sudo apt-get install -y --no-install-recommends \
      git curl ca-certificates python3 build-essential cmake pkg-config \
      libvulkan-dev vulkan-tools glslang-tools jq lm-sensors iproute2 procps
  elif command -v dnf >/dev/null 2>&1; then
    log "Installing system dependencies via dnf…"
    run_cmd sudo dnf install -y \
      git curl ca-certificates python3 gcc gcc-c++ make cmake pkgconf-pkg-config \
      vulkan-loader-devel vulkan-tools glslang jq lm_sensors iproute procps-ng
  elif command -v pacman >/dev/null 2>&1; then
    log "Installing system dependencies via pacman…"
    run_cmd sudo pacman -Sy --needed --noconfirm \
      git curl ca-certificates python base-devel cmake pkgconf \
      vulkan-icd-loader vulkan-headers vulkan-tools glslang jq lm_sensors iproute2 procps-ng
  else
    warn "Unknown package manager — ensure git, curl, python3, gcc, cmake, vulkan headers, glslang, jq are installed."
  fi
}

ensure_rust() {
  if command -v cargo >/dev/null 2>&1; then
    ok "Rust already installed ($(cargo --version))"
    return 0
  fi
  if [ -f "${HOME_DIR}/.cargo/env" ]; then
    # shellcheck disable=SC1091
    source "${HOME_DIR}/.cargo/env"
    if command -v cargo >/dev/null 2>&1; then
      ok "Rust loaded from ~/.cargo/env ($(cargo --version))"
      return 0
    fi
  fi
  log "Installing Rust toolchain via rustup…"
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "  [dry-run] curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y"
  else
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
    # shellcheck disable=SC1091
    source "${HOME_DIR}/.cargo/env"
  fi
}

find_glslang() {
  if [ -n "${LMX_GLSLANG:-}" ] && [ -x "${LMX_GLSLANG}" ]; then
    echo "${LMX_GLSLANG}"
    return 0
  fi
  for cand in glslang glslangValidator /usr/bin/glslang /usr/bin/glslangValidator; do
    if command -v "$cand" >/dev/null 2>&1; then
      command -v "$cand"
      return 0
    fi
  done
  return 1
}

build_localmaxxer() {
  if [ "$SKIP_BUILD" -eq 1 ]; then
    warn "Skipping LocalMaxxer engine build (--skip-build)."
    return 0
  fi
  ensure_rust
  local glslang_bin
  glslang_bin="$(find_glslang || true)"
  if [ -z "$glslang_bin" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      glslang_bin="glslang (installed by package step)"
    else
      err "glslang / glslangValidator not found. Install glslang-tools (Debian/Ubuntu/Kali) or glslang (Fedora/Arch), or use --skip-build."
      exit 1
    fi
  fi
  ok "Found glslang: ${glslang_bin}"

  run_cmd mkdir -p "$BUILD_ROOT" "$BIN_DIR"
  local lmx_src="${BUILD_ROOT}/LocalMaxxer"
  if [ ! -d "$lmx_src/.git" ]; then
    log "Cloning LocalMaxxer (${LMX_TAG})…"
    run_cmd git clone --depth 1 --branch "$LMX_TAG" https://github.com/LocalMaxxer/LocalMaxxer.git "$lmx_src"
  else
    ok "LocalMaxxer source already present at ${lmx_src}"
  fi

  local patch_file="${REPO_DIR}/engine-patches/localmaxxer-v0.3.0.patch"
  if [ -f "$patch_file" ] && [ "$DRY_RUN" -eq 0 ]; then
    if git -C "$lmx_src" apply --reverse --check "$patch_file" >/dev/null 2>&1; then
      ok "LocalMaxxer patch already applied (gmodel.rs SWA fix + runtime.rs tool_prep fix)"
    else
      log "Applying LocalMaxxer patch (SWA bounds + tool_prep fix)…"
      git -C "$lmx_src" apply "$patch_file"
      ok "Patch applied cleanly"
    fi
  fi

  log "Building lmx-engine (release, Vulkan)… this takes ~1–3 min on first run."
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "  [dry-run] LMX_GLSLANG=\"${glslang_bin}\" cargo build --release --manifest-path ${lmx_src}/engine/Cargo.toml"
  else
    local manifest="${lmx_src}/engine/Cargo.toml"
    [ ! -f "$manifest" ] && [ -f "${lmx_src}/Cargo.toml" ] && manifest="${lmx_src}/Cargo.toml"
    LMX_GLSLANG="$glslang_bin" cargo build --release --manifest-path "$manifest"
    local built=""
    for cand in "${lmx_src}/engine/target/release/lmx-engine" "${lmx_src}/target/release/lmx-engine"; do
      if [ -x "$cand" ]; then built="$cand"; break; fi
    done
    if [ -z "$built" ]; then
      err "Build completed but lmx-engine binary was not found under ${lmx_src}."
      exit 1
    fi
    install -m 755 "$built" "${BIN_DIR}/lmx-engine"
    ok "Installed ${BIN_DIR}/lmx-engine"
  fi
}

install_files() {
  log "Installing Qwen 4 harness scripts to ${SCRIPTS_DIR}…"
  run_cmd mkdir -p "$SCRIPTS_DIR" "$WORKSPACE_DIR" "${MODELS_ROOT}/qwen4-35b-a3b" "${HOME_DIR}/.qwen4-studio/sessions" "$BIN_DIR"

  for f in "${REPO_DIR}/scripts/"*; do
    local base
    base="$(basename "$f")"
    run_cmd install -m 755 "$f" "${SCRIPTS_DIR}/${base}"
  done
  ok "Copied harness scripts"

  if [ "$DRY_RUN" -eq 0 ]; then
    python3 -m py_compile \
      "${SCRIPTS_DIR}/lmx-openai-bridge.py" \
      "${SCRIPTS_DIR}/qwen4-lan-chat.py"
    for s in "${SCRIPTS_DIR}"/*.sh; do
      bash -n "$s"
    done
    ok "Syntax check passed (Python + Bash)"
  fi
}

install_autoperf() {
  if [ "$SKIP_SUDO" -eq 1 ]; then
    warn "Skipping nvidia-powerd / lmx-autoperf (--skip-sudo)."
    return 0
  fi
  if ! command -v nvidia-smi >/dev/null 2>&1; then
    warn "No NVIDIA GPU detected — skipping nvidia-powerd & lmx-autoperf."
    return 0
  fi
  if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl not found — skipping lmx-autoperf."
    return 0
  fi
  log "Installing nvidia-powerd (Dynamic Boost) & lmx-autoperf v2 (auto full-throttle/idle)…"
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "  [dry-run] sudo ${SCRIPTS_DIR}/install-lmx-autoperf.sh"
  else
    sudo "${SCRIPTS_DIR}/install-lmx-autoperf.sh" || warn "Autoperf setup returned non-zero (continuing safely)."
  fi
}

install_desktop_launcher() {
  if [ "$SKIP_DESKTOP" -eq 1 ]; then
    warn "Skipping Desktop launcher (--skip-desktop)."
    return 0
  fi
  [ ! -d "$DESKTOP_DIR" ] && run_cmd mkdir -p "$DESKTOP_DIR"
  local tmpl="${REPO_DIR}/desktop/Start-Qwen4-Agent.desktop.tmpl"
  local out_path="${DESKTOP_DIR}/Start-Qwen4-Agent.desktop"
  log "Creating one-click Desktop launcher in ${DESKTOP_DIR}…"
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "  [dry-run] write ${out_path}"
  else
    sed "s|__HOME__|${HOME_DIR}|g" "$tmpl" > "$out_path"
    chmod 755 "$out_path"
    if command -v gio >/dev/null 2>&1; then
      gio set "$out_path" metadata::trusted true 2>/dev/null || true
    fi
  fi
  ok "Desktop launcher created (Start-Qwen4-Agent.desktop)"
}

download_file() {
  local url="$1" dest="$2" expected_bytes="${3:-0}" expected_sha="${4:-}"
  local name
  name="$(basename "$dest")"
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "  [dry-run] curl -fL -C - --retry 5 -o ${dest} ${url}"
    return 0
  fi
  if [ -f "$dest" ] && [ "$expected_bytes" -gt 0 ]; then
    local cur_bytes
    cur_bytes="$(stat -c%s "$dest" 2>/dev/null || stat -f%z "$dest" 2>/dev/null || echo 0)"
    if [ "$cur_bytes" -eq "$expected_bytes" ]; then
      ok "Already downloaded: ${name}"
      return 0
    fi
  fi
  log "Downloading ${name} (resumable)…"
  curl -fL -C - --retry 5 --retry-delay 3 --progress-bar -o "$dest" "$url"
  if [ "$expected_bytes" -gt 0 ]; then
    local got_bytes
    got_bytes="$(stat -c%s "$dest" 2>/dev/null || stat -f%z "$dest" 2>/dev/null || echo 0)"
    if [ "$got_bytes" -ne "$expected_bytes" ]; then
      err "Size mismatch for ${name}: expected ${expected_bytes}, got ${got_bytes}"
      return 1
    fi
  fi
  if [ -n "$expected_sha" ] && command -v sha256sum >/dev/null 2>&1; then
    local got_sha
    got_sha="$(sha256sum "$dest" | awk '{print $1}')"
    if [ "$got_sha" != "$expected_sha" ]; then
      err "SHA256 mismatch for ${name}"
      return 1
    fi
  fi
  ok "Verified: ${name}"
}

download_turbo() {
  local tdest="${HOME_DIR}/models/qwen4-turbo"
  run_cmd mkdir -p "$tdest"
  local entry fname fbytes fsha
  for entry in "${TURBO_FILES[@]}"; do
    IFS=':' read -r fname fbytes fsha <<< "$entry"
    download_file "${TURBO_HF_BASE}/${fname}" "${tdest}/${fname}" "$fbytes" "$fsha"
  done
  TURBO_DIR="$tdest"
}

download_qwen4_model() {
  local mdest="${HOME_DIR}/models"
  run_cmd mkdir -p "$mdest"
  if [ "$DRY_RUN" -eq 0 ]; then
    local free_kb
    free_kb="$(df -Pk "$mdest" | awk 'NR==2{print $4}')"
    if [ "${free_kb:-0}" -lt 42000000 ]; then
      err "Less than ~40 GiB free in ${mdest} (found $(( ${free_kb:-0} / 1048576 )) GiB). Free space or use --model-dir on a larger drive."
      exit 1
    fi
  fi
  local entry fname fbytes
  for entry in "${MODEL_SHARDS[@]}"; do
    IFS=':' read -r fname fbytes <<< "$entry"
    download_file "${MODEL_HF_BASE}/${fname}" "${mdest}/${fname}" "$fbytes"
  done
  MODEL_DIR="$mdest"
}

link_models() {
  if [ -z "$MODEL_DIR" ] && [ "$DOWNLOAD_MODEL" -eq 0 ]; then
    local found_gguf
    found_gguf="$(find "${HOME_DIR}/models" -maxdepth 3 -iname '*qwen4*.gguf' 2>/dev/null | head -1 || true)"
    if [ -n "$found_gguf" ] && [ ! -d "$MODEL_SLOT" ]; then
      MODEL_DIR="$(dirname "$found_gguf")"
      log "Auto-detected GGUF directory: ${MODEL_DIR}"
    fi
  fi

  local has_linked=0
  if [ -d "$MODEL_SLOT" ] && [ -n "$(find "$MODEL_SLOT" -maxdepth 1 -iname '*.gguf' 2>/dev/null | head -1 || true)" ]; then
    has_linked=1
  fi

  # Interactive opt-in prompt if no model is present yet
  if [ "$DOWNLOAD_MODEL" -eq 0 ] && [ -z "$MODEL_DIR" ] && [ "$has_linked" -eq 0 ] && [ "$DRY_RUN" -eq 0 ] && [ -t 0 ]; then
    echo ""
    warn "No Qwen 4 GGUF model found yet."
    read -rp "Download Qwen4-35B-A3B-Uncensored-AD-Q4_K_M (35.9 GiB) + DFlash2 Turbo (754 MiB) now? [y/N]: " ans
    if [[ "${ans,,}" =~ ^y(es)?$ ]]; then
      DOWNLOAD_MODEL=1
      DOWNLOAD_TURBO=1
    fi
  fi

  if [ "$DOWNLOAD_MODEL" -eq 1 ]; then
    download_qwen4_model
  fi
  if [ "$DOWNLOAD_TURBO" -eq 1 ]; then
    download_turbo
  fi

  if [ -n "$MODEL_DIR" ]; then
    if [ ! -d "$MODEL_DIR" ] && [ "$DRY_RUN" -eq 0 ]; then
      err "--model-dir does not exist: ${MODEL_DIR}"
      exit 1
    fi
    run_cmd mkdir -p "$MODEL_SLOT"
    local count=0
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "  [dry-run] ln -sf ${MODEL_DIR}/*.gguf ${MODEL_SLOT}/"
    else
      while IFS= read -r -d '' f; do
        run_cmd ln -sf "$f" "${MODEL_SLOT}/$(basename "$f")"
        count=$((count + 1))
      done < <(find "$MODEL_DIR" -maxdepth 1 -iname '*.gguf' -print0)
      if [ "$count" -gt 0 ]; then
        ok "Linked ${count} GGUF shard(s) into ${MODEL_SLOT}"
      else
        warn "No *.gguf files found in ${MODEL_DIR}"
      fi
    fi
  elif [ "$has_linked" -eq 0 ]; then
    warn "No Qwen 4 GGUF model linked yet. Re-run with --download-model or link manually:"
    echo "    ${REPO_DIR}/install.sh --download-model --skip-build --skip-sudo"
    echo "    # OR: ln -sf /path/to/Qwen4-35B-A3B-Uncensored-AD-Q4_K_M*.gguf ${MODEL_SLOT}/"
  else
    ok "Existing model slot preserved at ${MODEL_SLOT}"
  fi

  if [ -z "$TURBO_DIR" ] && [ -d "${HOME_DIR}/models/qwen4-turbo" ]; then
    TURBO_DIR="${HOME_DIR}/models/qwen4-turbo"
  fi
  if [ -n "$TURBO_DIR" ] && ( [ -d "$TURBO_DIR" ] || [ "$DRY_RUN" -eq 1 ] ); then
    run_cmd ln -sfn "$TURBO_DIR" "$TURBO_SLOT"
    ok "Linked turbo drafter: ${TURBO_SLOT} -> ${TURBO_DIR}"
  fi
}

install_system_deps
build_localmaxxer
install_files
install_autoperf
install_desktop_launcher
link_models

echo ""
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
echo -e "${BOLD}${GREEN}  Installation Complete!${RESET}"
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
echo -e "  ${CYAN}Start / Menu :${RESET} ${SCRIPTS_DIR}/qwen4-oneclick.sh  (or Desktop icon)"
echo -e "  ${CYAN}Studio UI    :${RESET} http://127.0.0.1:3990  (LAN mobile/laptop)"
echo -e "  ${CYAN}OpenAI API   :${RESET} http://127.0.0.1:3982/v1"
echo -e "  ${CYAN}Uninstall    :${RESET} ${REPO_DIR}/install.sh --uninstall"
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"

if [ "$START_AFTER" -eq 1 ] && [ "$DRY_RUN" -eq 0 ]; then
  exec "${SCRIPTS_DIR}/qwen4-oneclick.sh"
fi
