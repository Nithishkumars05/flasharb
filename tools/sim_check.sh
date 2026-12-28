#!/usr/bin/env bash
# sim_check.sh - is the shadow bidder's full simulation working on real auctions?
# Run on your laptop:  bash sim_check.sh          (checks since the last svr-shadow restart)
#                      bash sim_check.sh 24       (checks the last 24 hours instead)
# Takes about 3-5 seconds. Read-only: changes nothing on the server.
HOURS="${1:-}"
ssh flasharb-us "HOURS='$HOURS' bash -s" <<'EOF'
cd ~/flasharb || exit 1
if [ -n "$HOURS" ]; then
  SINCE=$(TZ=Asia/Kolkata date -d "-$HOURS hours" '+%Y-%m-%d %H:%M:%S')
  LABEL="last $HOURS h"
else
  START=$(systemctl show svr-shadow -p ActiveEnterTimestamp --value)
  SINCE=$(TZ=Asia/Kolkata date -d "$START" '+%Y-%m-%d %H:%M:%S')
  LABEL="since restart"
fi
echo "service: $(systemctl is-active svr-shadow) | sim at start-up: $(journalctl -u svr-shadow --no-pager | grep 'full simulation' | tail -1 | sed 's/.*full simulation/full simulation/' | cut -c1-120)"
python3 - "$SINCE" "$LABEL" <<'PY'
import sys, json
since, label = sys.argv[1], sys.argv[2]
n = d = s = old = 0
miss, done, notes, recs_live = [], [], set(), []
try:
    lines = open("logs/svr_shadow.jsonl").readlines()[-20000:]
except FileNotFoundError:
    print("no logs/svr_shadow.jsonl yet"); sys.exit()
for l in lines:
    try:
        r = json.loads(l)
    except Exception:
        continue
    if r.get("t_ist", "") < since:
        continue
    n += 1
    if r.get("mode") == "live":
        recs_live.append(r)
    deal = (r.get("max_bid_usd") or 0) > 0
    d += deal
    if r.get("sim_note"):
        notes.add(r["sim_note"])
    if "max_bid_sim_usd" in r:
        s += 1
        done.append(r)
    elif deal and r.get("mode") == "live":
        miss.append(r)
    elif deal:
        old += 1
print(f"{label} (from {since} IST): auctions {n} | with a deal {d} | simulated {s}")
mv = sorted(abs(r.get("price_move_pct") or 0) for r in recs_live)
if mv:
    nz = sum(1 for x in mv if x >= 0.001)
    print(f"price move seen by the protocols: non-zero in {nz} of {len(mv)} live auctions | median {mv[len(mv)//2]:.3f}% | "
          f"largest {mv[-1]:.3f}%  (all zero = the old bug)")
if d == 0:
    print("VERDICT: no deals yet - market calm, nothing to simulate. All fine.")
elif not miss:
    print(f"VERDICT: full simulation WORKING on every live-mode deal ({s})."
          + (f" {old} older deal(s) came from the previous version / start-up estimate - not a problem." if old else ""))
else:
    print(f"VERDICT: {len(miss)} live-mode deal(s) NOT simulated - investigate before going live."
          + (f" ({old} older deal(s) from the previous version ignored.)" if old else ""))
for r in done[-5:]:
    tops = r.get("loans") or []
    errs = sorted({o.get("sim_error", "")[:70] for o in tops if o.get("sim_error")})
    print(f"  sim {r['t_ist'][11:19]} | {r.get('n_liquidatable')} loans | break-even: quote ${r.get('max_bid_usd', 0):,.0f}"
          f" / full sim ${r.get('max_bid_sim_usd', 0):,.0f} | {r.get('sim_calls', '?')} test calls, {r.get('ms', {}).get('sim', '?')} ms"
          + (f" | errors: {'; '.join(errs)}" if errs else ""))
for r in miss[:5]:
    print(f"  NOT simulated {r['t_ist'][11:19]} | mode {r.get('mode')} | {r.get('n_liquidatable')} loans | quote ${r.get('max_bid_usd', 0):,.0f}"
          f" | note: {r.get('sim_note', 'none')}")
if notes:
    print("sim problems:", "; ".join(sorted(notes))[:300])
PY
EOF
