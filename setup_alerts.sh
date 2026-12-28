#!/bin/bash
# Installs the FlashArb email alerts as a timer (every 2 minutes). Run once on the server: bash setup_alerts.sh
set -e
cat > /etc/systemd/system/flasharb-alerts.service <<'U'
[Unit]
Description=FlashArb email alerts
[Service]
Type=oneshot
WorkingDirectory=/root/flasharb
ExecStart=/root/flasharb/.venv/bin/python /root/flasharb/alert_mailer.py
U
cat > /etc/systemd/system/flasharb-alerts.timer <<'U'
[Unit]
Description=FlashArb email alerts every 2 minutes
[Timer]
OnBootSec=2min
OnUnitActiveSec=2min
[Install]
WantedBy=timers.target
U
systemctl daemon-reload
systemctl enable --now flasharb-alerts.timer
systemctl list-timers flasharb-alerts.timer --no-pager
echo "Alerts installed."
