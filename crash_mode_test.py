"""Unit test for bot/crash_mode.py (no network).   python3 crash_mode_test.py   (under 1 second)"""
import sys
sys.path.insert(0, "bot")
import crash_mode as cm

c = cm.Crash()
t = 1_000_000.0
# quiet market: no trigger
for i in range(30):
    assert c.note(1460 - i * 0.5, t + i * 60) is None
assert not c.active(t + 1800)
# sudden 6% fall within 10 minutes -> ON
t2 = t + 1800
msg = None
for i in range(10):
    msg = c.note(1445 * (1 - 0.006 * (i + 1)), t2 + i * 60) or msg
assert msg and "CRASH MODE ON" in msg, msg
assert c.active(t2 + 600)
# limits while on
import time
c.on_until = time.time() + 3600   # make active() true for the helpers that use the real clock
assert c.day_budget(1600) == 5000 and c.wallet_floor(0.002) == 0.0005 and c.streak_cap(15) == 15
# 14 losses: still on; 15th loss with no win -> early stop
for i in range(14):
    assert c.result(False) is None
off = c.result(False)
assert off and "early stop" in off and not c.active()
assert c.day_budget(1600) == 1600 and c.wallet_floor(0.002) == 0.002
# same crash continuing does not re-trigger during the quiet period
assert c.note(1300, time.time()) is None
# a crash where we win once: streak cap rises to 30
c2 = cm.Crash(); c2.on_until = time.time() + 3600
c2.result(True)
for i in range(20):
    assert c2.result(False) is None
assert c2.streak_cap(15) == 30
print("crash mode test PASS")
