#!/usr/bin/env bash
# qwen4-oneclick.sh — One-click all-in-one launcher for:
#   1. nvidia-powerd (RTX 4070 115W Dynamic Boost)
#   2. lmx-autoperf v2 (automatic full-throttle when active <-> cool/balanced when idle)
#   3. LocalMaxxer Qwen 4 (exact uncensored GGUF, Vulkan + DFlash2 Turbo, port 3982)
#   4. Qwen 4 Studio v3.1 AUTO (responsive mobile/laptop LAN UI + live steering, port 3990)
set -u

BRIDGE_SCRIPT="$HOME/scripts/start-qwen4-localmaxxer.sh"
UI_SCRIPT="$HOME/scripts/qwen4-lan-chat.py"
AUTOPERF_INSTALLER="$HOME/scripts/install-lmx-autoperf.sh"
BRIDGE_URL="http://127.0.0.1:3982"
UI_URL="http://127.0.0.1:3990"
BRIDGE_LOG="/tmp/qwen4-bridge.log"
UI_LOG="/tmp/qwen4-ui.log"
AGENT_LOG="/tmp/qwen4-agent.log"
BRIDGE_PID_FILE="/tmp/qwen4-bridge.pid"
UI_PID_FILE="/tmp/qwen4-ui.pid"
STATE_FILE="/tmp/lmx-autoperf-state"

NO_OPEN=0
NO_MENU=0
ACTION="start"

for arg in "$@"; do
  case "$arg" in
    --no-open) NO_OPEN=1 ;;
    --no-menu) NO_MENU=1 ;;
    --start)   ACTION="start"; NO_MENU=1 ;;
    --status)  ACTION="status"; NO_MENU=1; NO_OPEN=1 ;;
    --stop)    ACTION="stop"; NO_MENU=1; NO_OPEN=1 ;;
    --restart) ACTION="restart" ;;
    --help|-h)
      echo "Usage: $0 [--start|--status|--stop|--restart] [--no-open] [--no-menu]"
      exit 0
      ;;
  esac
done

GREEN="\033[1;32m"
CYAN="\033[1;36m"
YELLOW="\033[1;33m"
RED="\033[1;31m"
BOLD="\033[1m"
RESET="\033[0m"

get_lan_ip() {
  local ip
  ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')
  if [ -z "$ip" ]; then
    ip=$(hostname -I 2>/dev/null | awk '{print $1}')
  fi
  echo "${ip:-127.0.0.1}"
}

port_pids() {
  local port="$1"
  ss -tlnp 2>/dev/null | awk -v p=":${port}" '$4 ~ p"$" {
    if (match($0, /pid=[0-9]+/)) {
      print substr($0, RSTART+4, RLENGTH-4)
    }
  }' | sort -u
}

bridge_healthy() {
  curl -sf --max-time 2 "${BRIDGE_URL}/health" 2>/dev/null | grep -q '"status": *"ok"'
}

ui_listening() {
  curl -sf --max-time 2 "${UI_URL}/" >/dev/null 2>&1
}

ensure_power_services() {
  local need_nv=0 need_ap=0
  systemctl is-active --quiet nvidia-powerd.service 2>/dev/null || need_nv=1
  systemctl is-active --quiet lmx-autoperf.service 2>/dev/null || need_ap=1
  if [ "$need_nv" -eq 0 ] && [ "$need_ap" -eq 0 ]; then
    echo -e "${GREEN}✔ Auto-throttle (lmx-autoperf v2) & GPU boost (nvidia-powerd 115W) active${RESET}"
    return 0
  fi
  echo -e "${YELLOW}▶ Enabling auto-throttle / GPU boost services (may ask sudo password once)…${RESET}"
  if [ "$need_ap" -eq 1 ] && [ ! -f /usr/local/bin/lmx-autoperf.sh ] && [ -x "$AUTOPERF_INSTALLER" ]; then
    sudo "$AUTOPERF_INSTALLER" || true
  else
    [ "$need_nv" -eq 1 ] && sudo systemctl start nvidia-powerd.service 2>/dev/null || true
    [ "$need_ap" -eq 1 ] && sudo systemctl start lmx-autoperf.service 2>/dev/null || true
  fi
}

