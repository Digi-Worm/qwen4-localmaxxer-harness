#!/usr/bin/env bash
# install-lmx-autoperf.sh — Installs v2 automatic ROG G16 full-throttle <-> cool-idle governor
# Also ensures nvidia-powerd (115W Dynamic Boost) is installed and enabled.
set -euo pipefail

# 1. Ensure nvidia-powerd is installed & enabled (Kali ships unit/dbus in examples/)
if [ -x /usr/sbin/nvidia-powerd ] && [ ! -f /etc/systemd/system/nvidia-powerd.service ]; then
  install -m 644 /usr/share/doc/nvidia-powerd/examples/nvidia-dbus.conf /etc/dbus-1/system.d/nvidia-dbus.conf
  sed 's|ExecStart=/usr/bin/nvidia-powerd|ExecStart=/usr/sbin/nvidia-powerd|' \
    /usr/share/doc/nvidia-powerd/examples/nvidia-powerd.service > /etc/systemd/system/nvidia-powerd.service
  chmod 644 /etc/systemd/system/nvidia-powerd.service
  systemctl reload dbus || true
fi
if [ -f /etc/systemd/system/nvidia-powerd.service ]; then
  systemctl daemon-reload
  systemctl enable --now nvidia-powerd || true
fi

# 2. Install v2 lmx-autoperf.sh daemon
cat > /usr/local/bin/lmx-autoperf.sh <<'EOF'
#!/usr/bin/env bash
set -u
PORT="${LMX_PORT:-3982}"
UI_PORT="${CHAT_PORT:-3990}"
LINGER=20
TICK=1
STATE_FILE="/tmp/lmx-autoperf-state"

MAXGFX=$(nvidia-smi --query-gpu=clocks.max.graphics --format=csv,noheader,nounits 2>/dev/null | head -1)
[ -z "${MAXGFX:-}" ] && MAXGFX=3105

find_asus_hwmon() {
  for h in /sys/class/hwmon/hwmon*; do
    if [ -r "$h/name" ] && [ "$(cat "$h/name" 2>/dev/null)" = "asus" ]; then
      echo "$h"
      return 0
    fi
  done
  echo ""
}

ASUS_HWMON="$(find_asus_hwmon)"

set_cpu_epp() {
  local gov="$1"
  local epp="$2"
  for g in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
    [ -w "$g" ] && echo "$gov" > "$g" 2>/dev/null || true
  done
  for e in /sys/devices/system/cpu/cpu*/cpufreq/energy_performance_preference; do
    [ -w "$e" ] && echo "$epp" > "$e" 2>/dev/null || true
  done
}

set_fans_max() {
  [ -z "$ASUS_HWMON" ] && ASUS_HWMON="$(find_asus_hwmon)"
  [ -z "$ASUS_HWMON" ] && return 0
  for p in pwm1_enable pwm2_enable pwm3_enable; do
    [ -w "$ASUS_HWMON/$p" ] && echo 0 > "$ASUS_HWMON/$p" 2>/dev/null || true
  done
}

set_fans_auto() {
  [ -z "$ASUS_HWMON" ] && ASUS_HWMON="$(find_asus_hwmon)"
  [ -z "$ASUS_HWMON" ] && return 0
  for p in pwm1_enable pwm2_enable pwm3_enable; do
    [ -w "$ASUS_HWMON/$p" ] && echo 2 > "$ASUS_HWMON/$p" 2>/dev/null || true
  done
}

write_state() {
  printf '%s %s\n' "$1" "$(date +%s)" > "${STATE_FILE}.tmp" 2>/dev/null && mv -f "${STATE_FILE}.tmp" "$STATE_FILE" 2>/dev/null || true
}

set_perf() {
  [ -w /sys/firmware/acpi/platform_profile ] && echo performance > /sys/firmware/acpi/platform_profile 2>/dev/null || true
  [ -w /sys/devices/platform/asus-nb-wmi/throttle_thermal_policy ] && echo 1 > /sys/devices/platform/asus-nb-wmi/throttle_thermal_policy 2>/dev/null || true
  [ -w /sys/devices/system/cpu/intel_pstate/hwp_dynamic_boost ] && echo 1 > /sys/devices/system/cpu/intel_pstate/hwp_dynamic_boost 2>/dev/null || true
  set_cpu_epp performance performance
  set_fans_max
  systemctl is-active --quiet nvidia-powerd 2>/dev/null || systemctl start nvidia-powerd 2>/dev/null || true
  nvidia-smi -lgc "1500,${MAXGFX}" >/dev/null 2>&1 || true
  for d in /sys/class/powercap/intel-rapl:0 /sys/class/powercap/intel-rapl-mmio:0; do
    [ -w "$d/constraint_0_power_limit_uw" ] && echo 55000000 > "$d/constraint_0_power_limit_uw" 2>/dev/null || true
    [ -w "$d/constraint_1_power_limit_uw" ] && echo 75000000 > "$d/constraint_1_power_limit_uw" 2>/dev/null || true
  done
  write_state "FULL_THROTTLE"
}

