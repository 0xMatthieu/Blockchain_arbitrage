"""Pure maths for polywatch: fee functions, order-book walking, complete-set profit. No I/O.

Prices are dollars per share in (0, 1); a share pays $1 if its outcome happens. Ladders are lists of
(price, size) with size in shares, best level first (asks ascending, bids descending): use `asks()` /
`bids()` to sort raw levels.

A complete set is one share of every outcome of an exhaustive set of mutually exclusive outcomes: exactly
one pays $1 at resolution, so

  buy  side  cost of the set (sum of asks + taker fees) < 1   -> profit 1 - cost per set, risk-free at resolution
  sell side  proceeds (sum of bids - taker fees) > 1          -> mint sets at $1 (split / negRisk convert), sell
                                                                 every leg; profit proceeds - 1 per set

`walk_set` walks all legs in lockstep, level by level, while the marginal set is still profitable, and
returns the executable number of sets, the dollars committed and the net profit after fees.
"""

from __future__ import annotations

import math
from typing import Callable, Iterable, List, NamedTuple, Optional, Sequence, Tuple

Ladder = List[Tuple[float, float]]
FeeFn = Callable[[float], float]   # price -> fee in dollars per share (taker)

EPS = 1e-12


def asks(levels: Iterable) -> Ladder:
    """Raw levels ({price, size} dicts or [price, size] pairs) -> ascending ask ladder, empty levels dropped."""
    return sorted(((p, s) for p, s in _pairs(levels) if s > 0 and 0 < p < 1), key=lambda lv: lv[0])


def bids(levels: Iterable) -> Ladder:
    """Raw levels -> descending bid ladder, empty levels dropped."""
    return sorted(((p, s) for p, s in _pairs(levels) if s > 0 and 0 < p < 1), key=lambda lv: -lv[0])


def _pairs(levels: Iterable):
    for lv in levels or ():
        if isinstance(lv, dict):
            yield float(lv["price"]), float(lv["size"])
        else:
            yield float(lv[0]), float(lv[1])


def complement(ladder: Ladder) -> Ladder:
    """Bids on one side of a binary contract are asks on the other at 1 - price (Kalshi publishes bids only)."""
    return [(1.0 - p, s) for p, s in ladder]


# --- fees -----------------------------------------------------------------------------------------
def polymarket_fee(rate: float, exponent: float = 1.0) -> FeeFn:
    """Polymarket taker fee per share, in USDC: rate * (p * (1 - p)) ** exponent.

    https://docs.polymarket.com/trading/fees : "fee = C x feeRate x p x (1 - p)", C shares at price p; makers
    pay nothing. The Gamma market object carries it as feesEnabled + feeSchedule {rate, exponent, takerOnly}
    (rate 0.01-0.05 by category, 0 for geopolitics / `zero_fees`; every live market seen had exponent 1, where
    this is exactly the documented formula).
    """
    if rate <= 0:
        return lambda p: 0.0
    return lambda p: rate * (p * (1.0 - p)) ** exponent


def kalshi_fee_per_share(multiplier: float = 1.0) -> FeeFn:
    """Kalshi taker fee per contract before rounding: 0.07 * multiplier * p * (1 - p)."""
    return lambda p: 0.07 * multiplier * p * (1.0 - p)


def kalshi_fee(contracts: float, price: float, multiplier: float = 1.0) -> float:
    """Kalshi taker fee for one order: round up to the next cent of 0.07 * C * P * (1 - P).

    Source: Kalshi fee schedule https://kalshi.com/docs/kalshi-fee-schedule.pdf (general trading fee
    "round up(0.07 x C x P x (1-P))", P in dollars, C contracts) and CFTC filing
    https://www.cftc.gov/filings/orgrules/rule091222kexdcm003.pdf. The series object's fee_multiplier scales
    the 0.07 (e.g. 0.5 for index series). Rounding up to the cent per order is the conservative reading:
    https://docs.kalshi.com/getting_started/fee_rounding now describes sub-cent fees with a rounding rebate.
    """
    raw = 0.07 * multiplier * contracts * price * (1.0 - price)
    return math.ceil(raw * 100 - 1e-9) / 100 if raw > 0 else 0.0


# --- book walking ---------------------------------------------------------------------------------
class SetFill(NamedTuple):
    sets: float          # complete sets executable while the marginal set stays profitable
    cost: float          # dollars committed: paid for the legs (buy) or minted collateral (sell)
    profit: float        # net profit in dollars after taker fees
    first_sum: float     # top-of-book sum of the leg prices (no fees)
    first_edge: float    # net edge per set at the top of the book (after fees); <= 0 means no gap


def walk_set(ladders: Sequence[Ladder], fees: Sequence[FeeFn], side: str = "buy",
             max_sets: Optional[float] = None) -> SetFill:
    """Walk N ladders in lockstep: one share of every leg per set.

    side="buy":  ladders are asks; per-set cost = sum(price + fee) must stay < 1.
    side="sell": ladders are bids; per-set proceeds = sum(price - fee) must stay > 1.
    Stops at the first level where the marginal set is not profitable, when a ladder runs out, or at max_sets.
    """
    if not ladders or any(not lad for lad in ladders):
        return SetFill(0.0, 0.0, 0.0, math.nan, -math.inf)
    sign = 1.0 if side == "buy" else -1.0
    idx = [0] * len(ladders)
    left = [lad[0][1] for lad in ladders]
    first_sum = sum(lad[0][0] for lad in ladders)
    sets = cost = profit = 0.0
    first_edge = None
    while True:
        prices = [ladders[i][idx[i]][0] for i in range(len(ladders))]
        per_set = sum(p + sign * f(p) for p, f in zip(prices, fees))       # buy: cost, sell: proceeds
        edge = (1.0 - per_set) if side == "buy" else (per_set - 1.0)
        if first_edge is None:
            first_edge = edge
        if edge <= EPS:
            break
        step = min(left)
        if max_sets is not None:
            step = min(step, max_sets - sets)
        if step <= EPS:
            break
        sets += step
        profit += edge * step
        cost += (per_set if side == "buy" else 1.0) * step
        done = False
        for i in range(len(ladders)):
            left[i] -= step
            if left[i] <= EPS:
                idx[i] += 1
                if idx[i] >= len(ladders[i]):
                    done = True
                else:
                    left[i] = ladders[i][idx[i]][1]
        if done:
            break
    return SetFill(sets, cost, profit, first_sum, first_edge)


def kalshi_exact(fill: SetFill, kalshi_ladder: Ladder, multiplier: float = 1.0) -> float:
    """Re-price the Kalshi leg of a filled pair with the per-order cent-rounded fee (one order per level).

    walk_set uses the unrounded per-contract fee to decide the marginal level; this returns the profit with
    the rounding applied (always <= fill.profit).
    """
    need, unrounded, rounded = fill.sets, 0.0, 0.0
    for p, s in kalshi_ladder:
        if need <= EPS:
            break
        take = min(s, need)
        unrounded += 0.07 * multiplier * take * p * (1 - p)
        rounded += kalshi_fee(take, p, multiplier)
        need -= take
    return fill.profit - (rounded - unrounded)
