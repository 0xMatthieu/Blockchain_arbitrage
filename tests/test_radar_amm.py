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


def test_bounded_equals_unbounded_without_caps():
    pa, pb = (1e6, 2.1e6, 0.997), (1e6, 2e6, 0.9995)
    free = amm.best_arb(pa, pb)
    bounded = amm.best_arb_bounded(pa + (amm.INF, amm.INF), pb + (amm.INF, amm.INF))
    assert math.isclose(free["profit0"], bounded["profit0"], rel_tol=1e-12)


def test_bounded_is_lower_and_respects_caps():
    pa, pb = (1e6, 2.1e6, 0.997), (1e6, 2e6, 0.9995)
    free = amm.best_arb(pa, pb)
    cap = free["input0"] / 10  # pool A may only absorb a tenth of the optimal input
    bounded = amm.best_arb_bounded(pa + (cap, amm.INF), pb + (amm.INF, amm.INF))
    assert 0 < bounded["profit0"] < free["profit0"]
    assert bounded["input0"] <= cap / 0.997 + 1e-6


def test_interval_caps_reach_the_bounds():
    x, y = 1e6, 2.5e9                       # price 2500
    p_lo, p_hi = 2400.0, 2600.0
    cap_a, cap_b = amm.interval_caps(x, y, p_lo, p_hi)
    liq = math.sqrt(x * y)
    assert math.isclose((liq * liq / (x + cap_a)) / (x + cap_a), p_lo, rel_tol=1e-9)
    assert math.isclose((y + cap_b) / (liq * liq / (y + cap_b)), p_hi, rel_tol=1e-9)


def test_interval_prices_orientation():
    lo, hi = amm.interval_prices(tick=105, spacing=10, flip=False)
    assert math.isclose(lo, 1.0001 ** 100) and math.isclose(hi, 1.0001 ** 110)
    lo_f, hi_f = amm.interval_prices(tick=105, spacing=10, flip=True)
    assert math.isclose(lo_f, 1 / hi) and math.isclose(hi_f, 1 / lo)
    lo_n, _ = amm.interval_prices(tick=-5, spacing=10, flip=False)   # floor, not truncation
    assert math.isclose(lo_n, 1.0001 ** -10)


def test_decoding_helpers():
    data = "0x" + format((1 << 256) - 5, "064x") + format(7, "064x")
    w = amm.words(data)
    assert amm.signed(w[0]) == -5 and w[1] == 7
    assert amm.signed((1 << 128) - 1, 128) == -1
    assert amm.word_address(int("0x4200000000000000000000000000000000000006", 16)) == "0x4200000000000000000000000000000000000006"
