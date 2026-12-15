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


def mid_price(x: float, y: float) -> float:
    """token1 per token0, raw units."""
    return y / x if x > 0 else 0.0