kill_pid_tree() {
  local pid="$1"
  [ -z "$pid" ] && return 0
  if kill -0 "$pid" 2>/dev/null; then
    local kids
    kids=$(pgrep -P "$pid" 2>/dev/null || true)
    for k in $kids; do kill -TERM "$k" 2>/dev/null || true; done
    kill -TERM "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.5
    done
    for k in $kids; do kill -KILL "$k" 2>/dev/null || true; done
    kill -KILL "$pid" 2>/dev/null || true
  fi
}

stop_services() {
  echo -e "${YELLOW}Stopping Qwen 4 Agent UI (3990) and LocalMaxxer Bridge (3982)…${RESET}"
  for p in $(port_pids 3990) $(cat "$UI_PID_FILE" 2>/dev/null || true); do
    kill_pid_tree "$p"
  done
  rm -f "$UI_PID_FILE"

  for p in $(port_pids 3982) $(cat "$BRIDGE_PID_FILE" 2>/dev/null || true); do
    kill_pid_tree "$p"
  done
  rm -f "$BRIDGE_PID_FILE"

  if pgrep -x lmx-engine >/dev/null 2>&1; then
    pkill -TERM -x lmx-engine 2>/dev/null || true
    sleep 1
    pkill -KILL -x lmx-engine 2>/dev/null || true
  fi
  echo -e "${GREEN}✔ Stopped. GPU VRAM freed & auto-throttle drops back to cool/balanced automatically.${RESET}"
}

start_services() {
  # 1. Ensure automatic GPU Dynamic Boost + auto full-throttle/idle governor are active
  ensure_power_services

  # Warn if legacy llama.cpp user service is running and competing for VRAM
  if systemctl --user is-active --quiet qwen4-local.service 2>/dev/null; then
    echo -e "${RED}Warning: legacy qwen4-local.service is active and competing for VRAM.${RESET}"
    echo -e "Run: systemctl --user stop qwen4-local.service"
  fi

  # 2. Start LocalMaxxer Bridge + Vulkan Engine on 127.0.0.1:3982
  if bridge_healthy; then
    echo -e "${GREEN}✔ LocalMaxxer bridge already running on ${BRIDGE_URL}${RESET}"
  elif [ -n "$(port_pids 3982)" ]; then
    echo -e "${YELLOW}… LocalMaxxer bridge is loading on 3982, waiting for ready…${RESET}"
  else
    echo -e "${CYAN}▶ Starting LocalMaxxer Qwen 4 (Vulkan + DFlash2 Turbo, 32K ctx, max hot experts)…${RESET}"
    : > "$BRIDGE_LOG"
    setsid nohup "$BRIDGE_SCRIPT" </dev/null >>"$BRIDGE_LOG" 2>&1 &
    local bpid=$!
    echo "$bpid" > "$BRIDGE_PID_FILE"
    disown "$bpid" 2>/dev/null || true
  fi

  local waited=0
  while ! bridge_healthy; do
    if [ -f "$BRIDGE_PID_FILE" ]; then
      local bp
      bp=$(cat "$BRIDGE_PID_FILE" 2>/dev/null || true)
      if [ -n "$bp" ] && [ -z "$(port_pids 3982)" ] && ! kill -0 "$bp" 2>/dev/null; then
        echo -e "${RED}✖ LocalMaxxer bridge exited unexpectedly! Last log lines:${RESET}"
        tail -n 20 "$BRIDGE_LOG" 2>/dev/null || true
        return 1
      fi
    fi
    if [ "$waited" -ge 150 ]; then
      echo -e "${RED}✖ Timed out waiting for LocalMaxxer bridge after 150s.${RESET}"
      tail -n 20 "$BRIDGE_LOG" 2>/dev/null || true
      return 1
    fi
    printf "\r  Loading Qwen 4 + DFlash2 into RTX 4070 VRAM… %ds" "$waited"
    sleep 2
    waited=$((waited + 2))
  done
  [ "$waited" -gt 0 ] && printf "\r%-60s\r" " "
  echo -e "${GREEN}✔ LocalMaxxer engine ready on ${BRIDGE_URL}${RESET}"

  # 3. Start Autonomous Agent UI v2.2 on 0.0.0.0:3990
  if ui_listening; then
    echo -e "${GREEN}✔ Agent UI already running on port 3990${RESET}"
  else
    echo -e "${CYAN}▶ Starting Autonomous Agent LAN UI (v2.2 AUTO)…${RESET}"
    : > "$UI_LOG"
    setsid nohup /usr/bin/python3 -u "$UI_SCRIPT" </dev/null >>"$UI_LOG" 2>&1 &
    local upid=$!
    echo "$upid" > "$UI_PID_FILE"
    disown "$upid" 2>/dev/null || true

    local uwait=0
    while ! ui_listening; do
      if [ "$uwait" -ge 15 ]; then
        echo -e "${RED}✖ Agent UI failed to start! Last log lines:${RESET}"
        tail -n 20 "$UI_LOG" 2>/dev/null || true
        return 1
      fi
      sleep 1
      uwait=$((uwait + 1))
    done
    echo -e "${GREEN}✔ Agent UI ready on port 3990${RESET}"
  fi

  # 4. Ensure local-llm-hub (port 11434) is running so dsh & artex auto-discover Qwen 4
  if systemctl --user is-active --quiet local-llm-hub.service 2>/dev/null; then
    echo -e "${GREEN}✔ dsh/artex hub (local-llm-hub) already active on 11434${RESET}"
  elif ss -tln 2>/dev/null | grep -q ':11434 '; then
    echo -e "${GREEN}✔ Port 11434 hub already listening${RESET}"
  else
    echo -e "${CYAN}▶ Starting local-llm-hub (11434) for dsh & artex…${RESET}"
    systemctl --user start local-llm-hub.service 2>/dev/null || true
    sleep 2
  fi
}