set_balanced() {
  [ -w /sys/firmware/acpi/platform_profile ] && echo balanced > /sys/firmware/acpi/platform_profile 2>/dev/null || true
  [ -w /sys/devices/platform/asus-nb-wmi/throttle_thermal_policy ] && echo 0 > /sys/devices/platform/asus-nb-wmi/throttle_thermal_policy 2>/dev/null || true
  [ -w /sys/devices/system/cpu/intel_pstate/hwp_dynamic_boost ] && echo 0 > /sys/devices/system/cpu/intel_pstate/hwp_dynamic_boost 2>/dev/null || true
  set_cpu_epp powersave balance_performance
  set_fans_auto
  nvidia-smi -rgc >/dev/null 2>&1 || true
  for d in /sys/class/powercap/intel-rapl:0 /sys/class/powercap/intel-rapl-mmio:0; do
    [ -w "$d/constraint_0_power_limit_uw" ] && echo 45000000 > "$d/constraint_0_power_limit_uw" 2>/dev/null || true
    [ -w "$d/constraint_1_power_limit_uw" ] && echo 60000000 > "$d/constraint_1_power_limit_uw" 2>/dev/null || true
  done
  write_state "IDLE_BALANCED"
}

check_active() {
  # Check 1: LocalMaxxer bridge processing slot on 3982
  local slots busy=0
  slots=$(curl -s -m 0.8 "http://127.0.0.1:${PORT}/slots" 2>/dev/null || true)
  if [ -n "$slots" ]; then
    case "$slots" in
      *'"is_processing": true'*|*'"is_processing":true'*) busy=1 ;;
    esac
  fi
  # Check 2: Agent UI v2.2 active multi-step run on 3990 (keeps throttle up across tool calls)
  if [ "$busy" -eq 0 ]; then
    local ui
    ui=$(curl -s -m 0.8 "http://127.0.0.1:${UI_PORT}/api/health" 2>/dev/null || true)
    if [ -n "$ui" ]; then
      case "$ui" in
        *'"active_agent": true'*|*'"active_agent":true'*) busy=1 ;;
      esac
    fi
  fi
  echo "$busy"
}

trap 'set_balanced; exit 0' INT TERM

boosted=0
last_active=0
set_balanced
logger -t lmx-autoperf "v2 started (port=$PORT, ui=$UI_PORT, linger=${LINGER}s, tick=${TICK}s, maxgfx=${MAXGFX}MHz, hwmon=${ASUS_HWMON:-none})"

while true; do
  busy=$(check_active)
  pid=$(pgrep -x lmx-engine 2>/dev/null | head -1 || true)
  now=$(date +%s)

  if [ "${busy:-0}" -ge 1 ]; then
    if [ "$boosted" -ne 1 ]; then
      set_perf
      logger -t lmx-autoperf "ACTIVE: FULL THROTTLE (max fans + perf + HWP boost + 55W/75W CPU + 115W GPU)"
      boosted=1
    fi
    if [ -n "${pid:-}" ]; then
      renice -n -5 -p "$pid" >/dev/null 2>&1 || true
      ionice -c 2 -n 2 -p "$pid" >/dev/null 2>&1 || true
    fi
    last_active=$now
  else
    if [ -n "${pid:-}" ]; then
      renice -n 0 -p "$pid" >/dev/null 2>&1 || true
    fi
    # Revert immediately if engine stopped, otherwise wait LINGER seconds of idle
    if [ "$boosted" -eq 1 ]; then
      if [ -z "${pid:-}" ] || [ $((now - last_active)) -ge "$LINGER" ]; then
        set_balanced
        logger -t lmx-autoperf "IDLE: reverted to BALANCED (auto fans + 45W/60W CPU + auto GPU clocks)"
        boosted=0
      fi
    fi
  fi
  sleep "$TICK"
done
EOF
chmod 755 /usr/local/bin/lmx-autoperf.sh

# 3. Ensure systemd unit is enabled & restarted cleanly
cat > /etc/systemd/system/lmx-autoperf.service <<'EOF'
[Unit]
Description=Automatic ROG G16 full-throttle/cool-idle governor for LocalMaxxer Qwen 4
After=multi-user.target nvidia-powerd.service

[Service]
Type=simple
ExecStart=/usr/local/bin/lmx-autoperf.sh
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

# Disable legacy llama.cpp autoscale if present
systemctl disable --now qwen4-autoscale.service 2>/dev/null || true
systemctl daemon-reload
systemctl enable lmx-autoperf.service
systemctl restart lmx-autoperf.service
sleep 1
systemctl is-active nvidia-powerd.service lmx-autoperf.service
