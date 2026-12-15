import math

from radar import amm


def brute_force(x_a, y_a, g_a, x_b, y_b, g_b, steps=20000):
    best = (0.0, 0.0)
    for i in range(1, steps):
        a = x_a * i / steps * 0.2
        y = y_a * a * g_a / (x_a + a * g_a)
        out = x_b * y * g_b / (y_b + y * g_b)
        if out - a > best[1]:
            best = (a, out - a)
    return best


def test_equal_pools_have_no_arbitrage():
    assert amm.best_arb((1e6, 2e6, 0.997), (1e6, 2e6, 0.997)) is None


def test_gap_smaller_than_fees_is_not_profitable():
    # 0.4 % price difference, 0.3 % fee on each side
    assert amm.best_arb((1e6, 2.008e6, 0.997), (1e6, 2e6, 0.997)) is None


def test_closed_form_matches_brute_force():
    pool_a = (1_000_000.0, 2_100_000.0, 0.997)  # token1 cheap here: buy it with token0
    pool_b = (1_000_000.0, 2_000_000.0, 0.9995)
    arb = amm.best_arb(pool_a, pool_b)
    assert arb["buy"] == 0 and arb["sell"] == 1
    a_bf, p_bf = brute_force(*pool_a, *pool_b)
    assert math.isclose(arb["profit0"], p_bf, rel_tol=1e-3)
    assert math.isclose(arb["input0"], a_bf, rel_tol=2e-2)


def test_direction_is_symmetric():
    pool_a = (1e6, 2e6, 0.997)
    pool_b = (1e6, 2.1e6, 0.997)
    arb = amm.best_arb(pool_a, pool_b)
    assert arb["buy"] == 1 and arb["sell"] == 0


def test_v3_virtual_reserves_give_the_pool_price():
    sqrt_p = int(math.sqrt(2500) * amm.Q96)  # 2500 token1 per token0, raw
    x, y = amm.v3_virtual_reserves(sqrt_p, 10**18)
    assert math.isclose(y / x, 2500, rel_tol=1e-9)
    assert math.isclose(x * y, (10**18) ** 2, rel_tol=1e-9)


def test_decoding_helpers():
    data = "0x" + format((1 << 256) - 5, "064x") + format(7, "064x")
    w = amm.words(data)
    assert amm.signed(w[0]) == -5 and w[1] == 7
    assert amm.signed((1 << 128) - 1, 128) == -1
    assert amm.word_address(int("0x4200000000000000000000000000000000000006", 16)) == "0x4200000000000000000000000000000000000006"
