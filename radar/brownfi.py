"""BrownFi markout study on Robinhood Chain: read-only, never trades.

BrownFi V3 pools (factory 0x831880Bd3b331249DF63bacC6e21495e5e8f1eAA) do not price from their reserves: each swap is
quoted from a Pyth price (the factory accepts prices up to `minPriceAge` old, 6 h when checked) blended with an AMM
price, plus a spread and an inventory penalty. If the price a swap uses lags the market, the trader wins and the
pool's LPs lose.

The market reference is the chain's own Uniswap v3 pools, not Pyth: Hermes needs an API key since August 2026 and
its plans do not grant the tokenized-stock feeds BrownFi uses (Crypto.NVDAX/USD...). For each token the reference
is its most liquid Uniswap v3 pool against USDG (USDG = $1); its price at any moment is the sqrtPriceX96 of its last
Swap event. Log timestamps come from eth_getBlockByNumber (this RPC returns blockTimestamp = 0x0 in logs): exact for
BrownFi swap blocks, interpolated on a 1,000-block grid for the reference swaps. Uniswap trades raw tokens, so no uiMultiplier is involved.

For every BrownFi swap in the window this measures:
  staleness   the Pyth price the swap used vs the reference just before the swap's block, in bps
  markout     the trader's profit in USD (value received minus value paid at reference prices) just before the
              swap and 60 s later, after BrownFi's fee (amounts in the event already include it)
Systematically positive markouts mean informed or latency flow is harvesting the pools: an edge exists, and the
report shows which senders take it. Near-zero or negative markouts mean the pools price well.

Run: python -m radar.brownfi [--hours 168] [--pools-db logs/radar_robinhood.sqlite]   (writes logs/brownfi_markout.json)
"""

from __future__ import annotations

import argparse
import json
import logging
import statistics
import bisect
import sqlite3
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from eth_abi import decode, encode
from eth_utils import keccak

from radar.chain import Rpc

logger = logging.getLogger("brownfi")

