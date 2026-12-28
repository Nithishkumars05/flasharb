"""Web3 plumbing: connections, multicall batching, contract artifacts and shadow-mode overrides."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from web3 import AsyncWeb3, Web3
from web3.exceptions import ContractLogicError

from . import config as C

ZERO = "0x0000000000000000000000000000000000000000"


def sel(sig: str) -> bytes:
    return Web3.keccak(text=sig)[:4]


def cs(a: str) -> str:
    return Web3.to_checksum_address(a)


def connect(url: str) -> AsyncWeb3:
    return AsyncWeb3(AsyncWeb3.AsyncHTTPProvider(url, request_kwargs={"timeout": 10}))


# ---------------------------------------------------------------- artifacts (built by `forge build`)
def load_artifact(name: str) -> dict:
    path = C.ROOT / "out" / f"{name}.sol" / f"{name}.json"
    if not path.exists():
        raise SystemExit(f"Missing {path}. Run `forge build` first (Deliverable 2).")
    return json.loads(path.read_text())


ERROR_NAMES: dict[str, str] = {}


def register_errors(abi: list) -> None:
    for item in abi:
        if item.get("type") == "error":
            sig = f"{item['name']}({','.join(i['type'] for i in item['inputs'])})"
            ERROR_NAMES["0x" + sel(sig).hex()] = item["name"]


def revert_name(exc: Exception) -> str:
    data = getattr(exc, "data", None)
    if isinstance(data, dict):
        data = data.get("data")
    if isinstance(data, str) and data.startswith("0x") and len(data) >= 10:
        return ERROR_NAMES.get(data[:10].lower(), data[:10])
    return type(exc).__name__ + ":" + str(exc)[:80]


# ---------------------------------------------------------------- multicall
MC_SIG = sel("aggregate3((address,bool,bytes)[])")


async def multicall(w3: AsyncWeb3, calls: list[tuple[str, bytes]], block="latest") -> list[bytes | None]:
    """Batch many read calls into one eth_call (keeps free RPC tiers happy)."""
    out: list[bytes | None] = []
    for i in range(0, len(calls), 150):
        chunk = calls[i : i + 150]
        data = MC_SIG + w3.codec.encode(["(address,bool,bytes)[]"], [[(cs(t), True, d) for t, d in chunk]])
        raw = await w3.eth.call({"to": C.MULTICALL3, "data": data}, block)
        (res,) = w3.codec.decode(["(bool,bytes)[]"], raw)
        out += [r[1] if r[0] else None for r in res]
    return out


def enc(w3: AsyncWeb3, sig: str, types: list[str] | None = None, args: list | None = None) -> bytes:
    return sel(sig) + (w3.codec.encode(types, args) if types else b"")


def dec_words(raw: bytes | None, n: int) -> list[int] | None:
    if raw is None or len(raw) < 32 * n:
        return None
    return [int.from_bytes(raw[32 * i : 32 * i + 32], "big", signed=False) for i in range(n)]


def dec_addr(raw: bytes | None) -> str | None:
    if raw is None or len(raw) < 32:
        return None
    a = "0x" + raw[12:32].hex()
    return None if int(a, 16) == 0 else cs(a)


# ---------------------------------------------------------------- pools
@dataclass
class Pool:
    address: str
    kind: str                 # PANCAKE_V2 | BISWAP_V2 | SOLIDLY_V2 | PANCAKE_V3
    token0: str
    token1: str
    fee_bps: float            # swap fee in basis points
    base: str                 # symbol of base token
    target: str               # symbol of target token
    # live state
    r0: int = 0
    r1: int = 0
    sqrt_price_x96: int = 0
    liquidity: int = 0
    extra: dict = field(default_factory=dict)

    @property
    def base_is_token0(self) -> bool:
        return self.token0.lower() == C.ADDR[self.base].lower()

    def reserves_base_target(self) -> tuple[float, float]:
        """(base reserve, target reserve) in raw units; virtual reserves for V3."""
        if self.kind == "PANCAKE_V3":
            from .amm import v3_virtual_reserves

            x, y = v3_virtual_reserves(self.sqrt_price_x96, self.liquidity)
            return (x, y) if self.base_is_token0 else (y, x)
        return (self.r0, self.r1) if self.base_is_token0 else (self.r1, self.r0)

    def price_base_per_target(self) -> float:
        rb, rt = self.reserves_base_target()
        return rb / rt if rt else 0.0


def state_calls(w3: AsyncWeb3, pools: list[Pool]) -> list[tuple[str, bytes]]:
    calls = []
    for p in pools:
        if p.kind == "PANCAKE_V3":
            calls.append((p.address, enc(w3, "slot0()")))
            calls.append((p.address, enc(w3, "liquidity()")))
        else:
            calls.append((p.address, enc(w3, "getReserves()")))
            calls.append((p.address, enc(w3, "token0()")))  # filler keeps 2 calls per pool
    return calls


async def refresh(w3: AsyncWeb3, pools: list[Pool], block="latest") -> None:
    res = await multicall(w3, state_calls(w3, pools), block)
    for i, p in enumerate(pools):
        a, b = res[2 * i], res[2 * i + 1]
        if p.kind == "PANCAKE_V3":
            w = dec_words(a, 1)
            l = dec_words(b, 1)
            p.sqrt_price_x96 = w[0] if w else 0
            p.liquidity = l[0] if l else 0
        else:
            w = dec_words(a, 2)
            p.r0, p.r1 = (w[0], w[1]) if w else (0, 0)


# ---------------------------------------------------------------- shadow-mode override
def shadow_override(w3: AsyncWeb3, artifact: dict) -> dict:
    """Puts FlashArbBSC's runtime code at SHADOW_CONTRACT inside eth_call, with owner and
    whitelist storage set, so the full round trip can be simulated before anything is deployed."""
    layout = {s["label"]: int(s["slot"]) for s in artifact["storageLayout"]["storage"]}
    diff = {}

    def word(v: int) -> str:
        return "0x" + v.to_bytes(32, "big").hex()

    diff[word(layout["owner"])] = word(int(C.SHADOW_OWNER, 16))
    diff[word(layout["profitWallet"])] = word(int(C.SHADOW_OWNER, 16))
    mslot = layout["allowedToken"]
    for addr in C.ADDR.values():
        key = Web3.keccak(int(addr, 16).to_bytes(32, "big") + mslot.to_bytes(32, "big"))
        diff["0x" + key.hex().removeprefix("0x")] = word(1)
    code = artifact["deployedBytecode"]["object"]
    return {cs(C.SHADOW_CONTRACT): {"code": code, "stateDiff": diff}}


async def simulate(w3, contract, route: tuple, *, shadow_override_obj=None, sender=None) -> tuple[int | None, str]:
    """eth_call FlashArbBSC.execute(route). Returns (profit, "ok") or (None, revert reason)."""
    data = contract.encode_abi("execute", args=[route])
    tx = {"to": contract.address, "data": data, "from": sender or C.SHADOW_OWNER, "gas": 3_000_000}
    try:
        if shadow_override_obj:
            raw = await w3.eth.call(tx, "latest", shadow_override_obj)
        else:
            raw = await w3.eth.call(tx, "latest")
        (profit,) = w3.codec.decode(["uint256"], raw)
        return profit, "ok"
    except ContractLogicError as e:
        return None, revert_name(e)
    except Exception as e:  # RPC errors, unsupported overrides, timeouts
        return None, revert_name(e)
