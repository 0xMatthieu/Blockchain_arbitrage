"""BrownFi markout study on Robinhood Chain: read-only, never trades.

BrownFi V3 pools (factory 0x831880Bd3b331249DF63bacC6e21495e5e8f1eAA) do not price from their reserves: each swap is
quoted from a Pyth price (a pull oracle: the trader may push a fresh signed price in the same transaction, and the
factory accepts prices up to `minPriceAge` old, 6 h when checked) blended with an AMM price, plus a spread and an
inventory penalty. If the oracle price a swap uses lags the real market, the trader wins and the pool's LPs lose.

For every BrownFi swap in the window this measures, against Pyth's own price history (Hermes):
  staleness   the Pyth price the swap used vs Pyth's price at that second, in bps. Pyth stock prices are per
              share; if a stock pair shows ~0 staleness, the pool prices a raw token as one share and so
              ignores the token's uiMultiplier (markouts below value raw tokens at price x multiplier)
  markout     the trader's profit in USD (value received minus value paid, at Pyth prices) at the swap's second
              and 60 s later, after BrownFi's fee (amounts in the event already include it)
Systematically positive markouts mean informed or latency flow is harvesting the pools: an edge exists, and the
report shows which senders take it. Near-zero or negative markouts mean the pools price well.

Run: python -m radar.brownfi [--hours 24]   (writes logs/brownfi_markout.json)
"""

from __future__ import annotations

import argparse
import json
import logging
import statistics
import os
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

import requests
from eth_abi import decode, encode
from eth_utils import keccak

from radar.chain import Rpc

logger = logging.getLogger("brownfi")

RPC_URLS = "https://rpc.mainnet.chain.robinhood.com,https://robinhood.daybreak-rpc.network"
FACTORY = "0x831880Bd3b331249DF63bacC6e21495e5e8f1eAA"
BLOCK_S = 0.104
HERMES = "https://hermes.pyth.network/v2/updates/price/{t}"
HORIZONS = (0, 60)
Q64 = 2 ** 64
SWAP = "0x" + keccak(text="Swap(address,uint256,uint256,uint256,uint256,uint256,uint256,uint256,uint256,uint256,uint256,"
                          "uint256,uint256,address)").hex()
ORACLE_OF = "0x" + keccak(text="OracleOfUpdated(address,bytes32)").hex()


def _sel(sig: str) -> str:
    return "0x" + keccak(text=sig)[:4].hex()


class Study:
    def __init__(self) -> None:
        self.rpc = Rpc(RPC_URLS)
        self.session = requests.Session()
        # Hermes needs an API key since the Pyth Core upgrade (26 Aug 2026); without it every request is a 401.
        if os.getenv("PYTH_API_KEY"):
            self.session.headers["Authorization"] = "Bearer " + os.environ["PYTH_API_KEY"]
        self._hermes: Dict[tuple, Dict[str, float]] = {}

    def view(self, to: str, sig: str, out: List[str], types=(), args=()):
        data = _sel(sig) + (encode(list(types), list(args)).hex() if types else "")
        return decode(out, bytes.fromhex(self.rpc.call("eth_call", [{"to": to, "data": data}, "latest"])[2:]))

    def pairs(self) -> Dict[str, dict]:
        head = self.rpc.block_number()
        feeds: Dict[str, str] = {}
        for b in range(0, head + 1, 10_000_000):  # one topic and one address: 10M-block ranges are accepted
            for lg in self.rpc.call("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(b + 9_999_999, head)),
                                                     "address": FACTORY, "topics": [ORACLE_OF]}]):
                feeds["0x" + lg["topics"][1][-40:]] = lg["data"][2:66]
        out = {}
        for i in range(self.view(FACTORY, "allPairsLength()", ["uint256"])[0]):
            p = self.view(FACTORY, "allPairs(uint256)", ["address"], ["uint256"], [i])[0].lower()
            t = [self.view(p, f"token{k}()", ["address"])[0].lower() for k in (0, 1)]
            out[p] = {"tokens": t, "symbols": [self.view(x, "symbol()", ["string"])[0] for x in t],
                      "decimals": [self.view(x, "decimals()", ["uint8"])[0] for x in t],
                      "feeds": [feeds.get(x) for x in t],
                      "multipliers": [self._multiplier(x) for x in t]}
        return out

    def _multiplier(self, token: str) -> float:
        """uiMultiplier of a Robinhood stock token (1.0 for any other token). A raw stock token is worth the
        per-share price times this multiplier: dividends and splits move the multiplier, never balances."""
        try:
            return self.view(token, "uiMultiplier()", ["uint256"])[0] / 1e18
        except Exception:
            return 1.0

    def hermes(self, t: int, ids: List[str]) -> Dict[str, float]:
        """Pyth prices (USD) of `ids` at second t (the first second at or after t, up to 5 s later, with an update)."""
        key = (t, tuple(ids))
        if key in self._hermes:
            return self._hermes[key]
        prices: Dict[str, float] = {}
        for shift in range(6):
            for attempt in range(5):
                r = self.session.get(HERMES.format(t=t + shift), params=[("ids[]", i) for i in ids] + [("parsed", "true")],
                                     timeout=20)
                time.sleep(0.35)  # Hermes allows 30 requests / 10 s
                if r.status_code == 429:
                    time.sleep(2 + 2 * attempt)
                    continue
                break
            if r.status_code in (401, 403):
                raise SystemExit("Hermes refused the request (%d): set PYTH_API_KEY" % r.status_code)
            if r.status_code == 200:
                for f in r.json().get("parsed", []):
                    p = f["price"]
                    prices[f["id"]] = int(p["price"]) * 10 ** int(p["expo"])
                break
        self._hermes[key] = prices
        return prices

    def run(self, hours: float) -> dict:
        pairs = self.pairs()
        head = self.rpc.block_number()
        start = head - int(hours * 3600 / BLOCK_S)
        swaps = []
        for p, meta in pairs.items():
            for b in range(start, head + 1, 10_000_000):
                for lg in self.rpc.call("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(b + 9_999_999, head)),
                                                         "address": p, "topics": [SWAP]}]):
                    swaps.append((p, lg))
        logger.info("%d swaps in %.0f h on %d pairs", len(swaps), hours, len(pairs))
        blocks = sorted({int(lg["blockNumber"], 16) for _, lg in swaps})
        ts = {}
        res = self.rpc.batch([("eth_getBlockByNumber", [hex(b), False]) for b in blocks], chunk=10)
        for b, r in zip(blocks, res):
            if r:
                ts[b] = int(r["timestamp"], 16)
        rows = []
        for n, (p, lg) in enumerate(swaps):
            meta = pairs[p]
            if not all(meta["feeds"]):
                continue
            v = decode(["uint256"] * 12, bytes.fromhex(lg["data"][2:]))
            a_in, a_out = (v[0], v[1]), (v[2], v[3])
            used = (v[6] / Q64, v[7] / Q64)
            t = ts.get(int(lg["blockNumber"], 16))
            if t is None:
                continue
            ids = [f for f in meta["feeds"]]
            px = {h: self.hermes(t + h, ids) for h in HORIZONS}
            if any(len(px[h]) < 2 for h in HORIZONS):
                continue
            d = meta["decimals"]
            row = {"pair": "/".join(meta["symbols"]), "sender": "0x" + lg["topics"][1][-40:], "t": t,
                   "tx": lg["transactionHash"]}
            for k in (0, 1):
                ref = px[0][ids[k]]
                row[f"stale{k}_bps"] = (used[k] / ref - 1) * 1e4 if ref else None
            for h in HORIZONS:
                usd = lambda k, amt: amt / 10 ** d[k] * px[h][ids[k]] * meta["multipliers"][k]
                row[f"markout{h}"] = sum(usd(k, a_out[k]) - usd(k, a_in[k]) for k in (0, 1))
            row["volume"] = sum(a_in[k] / 10 ** d[k] * px[0][ids[k]] * meta["multipliers"][k] for k in (0, 1))
            rows.append(row)
            if n % 100 == 0:
                logger.info("%d/%d swaps priced", n, len(swaps))
        return {"hours": hours, "pairs": pairs, "rows": rows}


