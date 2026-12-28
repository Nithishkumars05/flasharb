FlashArb Phase 0: SVR / Atlas shadow bidder
==========================================
What it is: a read-only listener on Chainlink's SVR liquidation auctions for Base. For every auction it works out
which loans the new price makes liquidatable, what they are worth, and what we WOULD bid. It never bids, never
signs, never sends a transaction, needs no deposit, and doesn't touch the live bot.

Files
  svr_shadow.py            the listener (runs as svr-shadow.service)
  svr_score.py             scorecard: our would-be bids vs what real winners paid (run daily)
  stress_test.py           updated: saves market details; "--snapshot" refreshes the loan snapshot only
  deploy/*.service, *.timer systemd units (shadow service; snapshot refresh every 6 h)
  setup_svr_shadow.sh      installer (run once on the server, ~10-12 min)

Outputs (in ~/flasharb/logs)
  svr_raw_YYYY-MM-DD.jsonl  every message from the auction feed, as sent
  svr_shadow.jsonl          one line per analysed auction
  stress_loans.json         loan snapshot (refreshed every 6 h)

Daily routine
  .venv/bin/python svr_score.py --hours 24
  Key number: EDGE = our break-even bid - winner's bid. Positive edges, repeatedly, are the go signal for Phase 1.

Stop it any time:  sudo systemctl disable --now svr-shadow.service svr-snapshot.timer
Server load: Nice=10 and a 350 MB memory cap (snapshot: Nice=19, 450 MB cap), so the live bot keeps priority.
