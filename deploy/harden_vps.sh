#!/usr/bin/env bash
# One-time hardening for a fresh Ubuntu 24.04 VPS. Run as root:  sudo bash deploy/harden_vps.sh
# Before running: make sure you can log in with an SSH KEY (password login gets disabled).
set -euo pipefail

BOT_USER=bot
apt-get update && apt-get -y upgrade
apt-get -y install ufw fail2ban unattended-upgrades chrony git curl build-essential python3-venv python3-pip

# 1) Dedicated non-sudo user that only runs the bot
id -u "$BOT_USER" >/dev/null 2>&1 || adduser --disabled-password --gecos "" "$BOT_USER"
install -d -m 700 -o "$BOT_USER" -g "$BOT_USER" /home/$BOT_USER/.ssh
if [ -f /root/.ssh/authorized_keys ]; then
  install -m 600 -o "$BOT_USER" -g "$BOT_USER" /root/.ssh/authorized_keys /home/$BOT_USER/.ssh/authorized_keys
fi

# 2) Firewall: nothing inbound except SSH. The bot only makes outbound connections.
ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
ufw --force enable

# 3) SSH: keys only. 00- prefix so it wins over 50-cloud-init.conf (sshd uses the first value it reads).
cat > /etc/ssh/sshd_config.d/00-hardening.conf <<'CONF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
MaxAuthTries 3
CONF
sshd -t && systemctl restart ssh

# 4) Automatic security updates, brute-force protection, accurate clock, IST timestamps
dpkg-reconfigure -f noninteractive unattended-upgrades
systemctl enable --now fail2ban chrony
timedatectl set-timezone Asia/Kolkata

echo "Done. Next: log in as '$BOT_USER' (ssh $BOT_USER@<server-ip>) and follow README Deliverable 5, step 3."
