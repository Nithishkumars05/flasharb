"""Send the bot's gas money (the ETH in the executor hot wallet) back to YOUR MetaMask - the contract's owner.

    .venv/bin/python withdraw_fuel.py            (dry run: shows balances and what WOULD be sent; sends nothing)
    .venv/bin/python withdraw_fuel.py --send     (sends it; asks you to confirm first)

Safety:
  * The ONLY possible destination is the LiquidatorV2 contract's owner address (your MetaMask, set when you deployed).
    No address is typed, so it can't be mistyped. You confirm it matches MetaMask before anything is sent.
  * The private key is read from .env and never printed.
  * Refuses to send while the main bot (flasharb.service) is still running.
  * Leaves a tiny amount for the transaction's own fee (Base charges a small L2 + L1 fee).
Takes about 10-20 seconds. Base network only.
"""
import subprocess
import sys
import time
from pathlib import Path

from eth_account import Account
from web3 import Web3

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot import config as C        # noqa: E402

RPCS = ["https://mainnet.base.org", "https://base-rpc.publicnode.com"]
WETH = Web3.to_checksum_address("0x4200000000000000000000000000000000000006")
ABI = [{"name": "owner", "type": "function", "stateMutability": "view", "inputs": [], "outputs": [{"type": "address"}]},
       {"name": "executor", "type": "function", "stateMutability": "view", "inputs": [], "outputs": [{"type": "address"}]}]
ERC20 = [{"name": "balanceOf", "type": "function", "stateMutability": "view", "inputs": [{"type": "address"}],
          "outputs": [{"type": "uint256"}]}]
SAFETY_WEI = 30_000_000_000_000          # 0.00003 ETH (about Rs 4) kept back for Base's L1 data fee


def main():
    send = "--send" in sys.argv
    w3 = next((w for w in (Web3(Web3.HTTPProvider(u, request_kwargs={"timeout": 15})) for u in RPCS) if w.is_connected()), None)
    if not w3 or w3.eth.chain_id != 8453:
        sys.exit("Could not reach a Base node. Try again in a minute.")
    key, caddr = C.env("EXECUTOR_PRIVATE_KEY"), C.env("LIQUIDATOR_V2_ADDRESS")
    if not key or not caddr:
        sys.exit("EXECUTOR_PRIVATE_KEY / LIQUIDATOR_V2_ADDRESS not found in .env")
    acct = Account.from_key(key)
    c = w3.eth.contract(address=Web3.to_checksum_address(caddr), abi=ABI)
    owner = c.functions.owner().call()
    on_exec = c.functions.executor().call()
    eth_usd = None
    bal = w3.eth.get_balance(acct.address)
    c_eth = w3.eth.get_balance(c.address)
    c_weth = w3.eth.contract(address=WETH, abi=ERC20).functions.balanceOf(c.address).call()
    print(f"Bot hot wallet (executor): {acct.address}   balance {bal / 1e18:.6f} ETH"
          + ("" if on_exec == acct.address else "   (note: the contract's executor is a different address)"))
    print(f"Liquidator contract:       {c.address}   holds {c_eth / 1e18:.6f} ETH + {c_weth / 1e18:.6f} WETH")
    print(f"Destination = contract OWNER (should be your MetaMask): {owner}")
    if c_eth or c_weth:
        print("  The contract holds some ETH/WETH: only the owner can take it out (rescueEth / rescue(WETH) from "
              "MetaMask on Basescan's 'Write Contract' tab). Check this if it shows more than zero.")
    blk = w3.eth.get_block("latest")
    max_fee = 2 * blk["baseFeePerGas"] + w3.to_wei(0.001, "gwei")
    fee = 21_000 * max_fee + SAFETY_WEI
    amount = bal - fee
    if amount <= 0:
        sys.exit("Nothing worth sending: the balance is smaller than the transfer fee.")
    print(f"Would send: {amount / 1e18:.6f} ETH   (keeping {fee / 1e18:.6f} ETH back for the fee)")
    if not send:
        print("\nDRY RUN - nothing sent. Check the destination matches your MetaMask, then stop the bot and run with --send.")
        return
    state = subprocess.run(["systemctl", "is-active", "flasharb"], capture_output=True, text=True).stdout.strip()
    if state == "active":
        sys.exit("The main bot is still running. First:  sudo systemctl stop flasharb && sudo systemctl disable flasharb")
    tail = input(f"\nType the LAST 4 characters of your MetaMask address to confirm sending to {owner}: ").strip().lower()
    if tail != owner[-4:].lower():
        sys.exit("Didn't match - nothing sent.")
    bal = w3.eth.get_balance(acct.address)              # re-read right before sending
    amount = bal - fee
    if amount <= 0:
        sys.exit("Balance changed; nothing worth sending.")
    tx = {"chainId": 8453, "to": owner, "value": amount, "gas": 21_000, "maxFeePerGas": max_fee,
          "maxPriorityFeePerGas": w3.to_wei(0.001, "gwei"), "nonce": w3.eth.get_transaction_count(acct.address, "pending"),
          "type": 2}
    signed = acct.sign_transaction(tx)
    raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
    h = w3.eth.send_raw_transaction(raw).hex()
    h = h if h.startswith("0x") else "0x" + h
    print(f"Sent. Waiting for confirmation ... https://basescan.org/tx/{h}")
    rc = w3.eth.wait_for_transaction_receipt(h, timeout=120)
    print("CONFIRMED" if rc["status"] == 1 else "FAILED (nothing moved except a tiny fee)")
    print(f"Hot wallet now: {w3.eth.get_balance(acct.address) / 1e18:.6f} ETH")


if __name__ == "__main__":
    main()