RPC_URLS = "https://rpc.mainnet.chain.robinhood.com"  # daybreak caps eth_getLogs at 2,000 blocks
FACTORY = "0x831880Bd3b331249DF63bacC6e21495e5e8f1eAA"
USDG = "0x5fc5360d0400a0fd4f2af552add042d716f1d168"
HORIZONS = (0, 60)
PRE_S, POST_S = 300, 120  # reference window around each swap
REF_MAX_AGE_S = 300       # older reference prices are not used
LOG_CHUNK = 20_000         # blocks per eth_getLogs on the reference pools
TS_GRID = 1_000            # blocks between sampled timestamps (about 100 s)
V3_SWAP = "0x" + keccak(text="Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
Q64 = 2 ** 64
SWAP = "0x" + keccak(text="Swap(address,uint256,uint256,uint256,uint256,uint256,uint256,uint256,uint256,uint256,uint256,"
                          "uint256,uint256,address)").hex()
ORACLE_OF = "0x" + keccak(text="OracleOfUpdated(address,bytes32)").hex()


def _sel(sig: str) -> str:
    return "0x" + keccak(text=sig)[:4].hex()


class Study:
    def __init__(self, pools_db: str) -> None:
        self.rpc = Rpc(RPC_URLS)
        self.pools_db = pools_db
        self._ts: Dict[int, int] = {}
        self._ts_keys: List[int] = []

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

    def block_at(self, ts: int) -> int:
        """First block with timestamp >= ts (block times vary on this chain: no fixed-rate estimate)."""
        lo, hi = 0, self.rpc.block_number()
        while lo < hi:
            mid = (lo + hi) // 2
            if int(self.rpc.call("eth_getBlockByNumber", [hex(mid), False])["timestamp"], 16) < ts:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def references(self, tokens: List[str]) -> Dict[str, dict]:
        """token -> its most liquid Uniswap v3 pool against USDG, from the radar's pool registry."""
        db = sqlite3.connect(f"file:{self.pools_db}?mode=ro", uri=True)
        refs = {}
        for t in tokens:
            if t == USDG:
                continue
            best = None
            for (addr,) in db.execute("SELECT addr FROM pools WHERE ok=1 AND kind='v3' AND ((token0=? AND token1=?) OR "
                                      "(token0=? AND token1=?))", (t, USDG, USDG, t)):
                try:
                    liq = self.view(addr, "liquidity()", ["uint128"])[0]
                except Exception:
                    continue
                if not best or liq > best[1]:
                    best = (addr, liq)
            if best:
                refs[t] = {"pool": best[0], "token_is_0": t < USDG}
        return refs

    def load_timestamps(self, blocks: List[int]) -> None:
        """Timestamps of `blocks` (exact), kept sorted for interpolation by ts()."""
        blocks = sorted(set(blocks) - set(self._ts))
        for i in range(0, len(blocks), 200):
            part = blocks[i:i + 200]
            for b, r in zip(part, self.rpc.batch([("eth_getBlockByNumber", [hex(b), False]) for b in part], chunk=10)):
                if r:
                    self._ts[b] = int(r["timestamp"], 16)
        self._ts_keys = sorted(self._ts)

    def ts(self, block: int) -> float:
        if block in self._ts:
            return self._ts[block]
        i = bisect.bisect_left(self._ts_keys, block)
        lo, hi = self._ts_keys[max(0, i - 1)], self._ts_keys[min(len(self._ts_keys) - 1, i)]
        if hi == lo:
            return self._ts[lo]
        return self._ts[lo] + (self._ts[hi] - self._ts[lo]) * (block - lo) / (hi - lo)

    def ref_series(self, pool: str, windows: List[tuple]) -> List[tuple]:
        """(timestamp, block, logIndex, sqrtPriceX96) of the pool's swaps inside the block windows, sorted."""
        todo = [(x, min(b, x + LOG_CHUNK - 1)) for a, b in windows for x in range(a, b + 1, LOG_CHUNK)]
        out = []
        while todo:
            part, todo = todo[:10], todo[10:]
            res = self.rpc.batch([("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(b), "address": pool,
                                                    "topics": [V3_SWAP]}]) for a, b in part], chunk=10)
            for (a, b), logs in zip(part, res):
                if logs is None:  # too many logs or a hiccup: split the range
                    if b > a:
                        m = (a + b) // 2
                        todo += [(a, m), (m + 1, b)]
                    continue
                for lg in logs:
                    sqrt_p = int(lg["data"][2 + 64 * 2:2 + 64 * 3], 16)
                    bn = int(lg["blockNumber"], 16)
                    out.append((self.ts(bn), bn, int(lg["logIndex"], 16), sqrt_p))
        return sorted(set(out))

    def run(self, hours: float) -> dict:
        pairs = self.pairs()
        head = self.rpc.block_number()
        now = int(self.rpc.call("eth_getBlockByNumber", [hex(head), False])["timestamp"], 16)
        start = self.block_at(now - int(hours * 3600))
        bps = (head - start) / (hours * 3600)  # mean blocks per second over the window
        swaps = []
        for p in pairs:
            for b in range(start, head + 1, 10_000_000):
                for lg in self.rpc.call("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(b + 9_999_999, head)),
                                                         "address": p, "topics": [SWAP]}]):
                    swaps.append((p, lg))
        logger.info("%d swaps in %.0f h on %d pairs (blocks %d-%d, %.1f blocks/s)", len(swaps), hours, len(pairs),
                    start, head, bps)
        self.load_timestamps([int(lg["blockNumber"], 16) for _, lg in swaps] + list(range(start, head + 1, TS_GRID)) + [head])
        logger.info("%d block timestamps loaded", len(self._ts))
        tokens = sorted({t for m in pairs.values() for t in m["tokens"]})
        refs = self.references(tokens)
        logger.info("references: %s", {pairs_sym(pairs, t): r["pool"] for t, r in refs.items()})
        # Per reference token: block windows around the swaps that involve it, widened 2x for block-rate
        # variation, merged.
        series = {}
        for t, r in refs.items():
            spans = sorted((max(start - 1, int(lg["blockNumber"], 16) - int(2 * PRE_S * bps)),
                            min(head, int(lg["blockNumber"], 16) + int(2 * POST_S * bps)))
                           for p, lg in swaps if t in pairs[p]["tokens"])
            windows: List[list] = []
            for a, b in spans:
                if windows and a <= windows[-1][1] + 1:
                    windows[-1][1] = max(windows[-1][1], b)
                else:
                    windows.append([a, b])
            series[t] = self.ref_series(r["pool"], [tuple(w) for w in windows])
            logger.info("reference %s: %d swaps in %d windows (%d blocks)", pairs_sym(pairs, t), len(series[t]),
                        len(windows), sum(b - a + 1 for a, b in windows))

        def price(token: str, decimals: int, ts: int, before: tuple) -> Optional[tuple]:
            """(USD per whole token, age s) from the reference's last swap before `before` and at or before ts."""
            if token == USDG:
                return 1.0, 0
            s_ = series.get(token)
            if not s_:
                return None
            keys = [(x[1], x[2]) for x in s_]
            i = bisect.bisect_left(keys, before) - 1
            while i >= 0 and s_[i][0] > ts:
                i -= 1
            if i < 0 or ts - s_[i][0] > REF_MAX_AGE_S:
                return None
            raw = (s_[i][3] / 2 ** 96) ** 2           # token1 per token0, raw units
            usdg_per_raw = raw if refs[token]["token_is_0"] else 1 / raw
            return usdg_per_raw * 10 ** (decimals - 6), ts - s_[i][0]

        rows = []
        for p, lg in swaps:
            meta = pairs[p]
            v = decode(["uint256"] * 12, bytes.fromhex(lg["data"][2:]))
            a_in, a_out = (v[0], v[1]), (v[2], v[3])
            used = (v[6] / Q64, v[7] / Q64)
            bn = int(lg["blockNumber"], 16)
            t = self._ts.get(bn)
            if t is None:
                continue
            d = meta["decimals"]
            px = {}
            for h in HORIZONS:
                # h = 0: strictly before the swap's block (an arbitrage in the same block must not set the reference)
                before = (bn, -1) if h == 0 else (1 << 62, 0)
                px[h] = [price(meta["tokens"][k], d[k], t + h, before) for k in (0, 1)]
            if any(x is None for h in HORIZONS for x in px[h]):
                continue
            row = {"pair": "/".join(meta["symbols"]), "sender": "0x" + lg["topics"][1][-40:], "t": t, "block": bn,
                   "tx": lg["transactionHash"], "ref_age": max(px[0][k][1] for k in (0, 1))}
            for k in (0, 1):
                row[f"stale{k}_bps"] = (used[k] / px[0][k][0] - 1) * 1e4 if meta["tokens"][k] != USDG else None
            for h in HORIZONS:
                usd = lambda k, amt: amt / 10 ** d[k] * px[h][k][0]
                row[f"markout{h}"] = sum(usd(k, a_out[k]) - usd(k, a_in[k]) for k in (0, 1))
            row["volume"] = sum(a_in[k] / 10 ** d[k] * px[0][k][0] for k in (0, 1))
            rows.append(row)
        logger.info("%d of %d swaps priced (others: no reference swap within %d s)", len(rows), len(swaps), REF_MAX_AGE_S)
        return {"hours": hours, "pairs": pairs, "refs": refs, "swaps": len(swaps), "rows": rows}