def summarize(data: dict) -> None:
    rows = data["rows"]
    print(f"{len(rows)} swaps priced over {data['hours']:g} h. Markout = trader profit in USD at Pyth prices, after fee.")
    by = defaultdict(list)
    for r in rows:
        by[r["pair"]].append(r)
    print(f"\n{'pair':14s} {'swaps':>5s} {'volume$':>10s} {'mo0$':>9s} {'mo60$':>9s} {'mo60>0':>7s} {'stale_med':>9s} "
          f"{'stale_p95':>9s} {'stale_max':>9s}")
    for pair, rs in sorted(by.items(), key=lambda kv: -sum(r["volume"] for r in kv[1])):
        st = sorted(abs(r["stale0_bps"]) for r in rs if r.get("stale0_bps") is not None)
        pick = lambda q: st[min(len(st) - 1, int(q * len(st)))] if st else float("nan")
        print(f"{pair:14s} {len(rs):5d} {sum(r['volume'] for r in rs):10,.0f} {sum(r['markout0'] for r in rs):9,.1f} "
              f"{sum(r['markout60'] for r in rs):9,.1f} {sum(r['markout60'] > 0 for r in rs) / len(rs):7.0%} "
              f"{pick(0.5):9.1f} {pick(0.95):9.1f} {pick(1.0):9.1f}")
    senders = defaultdict(lambda: [0, 0.0, 0.0])
    for r in rows:
        s = senders[r["sender"]]
        s[0] += 1
        s[1] += r["markout60"]
        s[2] += r["volume"]
    print("\nTop senders by 60 s markout (who wins against the pools):")
    for addr, (n, mo, vol) in sorted(senders.items(), key=lambda kv: -kv[1][1])[:10]:
        print(f"  {addr} swaps {n:4d} volume ${vol:10,.0f} markout60 ${mo:9,.1f} ({mo / vol * 1e4 if vol else 0:6.1f} bps)")
    total_vol = sum(r["volume"] for r in rows)
    total_mo = sum(r["markout60"] for r in rows)
    print(f"\nAll swaps: volume ${total_vol:,.0f}, trader markout60 ${total_mo:,.1f} "
          f"({total_mo / total_vol * 1e4 if total_vol else 0:.1f} bps of volume)")


def main() -> None:
    ap = argparse.ArgumentParser(description="BrownFi markout study (read-only)")
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--report", action="store_true", help="summarize logs/brownfi_markout.json without fetching")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    out = Path("logs") / "brownfi_markout.json"
    if not args.report:
        data = Study().run(args.hours)
        out.parent.mkdir(exist_ok=True)
        out.write_text(json.dumps(data, indent=1), encoding="utf-8")
    summarize(json.loads(out.read_text(encoding="utf-8")))


if __name__ == "__main__":
    main()
