"""Fork test: the bot's REAL live path (plan -> money checks -> sign -> send -> receipt -> profit to owner -> ledger)
on a PRIVATE copy of Base made by Foundry's anvil. Nothing touches the real chain; all ETH here is play money.

Terminal 1 (leave running):
    anvil --fork-url "$(python3 -c 'from bot import config as C; print(C.env("BASE_ARCHIVE_RPC") or C.env("BASE_FAST_RPC"))')" \
          --fork-block-number 66180797 --port 8545
Terminal 2 (about 1-2 min):
    python3 fork_test.py

Default target: Morpho race #93 from the replay (cbBTC/USDC, liquidated by someone at block 66,180,798; our replay found
~$61 profit at 66,180,797). The fork starts at that block, so the position is liquidatable for us.
Uses anvil's public test accounts (well-known keys that exist only for local testing; never fund them on real Base).
Writes its logs to /tmp/flasharb_forktest, never to your real logs/ folder.
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

ANVIL = "http://127.0.0.1:8545"
EXEC_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"   # anvil test account 0 (public)
OWNER = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"                            # anvil test account 1 (public)
TARGET_BLOCK = 66_180_798            # the real winner's block; we act one block earlier (the fork block)
TMP = Path("/tmp/flasharb_forktest")
TMP.mkdir(exist_ok=True)

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["V2_MORPHO"] = "0"                 # build the Morpho side by hand below (no 196k-position load)
os.environ["BASE_FAST_RPC"] = ANVIL
os.environ["BASE_SEND_RPC_URL"] = ANVIL

from web3 import Web3  # noqa: E402
from eth_account import Account  # noqa: E402

w3s = Web3(Web3.HTTPProvider(ANVIL, request_kwargs={"timeout": 60}))
try:
    fork_block = w3s.eth.block_number
except Exception:
    raise SystemExit("anvil is not running on 127.0.0.1:8545 (start it in the other terminal first)")
assert w3s.eth.chain_id == 8453, "the fork must be of Base (chain 8453)"
print(f"fork at block {fork_block:,}")

# ---- 1. deploy the contract on the fork exactly as deploy_v2.py does, then switch on Aerodrome from the owner
from bot import config as C  # noqa: E402
art = json.loads((C.ROOT / "out/LiquidatorV2.sol/LiquidatorV2.json").read_text())
ex = Account.from_key(EXEC_KEY)
Ctr = w3s.eth.contract(abi=art["abi"], bytecode=art["bytecode"]["object"])
args = (OWNER, ex.address, "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5", "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb",
        "0x2626664c2603336E57B271c5C0b26F421741e481", "0x4200000000000000000000000000000000000006", int(0.03e18))
tx = Ctr.constructor(*args).build_transaction({"from": ex.address, "nonce": w3s.eth.get_transaction_count(ex.address)})
rc = w3s.eth.wait_for_transaction_receipt(w3s.eth.send_raw_transaction(ex.sign_transaction(tx).raw_transaction))
assert rc["status"] == 1, "deploy failed on the fork"
addr = rc["contractAddress"]
liq = w3s.eth.contract(address=addr, abi=art["abi"])
w3s.provider.make_request("anvil_impersonateAccount", [OWNER])
h = liq.functions.setAeroRouter("0xBE6D8f0d05cC4be24d5167a3eF062215bE6D18a5").transact({"from": OWNER})
assert w3s.eth.wait_for_transaction_receipt(h)["status"] == 1
print(f"1. deployed LiquidatorV2 on the fork at {addr}; Aerodrome on; owner {OWNER[:10]}…, executor {ex.address[:10]}…")
os.environ["LIQUIDATOR_V2_ADDRESS"] = addr
os.environ["EXECUTOR_PRIVATE_KEY"] = EXEC_KEY

# ---- 2. the bot, in LIVE mode, pointed at the fork; logs redirected to /tmp
from bot import liquidator_v2 as V  # noqa: E402
from bot import ledger  # noqa: E402,F401
from bot.morpho_side import MorphoSide  # noqa: E402
C.LOGS = TMP
C.LEDGER_PATH = TMP / "ledger.csv"
V.EVENTS = TMP / "events.jsonl"
V.KILL_FLAG = TMP / "KILLED.flag"


def slow_connect(url):
    """Same as the bot's fast_connect, but patient: anvil fetches every storage slot from Alchemy the first time,
    so a single read can take 10-60 s on a fork (on the real chain the bot's 6 s limit is right)."""
    from web3 import AsyncWeb3
    w = AsyncWeb3(AsyncWeb3.AsyncHTTPProvider(url, request_kwargs={"timeout": 180}))
    for name in ("validation", "ens_name_to_address"):
        try:
            w.middleware_onion.remove(name)
        except Exception:
            pass
    return w


V.fast_connect = slow_connect


async def main():
    st = json.loads(Path("gate-base-24h/morpho_state.json").read_text())
    ev = next((e for e in st["events"] if e["block"] == TARGET_BLOCK), None)
    if not ev:
        raise SystemExit("race #93 not found in gate-base-24h/morpho_state.json")
    bot = V.BotV2("live", rpc=ANVIL)
    bot.money = V.Money(TMP / "state.json")
    bot.load_positions = lambda: None
    await bot.setup()
    print("2. bot set up in LIVE mode against the fork (Aerodrome", "on)" if bot.aero_on else "OFF)")
    await bot.price_moved("latest")
    ms = MorphoSide(bot, V)
    await ms.setup(load_cache=False)
    await ms.add_markets([ev["market"]])
    bot.ms = ms
    key = (ev["market"], V.cs(ev["borrower"]))
    ms.pos[key] = {"hf": 9.0, "debt": 0.0, "next": 0}
    await ms.refresh_rates(force=True)
    ts = w3s.eth.get_block("latest")["timestamp"]
    loan = ms.markets[ev["market"]]["loan"]
    erc = w3s.eth.contract(address=loan, abi=[{"name": "balanceOf", "type": "function", "stateMutability": "view",
                                               "inputs": [{"name": "a", "type": "address"}],
                                               "outputs": [{"name": "", "type": "uint256"}]}])
    before = erc.functions.balanceOf(OWNER).call()
    print(f"3. checking the Morpho borrower {key[1][:10]}… ({ms.markets[ev['market']]['csym']}/"
          f"{ms.markets[ev['market']]['lsym']}) and sending if profitable …")
    t0 = time.time()
    await ms.check([key], now_ts=ts)
    for _ in range(60):                                   # settle() runs as a background task
        if bot.in_flight == 0 and time.time() - t0 > 1:
            break
        await asyncio.sleep(0.5)
    await asyncio.sleep(1)
    after = erc.functions.balanceOf(OWNER).call()
    got = (after - before) / 10 ** ms.markets[ev["market"]]["ldec"]
    print("\n" + "=" * 70)
    print(f"  owner received {got:,.4f} {ms.markets[ev['market']]['lsym']} on the fork")
    print(f"  contract holds nothing afterwards: {erc.functions.balanceOf(addr).call() == 0}")
    print(f"  money record: wins {bot.money.wins}, losses {bot.money.losses}, overall Rs {bot.money.total_net:,.0f}")
    print(f"  ledger rows written: {sum(1 for _ in open(C.LEDGER_PATH)) - 1 if C.LEDGER_PATH.exists() else 0}"
          f"  ({C.LEDGER_PATH})")
    print("  RESULT:", "PASS: the full live send path works" if got > 0 and bot.money.wins == 1 else
          "CHECK: review this whole output")


asyncio.run(main())
