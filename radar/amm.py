"""Pure pool maths and log decoding for the radar. No network, no state: easy to test.

Every pool is reduced to a constant-product view (x, y, g): reserves of token0 and token1 in raw units
and g = 1 - fee. For Uniswap V2 / Solidly volatile pools that is exact. For concentrated-liquidity
pools (Uniswap V3/V4, Aerodrome Slipstream, Pancake V3) x and y are the virtual reserves of the current
tick range, so results are exact only while a trade stays inside that range: an upper-bound estimate
for large gaps.
"""

from __future__ import annotations

import math
from typing import List, Optional, Tuple

Q96 = 2 ** 96


def words(data: str) -> List[int]:
    """Split ABI-encoded log data (hex string) into 32-byte unsigned words."""
    if not isinstance(data, str):
        raise ValueError("no data (call reverted or returned nothing)")
    h = data[2:] if data.startswith("0x") else data
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def signed(word: int, bits: int = 256) -> int:
    word &= (1 << bits) - 1
    return word - (1 << bits) if word >> (bits - 1) else word


def word_address(word: int) -> str:
    return "0x" + format(word, "064x")[-40:]


def v3_virtual_reserves(sqrt_price_x96: int, liquidity: int) -> Tuple[float, float]:
    """Virtual reserves (token0, token1) of the active tick range."""
    if sqrt_price_x96 <= 0 or liquidity <= 0:
        return 0.0, 0.0
    s = sqrt_price_x96 / Q96
    return liquidity / s, liquidity * s


def best_route(x_a: float, y_a: float, g_a: float, x_b: float, y_b: float, g_b: float) -> Tuple[float, float]:
    """Optimal input and profit, both in token0 raw units, for token0 -> pool A -> token1 -> pool B -> token0.

    Two constant-product swaps compose into out(a) = K a / (M + N a), so the optimum is closed form:
    a* = (sqrt(K M) - M) / N, profitable only when K > M (marginal rate above 1).
    """
    if min(x_a, y_a, x_b, y_b) <= 0:
        return 0.0, 0.0
    k = x_b * g_b * y_a * g_a
    m = y_b * x_a
    n = g_a * (y_b + g_b * y_a)
    if k <= m or n <= 0:
        return 0.0, 0.0
    a = (math.sqrt(k * m) - m) / n
    profit = k * a / (m + n * a) - a
    return (a, profit) if profit > 0 else (0.0, 0.0)


def best_arb(pool_a: Tuple[float, float, float], pool_b: Tuple[float, float, float]) -> Optional[dict]:
    """Best of the two directions between two pools of the same pair. Profit in token0 raw units."""
    a1, p1 = best_route(*pool_a, *pool_b)
    a2, p2 = best_route(*pool_b, *pool_a)
    if p1 <= 0 and p2 <= 0:
        return None
    if p1 >= p2:
        return {"buy": 0, "sell": 1, "input0": a1, "profit0": p1}
    return {"buy": 1, "sell": 0, "input0": a2, "profit0": p2}


def implied_fee(x: int, y: int, dx: int, out_y: int, dy: int, out_x: int) -> Optional[float]:
    """Fee of a constant-product pool from its own quotes: dx of token0 -> out_y, and dy of token1 -> out_x.

    None unless both directions agree: that rejects a pool that is not x*y=k, and reserves read at another
    block than the quotes (which move the two results apart in opposite directions).
    """
    if min(x, y, dx, dy) <= 0 or not 0 < out_y < y or not 0 < out_x < x:
        return None
    f0 = 1 - out_y * x / (dx * (y - out_y))
    f1 = 1 - out_x * y / (dy * (x - out_x))
    fee = (f0 + f1) / 2
    if abs(f0 - f1) > 5e-4 or not -1e-5 < fee < 0.5:
        return None
    return max(round(fee, 5), 0.0)


INF = float("inf")


def interval_prices(tick: int, spacing: int, flip: bool) -> Tuple[float, float]:
    """Raw price bounds (token b per token a, pair orientation) of the tick-spacing interval holding `tick`.

    Liquidity in a concentrated pool can only change at initialised ticks, which are multiples of the tick
    spacing, so inside this interval the pool is exactly constant product on its virtual reserves.
    """
    lo = (tick // spacing) * spacing
    hi = lo + spacing
    if flip:  # pair orientation is the pool's inverse
        return 1.0001 ** -hi, 1.0001 ** -lo
    return 1.0001 ** lo, 1.0001 ** hi


def interval_caps(x: float, y: float, p_lo: float, p_hi: float) -> Tuple[float, float]:
    """Largest net amounts of token a and of token b the pool absorbs before its price leaves [p_lo, p_hi].

    Selling a lowers the price y/x toward p_lo; selling b raises it toward p_hi. With L = sqrt(x y):
    x at p_lo is L / sqrt(p_lo), y at p_hi is L * sqrt(p_hi).
    """
    if x <= 0 or y <= 0:
        return 0.0, 0.0
    liq = math.sqrt(x * y)
    cap_a = liq / math.sqrt(p_lo) - x if p_lo > 0 else INF
    cap_b = liq * math.sqrt(p_hi) - y
    return max(cap_a, 0.0), max(cap_b, 0.0)


def best_route_bounded(x_a: float, y_a: float, g_a: float, cap_a_into_a: float,
                       x_b: float, y_b: float, g_b: float, cap_b_into_b: float) -> Tuple[float, float]:
    """Like best_route, but the trade may not push either pool past its cap (net of fee): a lower bound
    that is exact maths when the caps come from interval_caps."""
    a_star, _ = best_route(x_a, y_a, g_a, x_b, y_b, g_b)
    if a_star <= 0:
        return 0.0, 0.0
    limit = cap_a_into_a / g_a if g_a > 0 else 0.0
    c = cap_b_into_b / g_b if g_b > 0 else 0.0   # gross token b pool B can take = token b pool A may give out
    if c < y_a:
        limit = min(limit, c * x_a / (g_a * (y_a - c)))
    a = min(a_star, limit)
    if a <= 0:
        return 0.0, 0.0
    b = y_a * a * g_a / (x_a + a * g_a)
    profit = x_b * b * g_b / (y_b + b * g_b) - a
    return (a, profit) if profit > 0 else (0.0, 0.0)


def best_arb_bounded(pool_a: Tuple[float, float, float, float, float],
                     pool_b: Tuple[float, float, float, float, float]) -> Optional[dict]:
    """Pools as (x, y, g, cap_a_in, cap_b_in). Profit in token a raw units, lower bound."""
    xa, ya, ga, ca_a, cb_a = pool_a
    xb, yb, gb, ca_b, cb_b = pool_b
    a1, p1 = best_route_bounded(xa, ya, ga, ca_a, xb, yb, gb, cb_b)
    a2, p2 = best_route_bounded(xb, yb, gb, ca_b, xa, ya, ga, cb_a)
    if p1 <= 0 and p2 <= 0:
        return None
    if p1 >= p2:
        return {"buy": 0, "sell": 1, "input0": a1, "profit0": p1}
    return {"buy": 1, "sell": 0, "input0": a2, "profit0": p2}


def mid_price(x: float, y: float) -> float:
    """token1 per token0, raw units."""
    return y / x if x > 0 else 0.0