def pairs_sym(pairs: Dict[str, dict], token: str) -> str:
    for m in pairs.values():
        if token in m["tokens"]:
            return m["symbols"][m["tokens"].index(token)]
    return token[:8]


def summarize(data: dict) -> None:
    rows = data["rows"]
    print(f"{len(rows)} of {data.get('swaps', len(rows))} swaps priced over {data['hours']:g} h. Markout = trader profit in "
          f"USD at Uniswap v3 reference prices, after fee. Staleness = |Pyth price used / reference - 1|.")
    by = defaultdict(list)
    for r in rows:
        by[r["pair"]].append(r)
    print(f"\n{'pair':14s} {'swaps':>5s} {'volume$':>10s} {'mo0$':>9s} {'mo60$':>9s} {'mo60>0':>7s} {'stale_med':>9s} "
          f"{'stale_p95':>9s} {'stale_max':>9s}")
    for pair, rs in sorted(by.items(), key=lambda kv: -sum(r["volume"] for r in kv[1])):
        st = sorted(abs(x) for r in rs for x in (r.get("stale0_bps"), r.get("stale1_bps")) if x is not None)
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
    ap.add_argument("--hours", type=float, default=168)
    ap.add_argument("--pools-db", default="logs/radar_robinhood.sqlite", help="radar pool registry (reference pools)")
    ap.add_argument("--report", action="store_true", help="summarize logs/brownfi_markout.json without fetching")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    out = Path("logs") / "brownfi_markout.json"
    if not args.report:
        data = Study(args.pools_db).run(args.hours)
        out.parent.mkdir(exist_ok=True)
        out.write_text(json.dumps(data, indent=1), encoding="utf-8")
    summarize(json.loads(out.read_text(encoding="utf-8")))


if __name__ == "__main__":
    main()
