"""One-time index of every Morpho Blue borrower on Base (from Borrow events), so the bot knows whom to watch.

    .venv/bin/python morpho_index.py          # about 30-70 min the first time; later runs only add new blocks

Free public nodes only: no Alchemy, no key, no money. Safe next to the bot. Resumable (Ctrl+C saves progress).
Output: gate-base-24h/morpho_borrowers.json  ->  {"head": last block scanned, "pairs": {market_id: [borrowers]}}
The bot reads it at start and then keeps it up to date by itself.
"""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from web3 import Web3

MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
START = 10_000_000                      # safely before Morpho Blue reached Base
PUBLIC = ["https://base-rpc.publicnode.com", "https://base.api.pocket.network",
          "https://rpc.degenprotocol.io/base", "https://rpc.nodeflare.app/base/public"]
CHUNK, MIN_SPLIT = 10_000, 250
TOO_BIG = ("too many", "limit", "exceed", "range", "response size", "10000", "query returned more")
TOPIC = "0x" + Web3.keccak(text="Borrow(bytes32,address,address,address,uint256,uint256)").hex().removeprefix("0x")
GATE = Path("gate-base-24h")
STATE = GATE / "morpho_index_state.json"
OUT = GATE / "morpho_borrowers.json"
_local = threading.local()


def post(url, method, params, timeout=25):
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
    r = _local.s.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=timeout)
    if r.status_code == 429:
        raise RuntimeError("rate limited 429")
    r.raise_for_status()
    j = r.json()
    if "error" in j:
        raise RuntimeError(str(j["error"])[:200])
    return j["result"]


def fetch(a, b, idx):
    errors = []
    for k in range(len(PUBLIC) * 2):
        try:
            logs = post(PUBLIC[(idx + k) % len(PUBLIC)], "eth_getLogs",
                        [{"fromBlock": hex(a), "toBlock": hex(b), "address": MORPHO, "topics": [TOPIC]}])
            return [[lg["topics"][1].lower(), "0x" + lg["topics"][2][-40:]] for lg in logs]
        except Exception as e:
            msg = str(e).lower(); errors.append(msg)
            limited = "429" in msg or "rate" in msg or "too many requests" in msg
            if not limited and any(t in msg for t in TOO_BIG) and b - a + 1 > MIN_SPLIT:
                m = (a + b) // 2
                return fetch(a, m, idx + 1) + fetch(m + 1, b, idx + 2)
            time.sleep(0.5 * (k + 1))
    raise RuntimeError(f"{a}-{b}: {errors[-1] if errors else '?'}")


def save(st, pairs, head):
    STATE.write_text(json.dumps({**st, "pairs": {k: sorted(v) for k, v in pairs.items()}}))
    OUT.write_text(json.dumps({"head": head, "pairs": {k: sorted(v) for k, v in pairs.items()}}))


def main():
    GATE.mkdir(exist_ok=True)
    st = json.loads(STATE.read_text()) if STATE.exists() else {"done": [], "head": 0}
    pairs = {k: set(v) for k, v in st.get("pairs", {}).items()}
    for k in list(st):
        if k == "pairs":
            del st[k]
    head = int(post(PUBLIC[0], "eth_blockNumber", []), 16)
    first = st.get("head") or START
    if st.get("head"):
        print(f"Continuing from block {first:,} (index already holds {sum(map(len, pairs.values())):,} borrowers)")
    done = set(st.get("done", []))
    todo = [s for s in range(first, head + 1, CHUNK) if s not in done]
    print(f"Indexing Morpho borrowers in blocks {first:,}..{head:,}: {len(todo):,} ranges", flush=True)
    failed = []
    pool = ThreadPoolExecutor(max_workers=10)
    try:
        futs = {pool.submit(fetch, s, min(s + CHUNK - 1, head), i): s for i, s in enumerate(todo)}
        for n, f in enumerate(as_completed(futs), 1):
            try:
                for mid, u in f.result():
                    pairs.setdefault(mid, set()).add(Web3.to_checksum_address(u))
                done.add(futs[f])
            except Exception:
                failed.append(futs[f])
            if n % 100 == 0:
                st["done"] = sorted(done)
                save(st, pairs, st.get("head", 0))
                print(f"\r  ranges {n:,}/{len(todo):,} | borrower positions {sum(map(len, pairs.values())):,}", end="", flush=True)
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        st["done"] = sorted(done)
        save(st, pairs, st.get("head", 0))
        raise SystemExit("\nStopped; progress saved. Run the same command to continue.")
    pool.shutdown()
    if failed:
        st["done"] = sorted(done)
        save(st, pairs, st.get("head", 0))
        raise SystemExit(f"\n{len(failed)} ranges failed (busy free nodes). Run the same command again to fill them in.")
    st = {"done": [], "head": head + 1}
    save(st, pairs, head)
    print(f"\nDone: {sum(map(len, pairs.values())):,} borrower positions in {len(pairs)} markets -> {OUT}")


if __name__ == "__main__":
    main()
