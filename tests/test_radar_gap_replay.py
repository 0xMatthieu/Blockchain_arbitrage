from radar.gap_replay import STABLES, WETH, pool_env, replayable, start_is_a, usd_per_start

USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
TOK = "0x" + "77" * 20


def gap(a, b, da=18, db=6):
    return {"token_a": a, "token_b": b, "a": {"decimals": da}, "b": {"decimals": db}}


def test_cycle_starts_from_known_price_token():
    assert USDC in STABLES
    assert start_is_a(gap(USDC, TOK)) and not start_is_a(gap(TOK, USDC))
    assert start_is_a(gap(WETH, TOK)) and not start_is_a(gap(TOK, WETH))
    assert not start_is_a(gap(WETH, USDC))          # stablecoin first
    assert start_is_a(gap(TOK, "0x" + "88" * 20))   # neither: token A


def test_usd_value_of_start_token():
    assert usd_per_start(gap(TOK, USDC), {}, 3000.0) == (1.0, False)
    assert usd_per_start(gap(WETH, TOK, 18, 18), {}, 3000.0) == (3000.0, False)
    # neither known: rate from the best trial (2 B per A) times B's price is not available -> None
    r = {"probe_in": 10 ** 18, "probe_mid": 2 * 10 ** 18}
    assert usd_per_start(gap(TOK, "0x" + "88" * 20, 18, 18), r, 3000.0) == (None, True)


def test_v4_dynamic_fee_and_padded_id():
    pid = "0x" + "ab" * 32
    env = pool_env("BUY", {"addr": pid, "kind": "v4", "token0": "0x" + "0" * 40, "token1": USDC, "fee": None,
                           "fee_known": 0, "spacing": 60, "hooks": None})
    assert env["BUY_FEE"] == str(0x800000) and env["BUY_ADDR"] == pid and env["BUY_KIND"] == "2"
    env = pool_env("SELL", {"addr": "0x" + "cd" * 20, "kind": "v3", "token0": TOK, "token1": USDC, "fee": 0.0005,
                            "fee_known": 1, "spacing": 10, "hooks": None})
    assert env["SELL_FEE"] == "500" and env["SELL_ADDR"] == "0x" + "0" * 24 + "cd" * 20


def test_stable_pools_skipped():
    p = {"kind": "sol", "stable": 1}
    assert replayable({"buy": p, "sell": {"kind": "v3"}}) == "buy pool stable-curve"


def test_search_starts_near_one_dollar():
    from radar.gap_replay import start_sizes
    assert start_sizes(gap(TOK, USDC), 3000.0) == (10 ** 6, 10 ** 8)            # 1 USDC, stop allowed from 100 USDC
    x0, xstop = start_sizes(gap(WETH, TOK, 18, 18), 2000.0)
    assert x0 == 5 * 10 ** 14 and xstop == 5 * 10 ** 16                         # $1 and $100 of WETH
    assert start_sizes(gap(TOK, "0x" + "88" * 20, 18, 18), 2000.0) == (10 ** 12, 10 ** 12 * 2 ** 30)
