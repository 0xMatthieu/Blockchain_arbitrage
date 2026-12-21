"""pair_gap prunes pool pairs by price; it must find the same best gap as comparing every pair."""
import random

from radar import amm
from radar.scan import Radar
from radar.chain import USDC

TOKEN = "0x" + "77" * 20


class NoRpc:
    host = "none"

    def eth_call(self, to, data):
        return to, data

    def batch(self, calls):
        return [None] * len(calls)


def brute_force(radar, pair):
    best = None
    pools = [a for a in radar.pair_pools[pair] if radar.oriented(a)]
    for i in range(len(pools)):
        for j in range(i + 1, len(pools)):
            pi, pj = radar.oriented(pools[i]), radar.oriented(pools[j])
            if radar.depth_usd(pools[i]) < 2000 or radar.depth_usd(pools[j]) < 2000:
                continue
            up = amm.best_arb(pi[:3], pj[:3])
            if up:
                b = amm.best_arb_bounded(pi, pj)
                key = (b["profit0"] if b else 0.0, up["profit0"])
                if not best or key > best:
                    best = key
    return best


def test_pruned_pair_gap_matches_all_pairs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rng = random.Random(7)
    for trial in range(80):
        spread = 0.03 if trial % 2 else 0.002   # tight spreads: gaps close to the pruning threshold
        radar = Radar(NoRpc(), tmp_path / f"r{trial}.sqlite")
        radar.tokens[TOKEN] = {"symbol": "T", "decimals": 18}
        radar.tokens[USDC] = {"symbol": "USDC", "decimals": 6}
        for k in range(rng.randint(2, 40)):
            addr = "0x%040x" % (trial * 1000 + k + 1)
            fee = rng.choice([0.0, 0.0001, 0.0005, 0.003, 0.01, 0.05])
            radar._index_pool({"addr": addr, "kind": "v2", "token0": TOKEN, "token1": USDC, "fee": fee, "ok": 1})
            x = 10 ** rng.uniform(19, 24)
            radar.state[addr] = (x, x / 1e12 * 3000 * rng.uniform(1 - spread, 1 + spread))
        pair = next(iter(radar.pair_pools))
        radar._usd_cache = {}
        gap = radar.pair_gap(pair)
        ref = brute_force(radar, pair)
        if ref is None:
            assert gap is None
        else:
            to_usd = 1 / 10 ** 18 * radar.usd(pair[0]) if pair[0] == TOKEN else None
            assert gap is not None
            if to_usd:
                assert abs(gap["bounded_usd"] - ref[0] * to_usd) <= 1e-9 * max(1, ref[0] * to_usd)
                assert abs(gap["profit_usd"] - ref[1] * to_usd) <= 1e-9 * max(1, ref[1] * to_usd)
