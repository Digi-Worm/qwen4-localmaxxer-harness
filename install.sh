#!/usr/bin/env bash
# install.sh — One-command installer for the Qwen 4 LocalMaxxer Harness
# Installs:
#   1. Patched LocalMaxxer v0.3.0 Rust+Vulkan engine (~/.local/bin/lmx-engine)
#   2. Hardened OpenAI bridge with tool_prep + priority preemption (~/scripts/lmx-openai-bridge.py, :3982)
#   3. Local LLM Priority Hub for dsh/artex/Docker (~/scripts/local-llm-hub.py, :11434)
#   4. Qwen 4 Studio v3.1 AUTO responsive mobile/laptop agent UI (~/scripts/qwen4-lan-chat.py, :3990)
#   5. Meeting Copilot (~/meeting-copilot/, :3995)
#   6. Automatic GPU Boost + Full-Throttle/Idle governor (optional, NVIDIA/ASUS Linux)
#   7. One-click Desktop launchers (Start-Qwen4-Agent, Meeting-Copilot, OmniRoute-Control)
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="${HOME}"
SCRIPTS_DIR="${HOME_DIR}/scripts"
COPILOT_DIR="${HOME_DIR}/meeting-copilot"
BIN_DIR="${HOME_DIR}/.local/bin"
WORKSPACE_DIR="${HOME_DIR}/agent-workspace"
MODELS_ROOT="${HOME_DIR}/models/lmx-root"
MODEL_SLOT="${MODELS_ROOT}/qwen4-35b-a3b/custom-uncensored-Q4_K_M"
TURBO_SLOT="${MODELS_ROOT}/qwen4-35b-a3b/turbo"
USER_SYSTEMD_DIR="${HOME_DIR}/.config/systemd/user"
DESKTOP_DIR="${HOME_DIR}/Desktop"
BUILD_ROOT="${HOME_DIR}/.local/share/qwen4-harness-build"
LMX_TAG="v0.3.0"

