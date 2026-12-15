import pytest

from tao.chain import Pool, decode_uint_vec, storage_key
from tao.dereg import best_trade, payout_per_alpha, profit, pruning_order


def make_pool(netuid=1, tao=1000.0, alpha_in=1000.0, alpha_out=500.0, protocol=0.0, ema=1.0, registered_at=0):
    return Pool(netuid, tao, alpha_in, alpha_out, protocol, 0.5, ema, registered_at, 0.0, 0.0)


def test_storage_key_matches_known_substrate_key():
    # System.Account prefix, documented in the Substrate docs
    assert storage_key("System", "Account") == "0x26aa394eea5630e07c48ae0c9558cef7b99d880ec681799c0cf30e8886371da9"


def test_decode_uint_vec():
    assert decode_uint_vec("0x0801000200", 2) == [1, 2]
    assert decode_uint_vec(None, 2) == []


def test_buy_follows_constant_product_at_equal_weights():
    assert make_pool().buy(1000.0, fee=0.0) == pytest.approx(500.0)


def test_payout_above_spot_when_staked_alpha_is_scarce():
    pool = make_pool()
    assert pool.price == pytest.approx(1.0)
    assert payout_per_alpha(pool, counts_pool_alpha=False) == pytest.approx(2.0)
    assert payout_per_alpha(pool, counts_pool_alpha=True) == pytest.approx(1000 / 1500)


def test_best_trade_only_when_profitable():
    size, gain = best_trade(make_pool(), counts_pool_alpha=False)
    assert size > 0 and gain > 0
    assert gain >= profit(make_pool(), size / 2, False)
    assert best_trade(make_pool(alpha_out=5000.0), counts_pool_alpha=False) == (0.0, 0.0)


def test_pruning_order_skips_immune_and_sorts_by_ema():
    pools = {
        1: make_pool(1, ema=0.3), 2: make_pool(2, ema=0.1, registered_at=950), 3: make_pool(3, ema=0.2),
    }
    order = pruning_order(pools, block=1000, immunity_period=100, refund_deploy_block=10**9)
    assert [c.pool.netuid for c in order] == [3, 1]
