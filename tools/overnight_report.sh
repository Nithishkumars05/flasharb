#!/usr/bin/env bash
# Overnight report for the FlashArb bot.
# Run on your laptop:  bash overnight_report.sh        (last 12 h)
#                      bash overnight_report.sh 24     (last 24 h)
# Takes about 30-60 seconds (most of it is the liquidation scan on public nodes).
# API keys are masked in the output, so it is safe to paste.

H="${1:-12}"

ssh flasharb-us "H=$H bash -s" <<'REMOTE' | sed -E 's/alch_[A-Za-z0-9_-]+/alch_***/g; s#(quiknode\.pro/)[A-Za-z0-9]+#\1***#g'
cd ~/flasharb
J() { journalctl -u flasharb --since "-${H} hours" --no-pager; }

echo "================ FLASHARB OVERNIGHT REPORT (last ${H} h) ================"
echo "Now (IST): $(TZ=Asia/Kolkata date '+%d %b %H:%M')"
echo

echo "--- 1. Service health ---"
echo "Service:          $(systemctl is-active flasharb)"
echo "Running since:    $(systemctl show -p ActiveEnterTimestamp --value flasharb) (server time, UTC)"
echo "Starts/stops in window: $(J | grep -cE 'Started|Stopped|Stopping')   (0 = no restarts)"
echo "Server load:     $(cut -d' ' -f1-3 /proc/loadavg)"
free -m | awk 'NR==2{printf "Memory used:      %s MB of %s MB\n",$3,$2} NR==3{printf "Swap used:        %s MB of %s MB\n",$3,$2}'
df -h / | awk 'NR==2{print "Disk used:        "$3" of "$2" ("$5")"}'
echo

echo "--- 2. Status, one line per hour (time shown is IST) ---"
J | grep -o '\[status [0-9:]*\].*' | awk -F'[ :]' '{h=$2; if (h!=last) {print; last=h}}'
echo

echo "--- 3. Trades, wins, losses, limits ---"
T=$(J | grep -E 'SENT|WIN|LOST|not sent|overall stop')
if [ -z "$T" ]; then echo "None (no trades attempted, Rs 0 spent)"; else echo "$T" | tail -20; fi
echo

echo "--- 4. Errors ---"
echo "Tracebacks:          $(J | grep -c Traceback)"
echo "429 rate-limit hits: $(J | grep -c '429')"
echo "Other error lines:   $(J | grep -iE 'error|exception' | grep -vc '429')"
J | grep -iE 'traceback|error|exception' | tail -5
echo

echo "--- 5. Price feed connections (push feeds) ---"
J | grep -iE 'push feed|disconnect|reconnect|websocket' | tail -8
echo "(lines above = connects/reconnects; few or none is good)"
echo

echo "--- 6. Near misses: underwater loans with no profitable route, by token ---"
NM=$(J | grep -o 'HF [0-9.]* [^ ]* [^ :]*' | awk '{print $4}' | sort | uniq -c | sort -rn | head -12)
if [ -z "$NM" ]; then echo "None"; else echo "$NM"; fi
echo

echo "--- 7. Real liquidations on Base vs our bot ---"
.venv/bin/python missed_liqs.py --hours "$H" 2>&1 | tail -25
echo
echo "================ END ================"
REMOTE
