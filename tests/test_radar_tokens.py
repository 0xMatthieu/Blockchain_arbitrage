"""Token metadata is fetched once per new token, without rescanning every pool each block."""
from eth_abi import encode

from radar.chain import SEL
from radar.scan import Radar

T0, T1, T2 = ("0x" + d * 40 for d in "123")


class TokenRpc:
    host = "fake"

    def __init__(self):
        self.asked = []

    def eth_call(self, to, data):
        return to, data

    def batch(self, calls):
        self.asked += [to for to, _ in calls]
        out = []
        for to, data in calls:
            if data == "0x" + SEL["decimals"]:
                out.append("0x" + encode(["uint256"], [18]).hex())
            else:
                out.append("0x" + encode(["string"], ["TK" + to[2]]).hex())
        return out


def test_new_tokens_registered_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rpc = TokenRpc()
    radar = Radar(rpc, tmp_path / "r.sqlite")
    radar._save_pool({"addr": "0x" + "a" * 40, "kind": "v2", "token0": T0, "token1": T1, "fee": 0.003, "ok": 1}, 1)
    radar._save_pool({"addr": "0x" + "b" * 40, "kind": "v2", "token0": T1, "token1": T2, "fee": 0.003, "ok": 0}, 1)  # unreadable
    radar._register_tokens(1)
    assert set(radar.tokens) == {T0, T1}
    assert radar.tokens[T0] == {"symbol": "TK1", "decimals": 18}
    rpc.asked.clear()
    radar._register_tokens(2)
    assert rpc.asked == []                      # nothing new: no calls
    radar._save_pool({"addr": "0x" + "c" * 40, "kind": "v2", "token0": T1, "token1": T2, "fee": 0.003, "ok": 1}, 3)
    radar._register_tokens(3)
    assert sorted(set(rpc.asked)) == [T2]       # only the new token
    radar.db.commit()
    # A restart picks up tokens of saved pools that never got metadata
    radar.db.execute("DELETE FROM tokens WHERE addr=?", (T2,))
    radar.db.commit()
    radar = Radar(rpc, tmp_path / "r.sqlite")
    rpc.asked.clear()
    radar._register_tokens(4)
    assert sorted(set(rpc.asked)) == [T2]
