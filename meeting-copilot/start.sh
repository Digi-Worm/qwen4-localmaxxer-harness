#!/usr/bin/env bash
set -u
APP="$HOME/meeting-copilot/app.py"
URL="http://127.0.0.1:3995"
LOG="/tmp/meeting-copilot.log"

if curl -sf --max-time 2 "${URL}/api/health" >/dev/null 2>&1; then
  echo "Meeting Copilot already running on ${URL}"
else
  # Ensure local Qwen 4 is started if offline
  if ! curl -sf --max-time 2 http://127.0.0.1:3982/health >/dev/null 2>&1; then
    echo "Starting Local Qwen 4 stack first…"
    "$HOME/scripts/qwen4-oneclick.sh" --start --no-open || true
  fi
  : >> "$LOG"
  setsid nohup /usr/bin/python3 -u "$APP" </dev/null >>"$LOG" 2>&1 &
  disown $! 2>/dev/null || true
  for _ in $(seq 1 15); do
    curl -sf --max-time 1 "${URL}/api/health" >/dev/null 2>&1 && break
    sleep 0.5
  done
fi

LAN_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')
echo "Desktop URL: ${URL}"
echo "Phone URL  : http://${LAN_IP:-127.0.0.1}:3995"
if [ -n "${DISPLAY:-}" ] && command -v xdg-open >/dev/null 2>&1; then
  nohup xdg-open "${URL}" >/dev/null 2>&1 </dev/null &
fi