print_dashboard() {
  local lan_ip autoperf nvpd mode profile gpow glim fans cputemp
  lan_ip=$(get_lan_ip)
  autoperf=$(systemctl is-active lmx-autoperf.service 2>/dev/null || echo "inactive")
  nvpd=$(systemctl is-active nvidia-powerd.service 2>/dev/null || echo "inactive")
  mode=$(awk '{print $1}' "$STATE_FILE" 2>/dev/null || echo "UNKNOWN")
  profile=$(cat /sys/firmware/acpi/platform_profile 2>/dev/null || echo "?")
  gpow=$(nvidia-smi --query-gpu=power.draw --format=csv,noheader 2>/dev/null | head -1)
  glim=$(nvidia-smi -q -d POWER 2>/dev/null | awk -F': ' '/Current Power Limit/{print $2; exit}')
  cputemp=$(sensors 2>/dev/null | awk '/Package id 0:/{print $4; exit}')
  fans="n/a"
  for h in /sys/class/hwmon/hwmon*; do
    if [ -r "$h/name" ] && [ "$(cat "$h/name" 2>/dev/null)" = "asus" ]; then
      fans="$(cat "$h/fan1_input" 2>/dev/null || echo '?')/$(cat "$h/fan2_input" 2>/dev/null || echo '?')/$(cat "$h/fan3_input" 2>/dev/null || echo '?') RPM"
      break
    fi
  done

  local stats
  stats=$(python3 - <<'PY'
import json, urllib.request
try:
    d = json.loads(urllib.request.urlopen("http://127.0.0.1:3990/api/health", timeout=3).read())
    vram = f"{d.get('vram_used_mib', 0)/1024:.2f}/{d.get('vram_total_mib', 0)/1024:.2f} GiB" if d.get('vram_total_mib') else "n/a"
    temp = f"{d.get('gpu_temp_c', '?')}°C"
    ctx = f"{round((d.get('context') or 0)/1024)}K"
    spd = f"{d.get('last_tok_s', 0):.1f} tok/s" if (d.get('last_tok_s') or 0) > 0 else "ready"
    ver = d.get('version', '?')
    turbo = "DFlash2 ON" if d.get('turbo') else "OFF"
    busy = "BUSY (agent active)" if (d.get('busy') or d.get('active_agent')) else "IDLE"
    print(f"UI Version : v{ver} AUTO (background-safe) · {busy}\nEngine     : Vulkan + {turbo} | ctx {ctx} | VRAM {vram} | GPU {temp}\nSpeed      : {spd} | bg tasks: {d.get('bg_tasks', 0)}")
except Exception as e:
    print(f"Status     : offline ({e})")
PY
)
  echo ""
  echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
  echo -e "${BOLD}${GREEN}  Qwen 4 Autonomous Agent — READY${RESET}"
  echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
  echo -e "  ${CYAN}Desktop UI :${RESET} http://127.0.0.1:3990"
  echo -e "  ${CYAN}Phone LAN  :${RESET} http://${lan_ip}:3990"
  echo -e "  ${CYAN}API Bridge :${RESET} http://127.0.0.1:3982/v1"
  echo -e "  ${CYAN}dsh/artex  :${RESET} http://127.0.0.1:11434/v1 ($(systemctl --user is-active local-llm-hub.service 2>/dev/null || echo 'down'))"
  echo -e "  Auto-Power : lmx-autoperf=${autoperf} | mode=${mode} | profile=${profile}"
  echo -e "  GPU Boost  : nvidia-powerd=${nvpd} | ${gpow:-?} / cap ${glim:-?}"
  echo -e "  Thermals   : CPU ${cputemp:-?} | Fans (cpu/gpu/mid) ${fans}"
  echo "$stats" | sed 's/^/  /'
  echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
  echo ""
}

