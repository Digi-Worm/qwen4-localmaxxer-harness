#!/usr/bin/env bash
# omniroute-toggle.sh — Start / Stop / Toggle OmniRoute (port 20128 + combos-proxy 20129)
set -u

NODE_BIN="$(command -v node || echo "$HOME/.local/node/bin/node")"
OMNI_BIN="${OMNI_BIN:-$HOME/.local/lib/node_modules/omniroute/bin/omniroute.mjs}"
COMBOS_SVC="omniroute-combos-proxy.service"
OMNI_LOG="/tmp/omniroute.log"

GREEN="\033[1;32m"
YELLOW="\033[1;33m"
RED="\033[1;31m"
CYAN="\033[1;36m"
BOLD="\033[1m"
RESET="\033[0m"

port_pids() {
  local port="$1"
  ss -tlnp 2>/dev/null | awk -v p=":${port}" '$4 ~ p"$" {
    if (match($0, /pid=[0-9]+/)) print substr($0, RSTART+4, RLENGTH-4)
  }' | sort -u
}

omni_pids() {
  {
    port_pids 20128
    pgrep -f "/omniroute/bin/omniroute\.mjs serve" 2>/dev/null || true
    pgrep -x "omniroute" 2>/dev/null || true
  } | grep -E '^[0-9]+$' | grep -v "^$$\$" | sort -u
}

is_running() {
  [ -n "$(omni_pids)" ] || systemctl --user is-active --quiet "$COMBOS_SVC" 2>/dev/null
}

show_status() {
  local p28 p29 cstate qdepth
  p28=$(port_pids 20128 | tr '\n' ' ')
  p29=$(port_pids 20129 | tr '\n' ' ')
  cstate=$(systemctl --user is-active "$COMBOS_SVC" 2>/dev/null || true)
  [ -z "$cstate" ] && cstate="inactive"
  qdepth=$(curl -sf --max-time 1 http://127.0.0.1:11434/api/speed 2>/dev/null | python3 -c 'import sys,json; print(json.load(sys.stdin).get("queue_depth","?"))' 2>/dev/null || echo "n/a")

  echo ""
  echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
  if [ -n "$p28" ] || [ "$cstate" = "active" ]; then
    echo -e "  OmniRoute Status : ${GREEN}RUNNING${RESET}"
  else
    echo -e "  OmniRoute Status : ${RED}STOPPED${RESET}"
  fi
  echo -e "  Main Router 20128: ${p28:-stopped}"
  echo -e "  Combos Proxy 20129: ${cstate} (${p29:-no pid})"
  echo -e "  11434 Queue Depth: ${CYAN}${qdepth}${RESET}"
  echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
  echo ""
}

kill_tree() {
  local pid="$1"
  [ -z "$pid" ] && return 0
  if kill -0 "$pid" 2>/dev/null; then
    local kids
    kids=$(pgrep -P "$pid" 2>/dev/null || true)
    for k in $kids; do kill_tree "$k"; done
    kill -TERM "$pid" 2>/dev/null || true
    for _ in 1 2 3 4; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.4
    done
    kill -KILL "$pid" 2>/dev/null || true
  fi
}

stop_omni() {
  echo -e "${YELLOW}Stopping OmniRoute (20128) & combos-proxy (20129)…${RESET}"
  systemctl --user stop "$COMBOS_SVC" 2>/dev/null || true

  # Kill wrapper/parent processes first so --max-restarts cannot respawn child
  local parents
  parents=$(pgrep -f "omniroute\.mjs" 2>/dev/null | grep -v "^$$\$" || true)
  for p in $parents; do
    kill -KILL "$p" 2>/dev/null || true
  done

  local pids
  pids=$(omni_pids)
  for p in $pids; do
    kill_tree "$p"
  done
  # Clean up orphaned tray/esbuild helpers belonging to omniroute if any remain
  pkill -f "systray2/traybin/tray_linux_release" 2>/dev/null || true
  pkill -x "omniroute" 2>/dev/null || true

  # Wait briefly for ports to clear
  for _ in 1 2 3 4 5; do
    [ -z "$(port_pids 20128)" ] && [ -z "$(port_pids 20129)" ] && break
    sleep 0.4
  done
  echo -e "${GREEN}✔ OmniRoute stopped cleanly. Local Qwen 4 (11434) is free for dsh/artex/phone.${RESET}"
}

start_omni() {
  echo -e "${CYAN}▶ Starting OmniRoute combos-proxy (20129) & router (20128)…${RESET}"
  systemctl --user start "$COMBOS_SVC" 2>/dev/null || true

  if [ -n "$(omni_pids)" ]; then
    echo -e "${GREEN}✔ OmniRoute main router is already running.${RESET}"
  else
    : >> "$OMNI_LOG"
    setsid nohup "$NODE_BIN" "$OMNI_BIN" serve --no-open --tray </dev/null >>"$OMNI_LOG" 2>&1 &
    disown $! 2>/dev/null || true
    local waited=0
    while [ -z "$(port_pids 20128)" ] && [ "$waited" -lt 25 ]; do
      printf "\r  Waiting for OmniRoute on :20128… %ds" "$waited"
      sleep 1
      waited=$((waited + 1))
    done
    echo ""
  fi
  if [ -n "$(port_pids 20128)" ]; then
    echo -e "${GREEN}✔ OmniRoute started on http://127.0.0.1:20128${RESET}"
  else
    echo -e "${RED}✖ OmniRoute did not bind :20128 yet. Check ${OMNI_LOG}${RESET}"
    tail -n 12 "$OMNI_LOG" 2>/dev/null || true
    return 1
  fi
}

ACTION="${1:-menu}"
case "$ACTION" in
  --start|start)
    start_omni
    show_status
    ;;
  --stop|stop)
    stop_omni
    show_status
    ;;
  --status|status)
    show_status
    ;;
  --toggle|toggle)
    if is_running; then stop_omni; else start_omni; fi
    show_status
    ;;
  menu|*)
    show_status
    if [ -t 0 ]; then
      if is_running; then
        echo -e "${BOLD}[1 / Enter]${RESET} STOP OmniRoute   |   ${BOLD}[2]${RESET} Restart   |   ${BOLD}[Q]${RESET} Cancel"
        read -rn1 -p "> " ch
        echo ""
        case "${ch,,}" in
          ""|1|s) stop_omni; show_status ;;
          2|r) stop_omni; sleep 1; start_omni; show_status ;;
          *) exit 0 ;;
        esac
      else
        echo -e "${BOLD}[1 / Enter]${RESET} START OmniRoute   |   ${BOLD}[Q]${RESET} Cancel"
        read -rn1 -p "> " ch
        echo ""
        case "${ch,,}" in
          ""|1|s) start_omni; show_status ;;
          *) exit 0 ;;
        esac
      fi
      read -rp "Press Enter to close…" _
    fi
    ;;
esac
