#!/usr/bin/env bash
# daily_check.sh - one command for the daily FlashArb test. Run on your laptop from ~/flasharb-bsc:
#   bash daily_check.sh          (last 24 h)
#   bash daily_check.sh 12       (last 12 h)
# Takes about 2-3 minutes (step 3 is the slow one). Read-only: changes nothing, sends no transactions.
# Uses free nodes only - why_missed.py is NOT run here, to save Alchemy CUs.
H="${1:-24}"
cd "$(dirname "$0")" || exit 1

echo "================ 1. HEALTH (main bot + shadow bidder) ================"
ssh flasharb-us 'echo "main bot: $(systemctl is-active flasharb) | shadow bidder: $(systemctl is-active svr-shadow) | load: $(cut -d" " -f1-3 /proc/loadavg)"
echo "main bot crashes (24 h): $(journalctl -u flasharb --since "24 hours ago" --no-pager | grep -c Traceback) | shadow crashes: $(journalctl -u svr-shadow --since "24 hours ago" --no-pager | grep -c Traceback)"
journalctl -u flasharb --no-pager -n 400 | grep "\[status" | tail -1 | cut -c1-300'

echo
echo "================ 2. FULL SIMULATION CHECK (last $H h) ================"
bash sim_check.sh "$H"

echo
echo "================ 3. SCORECARD: auction winners vs our shadow bids (last $H h) ================"
ssh flasharb-us "cd ~/flasharb && timeout 600 .venv/bin/python svr_score.py --hours $H 2>&1 | tail -n 60"

echo
echo "================ DONE ================"