open_browser() {
  if [ "$NO_OPEN" -eq 0 ] && [ -n "${DISPLAY:-}" ] && command -v xdg-open >/dev/null 2>&1; then
    nohup xdg-open "${UI_URL}" >/dev/null 2>&1 </dev/null &
  fi
}

case "$ACTION" in
  stop)
    stop_services
    exit 0
    ;;
  status)
    print_dashboard
    exit 0
    ;;
  restart)
    stop_services
    sleep 1
    start_services || { [ "$NO_MENU" -eq 0 ] && read -rp "Press Enter to close…" _; exit 1; }
    print_dashboard
    open_browser
    ;;
  start)
    start_services || {
      [ "$NO_MENU" -eq 0 ] && read -rp "Press Enter to close…" _
      exit 1
    }
    print_dashboard
    open_browser
    ;;
esac

if [ "$NO_MENU" -eq 0 ] && [ -t 0 ]; then
  while true; do
    echo -e "${BOLD}[Enter]${RESET} Keep running & close | ${BOLD}[P]${RESET} Refresh | ${BOLD}[O]${RESET} Open UI | ${BOLD}[L]${RESET} Logs | ${BOLD}[R]${RESET} Restart | ${BOLD}[S]${RESET} Stop"
    read -rn1 -p "> " choice
    echo ""
    case "${choice,,}" in
      "") exit 0 ;;
      p) print_dashboard ;;
      o) open_browser ;;
      l)
        echo -e "${CYAN}--- Recent agent + auto-throttle logs (Ctrl+C to return) ---${RESET}"
        tail -n 20 -f "$AGENT_LOG" || true
        ;;
      r)
        stop_services
        sleep 1
        start_services && print_dashboard
        ;;
      s)
        stop_services
        read -rp "Stopped. Press Enter to close…" _
        exit 0
        ;;
      *) print_dashboard ;;
    esac
  done
fi