SKIP_BUILD=0
SKIP_SUDO=0
SKIP_DESKTOP=0
WITH_DSH=0
START_AFTER=0
DRY_RUN=0
UNINSTALL=0
MODEL_DIR=""
TURBO_DIR=""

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
  --with-dsh         Copy tuned cordis.patch.yml (64K ctx) into ~/.dsh/profiles/
  --skip-build       Skip cloning & compiling LocalMaxxer Rust+Vulkan engine
  --skip-sudo        Skip apt/package installs, nvidia-powerd, and lmx-autoperf
  --skip-desktop     Skip creating ~/Desktop/*.desktop launchers
  --start            Start Qwen 4 harness immediately after install completes
  --dry-run          Print actions without modifying the system
  --uninstall        Remove installed harness files/services (keeps models & workspace)
  -h, --help         Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --model-dir)    MODEL_DIR="${2:-}"; shift 2 ;;
    --turbo-dir)    TURBO_DIR="${2:-}"; shift 2 ;;
    --with-dsh)     WITH_DSH=1; shift ;;
    --skip-build)   SKIP_BUILD=1; shift ;;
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
  if command -v systemctl >/dev/null 2>&1; then
    run_cmd systemctl --user disable --now local-llm-hub.service 2>/dev/null || true
    if [ "$SKIP_SUDO" -eq 0 ] && [ -f /etc/systemd/system/lmx-autoperf.service ]; then
      run_cmd sudo systemctl disable --now lmx-autoperf.service 2>/dev/null || true
      run_cmd sudo rm -f /etc/systemd/system/lmx-autoperf.service /usr/local/bin/lmx-autoperf.sh
      run_cmd sudo systemctl daemon-reload || true
    fi
  fi
  for f in lmx-openai-bridge.py local-llm-hub.py qwen4-lan-chat.py start-qwen4-localmaxxer.sh qwen4-oneclick.sh install-lmx-autoperf.sh enable-nvidia-powerd.sh omniroute-toggle.sh; do
    run_cmd rm -f "${SCRIPTS_DIR}/${f}"
  done
  run_cmd rm -rf "${COPILOT_DIR}"
  run_cmd rm -f "${USER_SYSTEMD_DIR}/local-llm-hub.service" "${USER_SYSTEMD_DIR}/local-llm-hub.service.d/concurrency.conf"
  run_cmd rm -f "${DESKTOP_DIR}/Start-Qwen4-Agent.desktop" "${DESKTOP_DIR}/Meeting-Copilot.desktop" "${DESKTOP_DIR}/OmniRoute-Control.desktop"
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
  log "Installing harness scripts to ${SCRIPTS_DIR} and Meeting Copilot to ${COPILOT_DIR}…"
  run_cmd mkdir -p "$SCRIPTS_DIR" "$COPILOT_DIR" "$WORKSPACE_DIR" "${MODELS_ROOT}/qwen4-35b-a3b" "${HOME_DIR}/.qwen4-studio/sessions" "$BIN_DIR"

  for f in "${REPO_DIR}/scripts/"*; do
    local base
    base="$(basename "$f")"
    run_cmd install -m 755 "$f" "${SCRIPTS_DIR}/${base}"
  done
  for f in "${REPO_DIR}/meeting-copilot/"*; do
    local base
    base="$(basename "$f")"
    run_cmd install -m 755 "$f" "${COPILOT_DIR}/${base}"
  done
  ok "Copied scripts and Meeting Copilot"

  # Verify syntax quickly
  if [ "$DRY_RUN" -eq 0 ]; then
    python3 -m py_compile \
      "${SCRIPTS_DIR}/lmx-openai-bridge.py" \
      "${SCRIPTS_DIR}/local-llm-hub.py" \
      "${SCRIPTS_DIR}/qwen4-lan-chat.py" \
      "${COPILOT_DIR}/app.py"
    for s in "${SCRIPTS_DIR}"/*.sh "${COPILOT_DIR}/start.sh"; do
      bash -n "$s"
    done
    ok "Syntax check passed (Python + Bash)"
  fi
}

install_systemd_user() {
  if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl not found — skipping systemd user unit."
    return 0
  fi
  log "Installing user service local-llm-hub.service (port 11434)…"
  run_cmd mkdir -p "$USER_SYSTEMD_DIR" "${USER_SYSTEMD_DIR}/local-llm-hub.service.d"
  run_cmd install -m 644 "${REPO_DIR}/configs/local-llm-hub.service" "${USER_SYSTEMD_DIR}/local-llm-hub.service"
  run_cmd install -m 644 "${REPO_DIR}/configs/concurrency.conf" "${USER_SYSTEMD_DIR}/local-llm-hub.service.d/concurrency.conf"
  if [ "$DRY_RUN" -eq 0 ]; then
    systemctl --user daemon-reload 2>/dev/null || true
    systemctl --user enable --now local-llm-hub.service 2>/dev/null || warn "Could not start user systemd service (is logind/DBus active?)."
  fi
  ok "Installed local-llm-hub.service"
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

install_dsh_patch() {
  if [ "$WITH_DSH" -eq 0 ]; then
    return 0
  fi
  log "Installing tuned dsh profile patch (64K context / 8K output / compaction)…"
  for profile in web headless; do
    local pdir="${HOME_DIR}/.dsh/profiles/${profile}"
    run_cmd mkdir -p "$pdir"
    if [ -f "${pdir}/cordis.patch.yml" ] && [ "$DRY_RUN" -eq 0 ]; then
      cp "${pdir}/cordis.patch.yml" "${pdir}/cordis.patch.yml.bak.$(date +%s)"
    fi
    run_cmd install -m 644 "${REPO_DIR}/configs/dsh-cordis.patch.yml" "${pdir}/cordis.patch.yml"
  done
  ok "Installed dsh cordis.patch.yml (backups saved if previous files existed)"
}

install_desktop_launchers() {
  if [ "$SKIP_DESKTOP" -eq 1 ]; then
    warn "Skipping Desktop launchers (--skip-desktop)."
    return 0
  fi
  if [ ! -d "$DESKTOP_DIR" ]; then
    run_cmd mkdir -p "$DESKTOP_DIR"
  fi
  log "Creating one-click Desktop launchers in ${DESKTOP_DIR}…"
  for tmpl in "${REPO_DIR}/desktop/"*.desktop.tmpl; do
    local out_name
    out_name="$(basename "$tmpl" .tmpl)"
    local out_path="${DESKTOP_DIR}/${out_name}"
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "  [dry-run] write ${out_path}"
    else
      sed "s|__HOME__|${HOME_DIR}|g" "$tmpl" > "$out_path"
      chmod 755 "$out_path"
      if command -v gio >/dev/null 2>&1; then
        gio set "$out_path" metadata::trusted true 2>/dev/null || true
      fi
    fi
  done
  ok "Desktop launchers created (Start-Qwen4-Agent, Meeting-Copilot, OmniRoute-Control)"
}

link_models() {
  if [ -z "$MODEL_DIR" ]; then
    # Auto-detect if user already has Qwen4 GGUFs under ~/models
    local found_gguf
    found_gguf="$(find "${HOME_DIR}/models" -maxdepth 3 -iname '*qwen4*.gguf' 2>/dev/null | head -1 || true)"
    if [ -n "$found_gguf" ] && [ ! -d "$MODEL_SLOT" ]; then
      MODEL_DIR="$(dirname "$found_gguf")"
      log "Auto-detected GGUF directory: ${MODEL_DIR}"
    fi
  fi

  if [ -n "$MODEL_DIR" ]; then
    if [ ! -d "$MODEL_DIR" ]; then
      err "--model-dir does not exist: ${MODEL_DIR}"
      exit 1
    fi
    run_cmd mkdir -p "$MODEL_SLOT"
    local count=0
    while IFS= read -r -d '' f; do
      run_cmd ln -sf "$f" "${MODEL_SLOT}/$(basename "$f")"
      count=$((count + 1))
    done < <(find "$MODEL_DIR" -maxdepth 1 -type f -iname '*.gguf' -print0)
    if [ "$count" -gt 0 ]; then
      ok "Linked ${count} GGUF shard(s) into ${MODEL_SLOT}"
    else
      warn "No *.gguf files found in ${MODEL_DIR}"
    fi
  elif [ ! -d "$MODEL_SLOT" ]; then
    warn "No Qwen 4 GGUF model linked yet. To link yours later:"
    echo "    mkdir -p ${MODEL_SLOT}"
    echo "    ln -sf /path/to/Qwen4-35B-A3B-Uncensored-AD-Q4_K_M*.gguf ${MODEL_SLOT}/"
  else
    ok "Existing model slot preserved at ${MODEL_SLOT}"
  fi

  if [ -z "$TURBO_DIR" ] && [ -d "${HOME_DIR}/models/qwen4-turbo" ]; then
    TURBO_DIR="${HOME_DIR}/models/qwen4-turbo"
  fi
  if [ -n "$TURBO_DIR" ] && [ -d "$TURBO_DIR" ]; then
    run_cmd ln -sfn "$TURBO_DIR" "$TURBO_SLOT"
    ok "Linked turbo drafter: ${TURBO_SLOT} -> ${TURBO_DIR}"
  fi
}

install_system_deps
build_localmaxxer
install_files
install_systemd_user
install_autoperf
install_dsh_patch
install_desktop_launchers
link_models

echo ""
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
echo -e "${BOLD}${GREEN}  Installation Complete!${RESET}"
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
echo -e "  ${CYAN}Start / Menu :${RESET} ${SCRIPTS_DIR}/qwen4-oneclick.sh  (or Desktop icon)"
echo -e "  ${CYAN}Studio UI    :${RESET} http://127.0.0.1:3990  (LAN mobile/laptop)"
echo -e "  ${CYAN}OpenAI API   :${RESET} http://127.0.0.1:3982/v1"
echo -e "  ${CYAN}Priority Hub :${RESET} http://127.0.0.1:11434/v1  (dsh / artex / Docker)"
echo -e "  ${CYAN}Meeting App  :${RESET} ${COPILOT_DIR}/start.sh  (http://127.0.0.1:3995)"
echo -e "  ${CYAN}Uninstall    :${RESET} ${REPO_DIR}/install.sh --uninstall"
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"

if [ "$START_AFTER" -eq 1 ] && [ "$DRY_RUN" -eq 0 ]; then
  exec "${SCRIPTS_DIR}/qwen4-oneclick.sh"
fi
