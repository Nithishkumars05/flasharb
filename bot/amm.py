"""AMM maths used for screening and trade sizing.

Two-pool constant-product approximation (Blueprint Section 2.5, corrected):
    Buying x (in base-token units) from pool A moves its marginal price up by ~2x/R_A,
    selling into pool B moves its marginal price down by ~2x/R_B, where R is the base-side
    reserve. The gap e closes when 2x(1/R_A + 1/R_B) = e, so

        x* = e / (2 (1/R_A + 1/R_B))          max profit ~ e^2 / (4 (1/R_A + 1/R_B))

x* is used as the SEED. The final size comes from an exact search:
  * all legs V2-style  -> golden-section search on exact getAmountOut maths (no RPC calls)
  * any V3 leg         -> golden-section search over eth_call simulations of the real contract
"""
from __future__ import annotations

import math
from typing import Callable

PHI = (math.sqrt(5) - 1) / 2


def v2_out(amount_in: int, r_in: int, r_out: int, fee_num: int, fee_den: int) -> int:
    """Exact Uniswap-V2 style output (matches FlashArbBSC._swapV2 integer maths)."""
    if amount_in <= 0 or r_in <= 0 or r_out <= 0:
        return 0
    a = amount_in * fee_num
    return (a * r_out) // (r_in * fee_den + a)


def seed_size(edge: float, r_a: float, r_b: float) -> float:
    """x* = e / (2(1/R_A + 1/R_B)), in base-token raw units."""
    if edge <= 0 or r_a <= 0 or r_b <= 0:
        return 0.0
    return edge / (2.0 * (1.0 / r_a + 1.0 / r_b))


def seed_profit(edge: float, r_a: float, r_b: float) -> float:
    if edge <= 0 or r_a <= 0 or r_b <= 0:
        return 0.0
    return edge * edge / (4.0 * (1.0 / r_a + 1.0 / r_b))


def golden_max(f: Callable[[float], float], lo: float, hi: float, iters: int = 40) -> tuple[float, float]:
    """Maximise a unimodal f on [lo, hi]. Returns (x, f(x))."""
    a, b = lo, hi
    c, d = b - PHI * (b - a), a + PHI * (b - a)
    fc, fd = f(c), f(d)
    for _ in range(iters):
        if fc >= fd:
            b, d, fd = d, c, fc
            c = b - PHI * (b - a)
            fc = f(c)
        else:
            a, c, fc = c, d, fd
            d = a + PHI * (b - a)
            fd = f(d)
    return (c, fc) if fc >= fd else (d, fd)


async def golden_max_async(f, lo: float, hi: float, iters: int = 8) -> tuple[float, float]:
    """Same search for an async objective (each evaluation = one eth_call)."""
    a, b = lo, hi
    c, d = b - PHI * (b - a), a + PHI * (b - a)
    fc, fd = await f(c), await f(d)
    for _ in range(iters):
        if fc >= fd:
            b, d, fd = d, c, fc
            c = b - PHI * (b - a)
            fc = await f(c)
        else:
            a, c, fc = c, d, fd
            d = a + PHI * (b - a)
            fd = await f(d)
    return (c, fc) if fc >= fd else (d, fd)


# ---------------------------------------------------------------- V3 helpers
Q96 = 2 ** 96


def v3_price_1_per_0(sqrt_price_x96: int) -> float:
    s = sqrt_price_x96 / Q96
    return s * s


def v3_virtual_reserves(sqrt_price_x96: int, liquidity: int) -> tuple[float, float]:
    """Virtual (x, y) reserves of the active tick range: x = L/sqrtP, y = L*sqrtP (raw units).
    Valid for small trades that stay inside the current range; used only as a sizing seed."""
    s = sqrt_price_x96 / Q96
    if s == 0:
        return 0.0, 0.0
    return liquidity / s, liquidity * s


# ---------------------------------------------------------------- self-check
if __name__ == "__main__":
    # Blueprint table sanity: two $250K-per-side pools, 2.5% gap, ~0.5% fees -> e = 2%
    x = seed_size(0.02, 250_000, 250_000)
    p = seed_profit(0.02, 250_000, 250_000)
    print(f"seed size ${x:,.0f}, max profit ${p:,.2f}")  # $1,250 and $12.50
    # exact V2 check: same pools priced 2.5% apart, 0.25% fee each side
    ra_base, ra_tok = 250_000 * 10**18, 250_000 * 10**18
    rb_base, rb_tok = int(250_000 * 1.025) * 10**18, 250_000 * 10**18
    f = lambda amt: v2_out(v2_out(int(amt), ra_base, ra_tok, 9975, 10000), rb_tok, rb_base, 9975, 10000) - amt
    bx, bp = golden_max(f, 0, 4 * x * 10**18)
    print(f"exact optimum ${bx/1e18:,.0f}, profit ${bp/1e18:,.2f}")
