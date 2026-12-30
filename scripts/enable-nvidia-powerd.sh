#!/usr/bin/env bash
set -euo pipefail
install -m 644 /usr/share/doc/nvidia-powerd/examples/nvidia-dbus.conf /etc/dbus-1/system.d/nvidia-dbus.conf
sed 's|ExecStart=/usr/bin/nvidia-powerd|ExecStart=/usr/sbin/nvidia-powerd|' \
  /usr/share/doc/nvidia-powerd/examples/nvidia-powerd.service > /etc/systemd/system/nvidia-powerd.service
chmod 644 /etc/systemd/system/nvidia-powerd.service
systemctl reload dbus || true
systemctl daemon-reload
systemctl enable --now nvidia-powerd
sleep 2
systemctl is-active nvidia-powerd
nvidia-smi -q -d POWER | head -n 22
