import pytest
from eth_abi import encode

from radar import amm
from radar.chain import SEL
from radar.scan import Radar

T0, T1 = "0x" + "11" * 20, "0x" + "22" * 20


def out(x, y, dx, fee_ppm):
    net = dx - dx * fee_ppm // 1_000_000
    return net * y // (x + net)


@pytest.mark.parametrize("ppm", [0, 500, 3000, 10500])
def test_implied_fee(ppm):
    x, y = 1440334642925504529751784, 357072829493794643404
    dx, dy = x // 1000, y // 1000
    assert amm.implied_fee(x, y, dx, out(x, y, dx, ppm), dy, out(y, x, dy, ppm)) == pytest.approx(ppm / 1e6, abs=1e-9)


def test_implied_fee_rejects_moved_reserves_and_missing_quotes():
    x, y = 10 ** 24, 10 ** 21
    dx, dy = x // 1000, y // 1000
    q0, q1 = out(x, y, dx, 3000), out(y, x, dy, 3000)
    assert amm.implied_fee(x * 101 // 100, y * 100 // 101, dx, q0, dy, q1) is None
    assert amm.implied_fee(x, y, dx, 0, dy, q1) is None


class FakeRpc:
    """Pools quoting with a given fee in ppm; None = getAmountOut reverts."""
    host = "fake"

    def __init__(self, fees):
        self.fees, self.x, self.y = fees, 10 ** 24, 10 ** 21

    def eth_call(self, to, data):
        return to, data

    def batch(self, calls):
        return [self._answer(*c) for c in calls]

    def _answer(self, to, data):
        if data.startswith("0x" + SEL["getReserves"]):
            return "0x" + encode(["uint256"] * 3, [self.x, self.y, 0]).hex()
        if data.startswith("0x" + SEL["getAmountOut"]) and self.fees[to] is not None:
            amount, token = int(data[10:74], 16), "0x" + data[-40:]
            r = (self.x, self.y) if token == T0 else (self.y, self.x)
            return "0x" + encode(["uint256"], [out(*r, amount, self.fees[to])]).hex()
        return None


def test_fees_measured_at_start_and_before_a_gap_opens(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    a, b, c = ("0x" + d * 40 for d in "abc")
    rpc = FakeRpc({a: 10500, b: 3000, c: None})
    radar = Radar(rpc, tmp_path / "r.sqlite")
    for addr in (a, b, c):
        radar._save_pool({"addr": addr, "kind": "sol", "token0": T0, "token1": T1, "fee": 0.003, "fee_known": 0, "ok": 1}, 1)
    radar.db.commit()
    radar = Radar(rpc, tmp_path / "r.sqlite")
    assert [radar.pools[p]["fee"] for p in (a, b, c)] == [0.0105, 0.003, 0.003]
    assert [radar.pools[p]["fee_known"] for p in (a, b, c)] == [1, 1, 0]
    assert radar.counters["sol_fees_unmeasured"] == 1 and radar.counters["fees_changed"] == 1
    rpc.fees[a] = 20000
    radar._refresh_fees((a, b))
    assert radar.pools[a]["fee"] == 0.02
