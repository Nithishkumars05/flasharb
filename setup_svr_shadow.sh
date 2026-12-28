#!/usr/bin/env bash
# Phase 0 installer: run ON THE SERVER from ~/flasharb.  Takes about 10-12 minutes (mostly the first loan snapshot).
# Read-only: it never bids, signs or sends anything, and does not touch the live bot (flasharb.service).
set -e
cd ~/flasharb
echo "1/4  Installing the systemd units ..."
sudo cp deploy/svr-shadow.service deploy/svr-snapshot.service deploy/svr-snapshot.timer /etc/systemd/system/
sudo systemctl daemon-reload
echo "2/4  Taking the first loan snapshot (about 7-9 minutes, low priority, free public nodes) ..."
nice -n 19 .venv/bin/python -u stress_test.py --snapshot
echo "3/4  Listening to the live auction feed for 2 minutes as a test ..."
.venv/bin/python -u svr_shadow.py --once 120 | tail -25
echo "4/4  Starting the shadow bidder and the 6-hourly snapshot timer ..."
sudo systemctl enable --now svr-snapshot.timer svr-shadow.service
sleep 5
systemctl is-active svr-shadow.service flasharb.service
echo "Done. Watch it with:  journalctl -u svr-shadow -f    Score it daily with:  .venv/bin/python svr_score.py --hours 24"
