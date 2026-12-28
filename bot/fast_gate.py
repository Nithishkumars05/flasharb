"""Fast gate (v9): reacts to a pushed price update WITHOUT waiting for a full network re-check.

The push feed delivers the new Chainlink answer inside the log itself (AnswerUpdated: topic 1 = new price).
From the ratio new/old of that feed we estimate every exposed account's new health factor in memory
(Aave: from the pre-built per-asset balances; Morpho: health is proportional to the oracle price).
Only accounts estimated at or below the line (plus a small margin) get a tiny on-chain confirm read and go
straight to planning. The old full re-check still runs alongside as the safety net, so nothing it would catch
is lost; the gate only gets there sooner. Nothing is ever sent on an estimate alone: the confirm read and the
plan's own simulation both happen on-chain first.
"""
import asyncio
import time

from web3 import Web3

ANSWER_UPDATED = Web3.keccak(text="AnswerUpdated(int256,uint256,uint256)").hex().removeprefix("0x").lower()


def _hex(x) -> str:
    return (x.hex() if isinstance(x, (bytes, bytearray)) else str(x)).removeprefix("0x").lower()


class FastGate:
    def __init__(self, bot, V):
        self.b, self.V = bot, V
        self.eps = V.C.env("V2_GATE_EPS", 0.005, float)          # confirm anything estimated below 1 + eps
        self.audit = V.C.env("V2_GATE_AUDIT", 0, int)            # 1 = compare estimates with the full check (testing)
        self.on = V.C.env("V2_GATE", 1, int)
        self.last: dict[str, int] = {}          # aggregator -> last answer seen
        self.pending: dict[str, int] = {}       # aggregator -> new answer, not yet processed
        self.asset_of: dict[str, set] = {}      # aggregator -> Aave assets whose price uses it
        self.runs = self.cands = self.hits = 0
        self.decide_ms: list[float] = []
        self.confirm_ms: list[float] = []
        self.est: dict = {}                     # audit: key -> estimated hf
        self.err: list[float] = []
        self.near: dict = {}                    # Morpho market -> positions near the line (rebuilt every 20 s)
        self.near_t = 0.0
        self.busy = False                       # True while a candidate's confirm read is in flight
        self.direct_hits = 0

    # ------------------------------------------------------------------ inputs
    def note(self, lg) -> bool:
        """Called for every pushed log. Returns True if it carried a readable new price."""
        topics = lg.get("topics") or []
        if len(topics) < 2 or _hex(topics[0]) != ANSWER_UPDATED:
            return False
        v = int(_hex(topics[1]), 16)
        if v >= 2 ** 255:
            v -= 2 ** 256
        if v <= 0:
            return False
        self.pending[Web3.to_checksum_address(lg["address"])] = v
        return True

    async def seed(self, feeds):
        """Starting answers for every feed, so the very first push already has a ratio."""
        b, w3 = self.b, self.b.w3
        feeds = list(feeds)
        for k in range(0, len(feeds), 200):
            chunk = feeds[k:k + 200]
            r = await self.V.multicall(w3, [(f, self.V.enc(w3, "latestAnswer()")) for f in chunk])
            for f, x in zip(chunk, r):
                w = self.V.dec_words(x, 1)
                if w and 0 < w[0] < 2 ** 255:
                    self.last[f] = w[0]

    def set_asset_feeds(self, per_asset: dict):
        self.asset_of = {}
        for a, contracts in per_asset.items():
            for c in contracts:
                self.asset_of.setdefault(c, set()).add(a)

    # ------------------------------------------------------------------ estimate
    def ratios(self) -> dict:
        out = {}
        for f, v in self.pending.items():
            old = self.last.get(f)
            if old:
                out[f] = v / old
            self.last[f] = v
        self.pending = {}
        return {f: r for f, r in out.items() if r != 1.0}

    def aave_candidates(self, rat: dict) -> list:
        b = self.b
        amul = {}
        for f, r in rat.items():
            for a in self.asset_of.get(f, ()):
                amul[a] = amul.get(a, 1.0) * r
        if not amul or not b.prices:
            return []
        out = []
        for u, e in b.prepared.items():
            st = b.users.get(u)
            if not st or st["debt"] < self.V.MIN_DEBT_USD or st["hf"] < 1.0:
                continue                        # already under the line: the normal path owns it
            bal = e["bal"]
            if not any(a in amul for a in bal):
                continue
            cv0 = cv1 = dv0 = dv1 = 0.0
            for a, (c, d) in bal.items():
                m = b.meta.get(a)
                p = b.prices.get(a, 0)
                if not m or not p:
                    continue
                unit = p / 10 ** m["decimals"]
                k = amul.get(a, 1.0)
                if c and (e["bits"] >> (2 * m["id"] + 1)) & 1:
                    v = c * unit * m.get("lt", 0.8)
                    cv0 += v
                    cv1 += v * k
                if d:
                    v = d * unit
                    dv0 += v
                    dv1 += v * k
            if not dv0 or not cv0 or not dv1:
                continue
            est = st["hf"] * (cv1 / dv1) / (cv0 / dv0)
            if self.audit:
                self.est[("A", u)] = est
            if est < 1.0 + self.eps:
                out.append((u, est, st["debt"] * dv1 / dv0, st.get("coll", 0) * cv1 / cv0 if cv0 else 0))
        return out

    def morpho_candidates(self, rat: dict) -> list:
        ms = self.b.ms
        if not ms or not getattr(ms, "roles", None):
            return []
        mmul = {}
        for mid, (base, quote) in ms.roles.items():
            k = 1.0
            for f in base:
                k *= rat.get(f, 1.0)
            for f in quote:
                k /= rat.get(f, 1.0)
            if k != 1.0:
                mmul[mid] = k
        if not mmul:
            return []
        now = time.time()
        out = []
        nr = self.b.noroute
        for mid, k in mmul.items():
            for key in self.near.get(mid, ()):
                s = ms.pos.get(key)
                if not s or s["hf"] < 1.0 or now < nr.get(("M", key), (0, 0))[0]:
                    continue                    # already under the line: the normal path (and parking) owns it
                est = s["hf"] * k
                if self.audit:
                    self.est[("M", key)] = est
                if est < 1.0 + self.eps:
                    out.append(key)
        return out

    def reindex(self):
        """Morpho positions near the line, per market, so a price push scans dozens of positions, not 196,000.
        Rebuilt every 20 s AFTER a decision, never on the race path."""
        ms = self.b.ms
        if not ms or time.time() - self.near_t < 20:
            return
        near = {}
        for key, s in ms.pos.items():
            if 1.0 <= s["hf"] < 1.3 and s["debt"] >= self.V.MIN_DEBT_USD:
                near.setdefault(key[0], []).append(key)
        self.near, self.near_t = near, time.time()

    # ------------------------------------------------------------------ run (one per pushed block)
    async def run(self, t_trig: float, w3, ev=None):
        """ev is set the moment the gate has decided, so the full check starts right after (not before) it."""
        try:
            await self._run(t_trig, w3, ev)
        except Exception as e:                   # never let the gate disturb the normal path
            print(f"  gate error: {str(e)[:100]}")
        finally:
            self.busy = False
            if ev:
                ev.set()

    async def _run(self, t_trig: float, w3, ev=None):
        if not self.on:
            self.pending = {}
            return
        await asyncio.sleep(0.001)               # let the other logs of the same block arrive
        rat = self.ratios()
        if not rat:
            return
        self.runs += 1
        if self.audit:
            self.est = {}
        a_c = self.aave_candidates(rat)
        m_c = self.morpho_candidates(rat)
        self.decide_ms = (self.decide_ms + [1000 * (time.perf_counter() - t_trig)])[-200:]
        self.busy = bool(a_c or m_c)
        if ev:
            ev.set()                             # decided: the full check may start now (or wait if busy)
        if not a_c and not m_c:
            self.reindex()
            return
        self.cands += len(a_c) + len(m_c)
        jobs = []
        sure = [c for c in a_c if c[1] < 1.0 - self.eps][:20]   # clearly under: go straight to the simulation
        unsure = [c[0] for c in a_c if c not in sure][:60]        # borderline: tiny confirm read first (as before)
        for c in sure:
            jobs.append(self.direct(c, w3, t_trig))
        if unsure:
            jobs.append(self.b.check(unsure, w3=w3, t_trig=t_trig))
        if m_c:
            jobs.append(self.b.ms.check(m_c[:60], w3=w3, t_trig=t_trig))
        before = len(self.b.seen) + (len(self.b.ms.seen) if self.b.ms else 0)
        await asyncio.gather(*jobs, return_exceptions=True)
        self.busy = False
        after = len(self.b.seen) + (len(self.b.ms.seen) if self.b.ms else 0)
        self.hits += max(0, after - before)
        self.confirm_ms = (self.confirm_ms + [1000 * (time.perf_counter() - t_trig)])[-200:]
        self.reindex()

    async def direct(self, c, w3, t_trig):
        """Aave only, estimate clearly below 1: skip the confirm read and plan at once. The trade simulation itself
        is the confirmation (a liquidation of a healthy account reverts), and nothing is sent without it. If it finds
        nothing, the position is NOT parked (the estimate may be early) and the normal confirm path checks it."""
        b = self.b
        u, est, debt_usd, coll_usd = c
        t = time.time()
        if t - b.seen.get(u, 0) <= 2 or not b.nr_ok(("A", u), t):
            return
        b.seen[u] = t
        prev = b.noroute.get(("A", u))
        plan = await b.plan(u, est, debt_usd, coll_usd, "latest", w3)
        if plan:
            self.direct_hits += 1
            return await b.act(plan, est, debt_usd, "latest", t_trig)
        if prev is None:
            b.noroute.pop(("A", u), None)
        else:
            b.noroute[("A", u)] = prev
        b.seen.pop(u, None)
        await b.check([u], w3=w3, t_trig=t_trig)

    def audit_after_full_check(self):
        """Testing only: how far were the estimates from the real health factors the full check then read?"""
        if not self.audit or not self.est:
            return
        b = self.b
        for (kind, key), est in self.est.items():
            real = b.users.get(key, {}).get("hf") if kind == "A" else (b.ms.pos.get(key, {}).get("hf") if b.ms else None)
            if real and real < 5:
                self.err.append(abs(est - real) / real)
        self.err = self.err[-2000:]
        self.est = {}

    def status(self) -> str:
        med = lambda xs: sorted(xs)[len(xs) // 2]
        s = f"gate {self.runs} runs"
        if self.decide_ms:
            s += f", decides in {med(self.decide_ms):.1f} ms"
        if self.confirm_ms:
            s += f", confirm {med(self.confirm_ms):.0f} ms"
        s += f", candidates {self.cands}, hits {self.hits}, direct {self.direct_hits}"
        if self.err:
            e = sorted(self.err)
            s += f", est error median {100 * med(e):.3f}% / 95th {100 * e[int(len(e) * 0.95)]:.3f}% (n {len(e)})"
        return s
