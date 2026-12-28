#!/usr/bin/env bash
# v7_check.sh - is the shadow bidder listening on time? (works for v7, v8 and later)  Run on your laptop:  bash v7_check.sh
# Looks only at auctions analysed since the LAST restart. Takes about 3 seconds. Read-only.
ssh flasharb-us 'cd ~/flasharb
START=$(date -d "$(systemctl show svr-shadow -p ActiveEnterTimestamp --value)" +%s)
echo "--- start-up since the last restart (want: health measured, simulation ON, live mode ready, connected) ---"
journalctl -u svr-shadow --since "@$START" --no-pager | grep -E "health of every|simulation|live mode|connected" | tail -4 | cut -c1-200
tail -n 1000 logs/svr_shadow.jsonl | python3 -c "
import sys, json
start = float(sys.argv[1])
q = []
for l in sys.stdin:
    if \"queue_ms\" not in l:
        continue
    r = json.loads(l)
    if r.get(\"t\", 0) >= start:
        q.append(r)
print(\"--- speed (auctions since the last restart) ---\")
print(\"auctions analysed:\", len(q))
if q:
    s = sorted(r[\"done_ms\"] for r in q)
    rd = sorted((r.get(\"ms\") or {}).get(\"read\", 0) for r in q)
    print(f\"ready within: median {s[len(s)//2]} ms | slowest {s[-1]} ms | reading loans: median {rd[len(rd)//2]} ms\")
    print(\"VERDICT:\", \"GOOD - analysed fast enough (under ~2 s)\" if s[len(s)//2] < 2000 else \"SLOW - investigate\")
else:
    print(\"VERDICT: still starting up (it catches up on 3 days of borrowers and measures every loan) - run again in 5 minutes\")
" "$START"'
