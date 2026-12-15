"""Value of a subnet's alpha if the subnet is deregistered.

On deregistration the chain shares the pool's whole TAO pot pro rata over all alpha that counts
(destroy_alpha_in_out_stakes in pallets/subtensor/src/staking/remove_stake.rs). Alpha sitting in
the pool counts only for subnets registered after TaoInRefundDeploymentBlock. Where staked alpha is
scarce relative to the pot, the payout is above the pool price.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Tuple

from tao.chain import DEFAULT_SWAP_FEE, Pool


@dataclass(frozen=True)
class Candidate:
    pool: Pool
    payout: float        # TAO per alpha if pruned now
    ratio: float         # payout / spot price
    best_size_tao: float
    best_profit_tao: float


def _counted_alpha(pool: Pool, alpha_in: float, alpha_out: float, counts_pool_alpha: bool) -> float:
    return alpha_out + pool.alpha_protocol + (alpha_in if counts_pool_alpha else 0.0)


def payout_per_alpha(pool: Pool, counts_pool_alpha: bool) -> float:
    total = _counted_alpha(pool, pool.alpha_in, pool.alpha_out, counts_pool_alpha)
    return pool.tao / total if total else 0.0


def profit(pool: Pool, size_tao: float, counts_pool_alpha: bool, fee: float = DEFAULT_SWAP_FEE) -> float:
    """Profit of buying with `size_tao` and being paid out at once, own price impact included."""
    bought = pool.buy(size_tao, fee)
    pot = pool.tao + size_tao * (1 - fee)
    total = _counted_alpha(pool, pool.alpha_in - bought, pool.alpha_out + bought, counts_pool_alpha)
    return pot * bought / total - size_tao if total else -size_tao


def best_trade(pool: Pool, counts_pool_alpha: bool, steps: int = 200) -> Tuple[float, float]:
    """Best (size, profit), by grid over sizes up to the size of the pot."""
    best = (0.0, 0.0)
    for i in range(1, steps + 1):
        size = pool.tao * i / steps
        value = profit(pool, size, counts_pool_alpha)
        if value > best[1]:
            best = (size, value)
    return best


def pruning_order(pools: Dict[int, Pool], block: int, immunity_period: int, refund_deploy_block: int) -> List[Candidate]:
    """Non-immune subnets, next to be pruned first (get_network_to_prune: lowest EMA, then oldest)."""
    out = []
    for pool in pools.values():
        if block < pool.registered_at + immunity_period:
            continue
        counts = pool.registered_at > refund_deploy_block
        payout = payout_per_alpha(pool, counts)
        size, gain = best_trade(pool, counts)
        out.append(Candidate(pool, payout, payout / pool.price if pool.price else 0.0, size, gain))
    out.sort(key=lambda c: (c.pool.ema, c.pool.registered_at))
    return out
