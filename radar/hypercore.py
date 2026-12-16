"""HyperCore vs HyperEVM spread watcher: read-only, never trades.

Hyperliquid runs two venues on one chain: the HyperCore spot order book, and AMM pools on HyperEVM. Most Core
spot tokens are linked to an ERC-20 on HyperEVM (native HYPE to WHYPE), so the same asset trades in both places.
Every few seconds this reads the Core order book of each linked token and the state of its HyperEVM pools,
and simulates both round trips at a few sizes, after fees:

  core>evm   buy on the Core book (taker), sell into the best HyperEVM pool
  evm>core   buy from the best HyperEVM pool, sell on the Core book (taker)

It assumes inventory on both sides (moving tokens between Core and EVM takes a transfer, so a searcher would
hold both and rebalance now and then), and ignores HyperEVM gas (cents). The pool maths is constant product on
virtual reserves: exact inside the current tick interval (`provable`), an estimate beyond it.

Pools come from the hyperevm radar's database (logs/radar_hyperevm.sqlite, written by `radar@hyperevm`), so run
that too: it registers every pool that trades. Records go to logs/hypercore.sqlite:
  ticks     one row per token per poll: Core bid/ask, EVM price, best net profit per size and direction
  episodes  stretches when the $2k round trip stayed profitable: how long, how much, which pool

Run:    python -m radar.hypercore        Report: python -m radar.hypercore --report
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

from radar import amm
from radar.chain import SEL, Rpc
from radar.chains import CHAINS

logger = logging.getLogger("hypercore")

API = os.getenv("HC_API_URL", "https://api.hyperliquid.xyz/info")
HYPER = CHAINS["hyperevm"]
WHYPE = HYPER["wnative"]
USD_TOKENS = set(HYPER["stables"])
TAKER_FEE = float(os.getenv("HC_TAKER_FEE", 0.0007))     # Core spot taker fee, base tier (0.070%)
POLL_S = float(os.getenv("HC_POLL_S", 3))                 # l2Book weighs 2 of the 1200/min the API allows per IP
MIN_VOLUME_USD = float(os.getenv("HC_MIN_VOLUME_USD", 10_000))  # Core 24 h volume to be watched
SIZES = (500, 2_000, 10_000)                             # round-trip sizes in USD
EPISODE_SIZE, EPISODE_MIN_USD = 2_000, float(os.getenv("HC_EPISODE_MIN_USD", 1.0))
MAX_DEVIATION = 0.5   # a pool priced over 50% away from the Core mid is dead (liquidity out of range), not an edge
REFRESH_S = 900                                           # reload the token list and pools
LOGS = Path("logs")
DB_PATH, RADAR_DB, STATUS_PATH = LOGS / "hypercore.sqlite", LOGS / "radar_hyperevm.sqlite", LOGS / "hypercore_status.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS ticks (ts REAL, coin TEXT, symbol TEXT, core_bid REAL, core_ask REAL, evm_px REAL, pool TEXT,
    dir TEXT, net_500 REAL, net_2000 REAL, net_10000 REAL, provable_2000 INTEGER);
CREATE INDEX IF NOT EXISTS ticks_coin ON ticks (coin, ts);
CREATE TABLE IF NOT EXISTS episodes (coin TEXT, symbol TEXT, start REAL, end REAL, seconds REAL, max_net REAL,
    dir TEXT, pool TEXT, provable INTEGER);
"""


def info(body: dict) -> object:
    r = requests.post(API, json=body, timeout=10)
    r.raise_for_status()
    return r.json()


# --- execution maths ----------------------------------------------------------------------------
def book_buy(asks: List[dict], usd: float) -> Optional[float]:
    """Tokens received for `usd` taken from the asks, after the taker fee; None if the book is too thin."""
    got = 0.0
    for lv in asks:
        px, sz = float(lv["px"]), float(lv["sz"])
        take = min(usd, px * sz)
        got += take / px
        usd -= take
        if usd <= 1e-9:
            return got * (1 - TAKER_FEE)
    return None


def book_sell(bids: List[dict], tokens: float) -> Optional[float]:
    """USD received for `tokens` sold into the bids, after the taker fee; None if the book is too thin."""
    got = 0.0
    for lv in bids:
        px, sz = float(lv["px"]), float(lv["sz"])
        take = min(tokens, sz)
        got += take * px
        tokens -= take
        if tokens <= 1e-12:
            return got * (1 - TAKER_FEE)
    return None


def pool_out(x: float, y: float, g: float, dx: float) -> float:
    """Constant product: y received for dx in (raw units), fee g = 1 - fee."""
    return y * g * dx / (x + g * dx)


class Watcher:
    def __init__(self) -> None:
        LOGS.mkdir(exist_ok=True)
        self.db = sqlite3.connect(DB_PATH)
        self.db.executescript(SCHEMA)
        self.rpc = Rpc(",".join(HYPER["rpcs"]))
        self.coins: Dict[str, dict] = {}    # Core pair name -> {symbol, evm, decimals, pools: [...]}
        self.open: Dict[str, dict] = {}     # coin -> running episode
        self.loaded_at = 0.0
        self.counters: Dict[str, int] = {"polls": 0, "errors": 0}
        self.running = True

    # -- token list and pools --------------------------------------------------------------------
    def refresh(self) -> None:
        meta, ctxs = info({"type": "spotMetaAndAssetCtxs"})
        tokens = {t["index"]: t for t in meta["tokens"]}
        vol = {c["coin"]: float(c.get("dayNtlVlm") or 0) for c in ctxs}
        radar = sqlite3.connect(f"file:{RADAR_DB}?mode=ro", uri=True) if RADAR_DB.exists() else None
        decimals = dict(radar.execute("SELECT addr, decimals FROM tokens")) if radar else {}
        pools_by_token: Dict[str, list] = {}
        if radar:
            for addr, kind, t0, t1, fee, spacing, fee_known in radar.execute(
                    "SELECT addr, kind, token0, token1, fee, spacing, fee_known FROM pools WHERE ok=1 AND kind IN ('v2','v3','pcs3')"
                    " AND (stable IS NULL OR stable=0) AND fee IS NOT NULL"):
                for tok, quote, flip in ((t0, t1, False), (t1, t0, True)):
                    if quote in USD_TOKENS or quote == WHYPE:
                        pools_by_token.setdefault(tok, []).append(
                            {"addr": addr, "kind": kind, "fee": fee, "spacing": spacing, "quote": quote, "flip": flip,
                             "algebra": kind != "v2" and not fee_known})  # radar.scan: fee read from globalState
        coins = {}
        for u in meta["universe"]:
            base, quote = tokens[u["tokens"][0]], tokens[u["tokens"][1]]
            if quote["name"] != "USDC" or vol.get(u["name"], 0) < MIN_VOLUME_USD:
                continue
            evm = WHYPE if base["name"] == "HYPE" else ((base.get("evmContract") or {}).get("address") or "").lower()
            ext = (base.get("evmContract") or {}).get("evm_extra_wei_decimals") or 0
            dec = decimals.get(evm) if evm in decimals else base["weiDecimals"] + ext
            pools = [p for p in pools_by_token.get(evm, []) if dec is not None and decimals.get(p["quote"]) is not None]
            for p in pools:
                p["qdec"] = decimals[p["quote"]]
            if evm and pools:
                coins[u["name"]] = {"symbol": base["name"], "evm": evm, "decimals": dec, "pools": pools,
                                    "volume": vol[u["name"]]}
        if "@107" not in coins:  # HYPE/USDC: needed to price WHYPE-quoted pools
            coins["@107"] = {"symbol": "HYPE", "evm": WHYPE, "decimals": 18, "pools": [], "volume": vol.get("@107", 0)}
        self.coins = coins
        self.loaded_at = time.time()
        logger.info("watching %d Core tokens with HyperEVM pools: %s", len(coins),
                    ", ".join(f"{c['symbol']}({len(c['pools'])})" for c in coins.values()))

    # -- one poll --------------------------------------------------------------------------------
    def pool_states(self) -> Dict[str, Tuple[float, float, float, float, float]]:
        """Pool -> (token reserve, quote reserve, 1 - fee, cap token in, cap quote in), raw units."""
        pools = {p["addr"]: p for c in self.coins.values() for p in c["pools"]}
        plan = []
        for addr, p in pools.items():
            names = ["getReserves"] if p["kind"] == "v2" else ["globalState" if p["algebra"] else "slot0", "liquidity"]
            plan += [(addr, n) for n in names]
        calls = [self.rpc.eth_call(a, "0x" + SEL[n]) for a, n in plan]
        step = HYPER["batch"]
        with ThreadPoolExecutor(4) as ex:  # one batch per request: send them side by side
            parts = ex.map(lambda i: self.rpc.batch(calls[i:i + step], chunk=step), range(0, len(calls), step))
        out = [o for part in parts for o in part]
        raw: Dict[str, dict] = {}
        for (addr, n), o in zip(plan, out):
            raw.setdefault(addr, {})[n] = o if o and o != "0x" else None
        states = {}
        for addr, p in pools.items():
            r = raw.get(addr, {})
            try:
                if p["kind"] == "v2":
                    w = amm.words(r["getReserves"])
                    x, y, caps = float(w[0]), float(w[1]), (amm.INF, amm.INF)
                else:
                    s0 = amm.words(r.get("slot0") or r.get("globalState"))
                    x, y = amm.v3_virtual_reserves(s0[0], amm.words(r["liquidity"])[0])
                    caps = None
                    if p.get("spacing") and p["spacing"] > 0:
                        p_lo, p_hi = amm.interval_prices(amm.signed(s0[1]), p["spacing"], False)
                        caps = amm.interval_caps(x, y, p_lo, p_hi)  # pool order: (token0 in, token1 in)
                    caps = caps or (0.0, 0.0)
            except (TypeError, KeyError, IndexError, ValueError):
                continue
            if x <= 0 or y <= 0:
                continue
            if p["flip"]:  # orient as (token, quote)
                x, y, caps = y, x, (caps[1], caps[0])
            states[addr] = (x, y, 1.0 - p["fee"], caps[0], caps[1])
        return states

    def poll(self) -> None:
        if time.time() - self.loaded_at > REFRESH_S:
            self.refresh()
        with ThreadPoolExecutor(8) as ex:
            books = dict(zip(self.coins, ex.map(lambda c: info({"type": "l2Book", "coin": c}), self.coins)))
        states = self.pool_states()
        hype = books.get("@107", {}).get("levels")
        hype_usd = (float(hype[0][0]["px"]) + float(hype[1][0]["px"])) / 2 if hype and hype[0] and hype[1] else None
        now = time.time()
        rows = []
        for coin, c in self.coins.items():
            levels = (books.get(coin) or {}).get("levels")
            if not levels or not levels[0] or not levels[1] or not c["pools"]:
                continue
            bids, asks = levels
            mid = (float(bids[0]["px"]) + float(asks[0]["px"])) / 2
            best = {}   # size -> (net, dir, pool, provable)
            prices = {}
            for p in c["pools"]:
                st = states.get(p["addr"])
                q_usd = 1.0 if p["quote"] in USD_TOKENS else hype_usd
                if not st or not q_usd:
                    continue
                x, y, g, cap_x, cap_y = st
                tok_unit, q_unit = 10 ** c["decimals"], 10 ** p["qdec"]
                px = (y / q_unit) / (x / tok_unit) * q_usd
                if abs(px / mid - 1) > MAX_DEVIATION:
                    self.counters["dead_pool_skips"] = self.counters.get("dead_pool_skips", 0) + 1
                    continue
                prices[p["addr"]] = px
                for size in SIZES:
                    tokens = book_buy(asks, size)                       # core>evm
                    if tokens:
                        dx = tokens * tok_unit
                        net = pool_out(x, y, g, dx) / q_unit * q_usd - size
                        cand = (net, "core>evm", p["addr"], int(g * dx <= cap_x))
                        if size not in best or cand[0] > best[size][0]:
                            best[size] = cand
                    dy = size / q_usd * q_unit                           # evm>core
                    usd = book_sell(bids, pool_out(y, x, g, dy) / tok_unit)
                    if usd:
                        cand = (usd - size, "evm>core", p["addr"], int(g * dy <= cap_y))
                        if size not in best or cand[0] > best[size][0]:
                            best[size] = cand
            if EPISODE_SIZE not in best:
                continue
            net, direction, pool, provable = best[EPISODE_SIZE]
            evm_px = prices[pool]
            rows.append((now, coin, c["symbol"], float(bids[0]["px"]), float(asks[0]["px"]), evm_px, pool, direction,
                         best.get(500, (None,))[0], net, best.get(10_000, (None,))[0], provable))
            self._episode(coin, c["symbol"], now, net, direction, pool, provable)
        self.db.executemany("INSERT INTO ticks VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        self.db.commit()
        self.counters["polls"] += 1

    def _episode(self, coin: str, symbol: str, now: float, net: float, direction: str, pool: str, provable: int) -> None:
        ep = self.open.get(coin)
        if net >= EPISODE_MIN_USD:
            if not ep:
                self.open[coin] = {"start": now, "max": net, "dir": direction, "pool": pool, "provable": provable}
                self.counters["episodes"] = self.counters.get("episodes", 0) + 1
            elif net > ep["max"]:
                ep.update(max=net, dir=direction, pool=pool, provable=provable)
        elif ep:
            self.db.execute("INSERT INTO episodes VALUES (?,?,?,?,?,?,?,?,?)", (coin, symbol, ep["start"], now,
                            now - ep["start"], ep["max"], ep["dir"], ep["pool"], ep["provable"]))
            del self.open[coin]

    def run(self) -> None:
        last_status = 0.0
        while self.running:
            t0 = time.time()
            try:
                self.poll()
            except Exception as exc:  # keep watching through API/RPC hiccups
                self.counters["errors"] += 1
                logger.warning("poll error: %s", str(exc)[:200])
            if time.time() - last_status > 60:
                STATUS_PATH.write_text(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "coins": len(self.coins),
                                                   "open": list(self.open), **self.counters}), encoding="utf-8")
                logger.info("%s | open: %s", self.counters, ", ".join(self.coins[c]["symbol"] for c in self.open) or "-")
                last_status = time.time()
            time.sleep(max(0.0, POLL_S - (time.time() - t0)))


def report() -> None:
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    q = lambda sql, *p: db.execute(sql, p).fetchall()
    t0, t1, n = q("SELECT MIN(ts), MAX(ts), COUNT(DISTINCT ts) FROM ticks")[0]
    if not n:
        print("no data yet")
        return
    hours = (t1 - t0) / 3600
    print(f"{hours:.1f} h, {n} polls. Net = round-trip profit after Core taker fee {TAKER_FEE:.2%} and pool fee, before gas.")
    print(f"\n{'token':8s} {'polls':>6s} {'spread_bps':>10s} {'net$2k_med':>10s} {'>0 at 2k':>9s} {'best$500':>9s}"
          f" {'best$2k':>8s} {'best$10k':>9s} {'episodes':>8s} {'ep_med_s':>8s} {'ep_max$':>8s} {'provable':>8s}")
    for coin, sym, polls in q("SELECT coin, symbol, COUNT(*) FROM ticks GROUP BY coin ORDER BY MAX(net_2000) DESC"):
        nets = sorted(r[0] for r in q("SELECT net_2000 FROM ticks WHERE coin=?", coin))
        spread = q("SELECT AVG(ABS(evm_px - (core_bid + core_ask) / 2) / ((core_bid + core_ask) / 2)) * 1e4 FROM ticks"
                   " WHERE coin=? AND evm_px > 0", coin)[0][0]
        b5, b2, b10 = q("SELECT MAX(net_500), MAX(net_2000), MAX(net_10000) FROM ticks WHERE coin=?", coin)[0]
        eps = q("SELECT seconds, max_net, provable FROM episodes WHERE coin=? ORDER BY seconds", coin)
        f = lambda v: "-" if v is None else f"{v:,.1f}"
        print(f"{sym:8s} {polls:6d} {f(spread):>10s} {f(nets[len(nets) // 2]):>10s} {sum(v > 0 for v in nets) / polls:9.1%}"
              f" {f(b5):>9s} {f(b2):>8s} {f(b10):>9s} {len(eps):8d} {f(eps[len(eps) // 2][0] if eps else None):>8s}"
              f" {f(max((e[1] for e in eps), default=None)):>8s} {sum(e[2] for e in eps):8d}")
    print("\nspread_bps: mean distance of the EVM pool price from the Core mid. episodes: stretches with the $2k round"
          " trip >= $%.0f; provable: of those, how many stayed inside the pool's tick interval." % EPISODE_MIN_USD)


def main() -> None:
    ap = argparse.ArgumentParser(description="HyperCore vs HyperEVM spread watcher (read-only)")
    ap.add_argument("--report", action="store_true", help="summarise logs/hypercore.sqlite and exit")
    ap.add_argument("--polls", type=int, help="stop after this many polls")
    args = ap.parse_args()
    if args.report:
        report()
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    w = Watcher()
    signal.signal(signal.SIGINT, lambda *_: setattr(w, "running", False))
    if args.polls:
        w.refresh()
        for _ in range(args.polls):
            w.poll()
            time.sleep(POLL_S)
        return
    w.run()


if __name__ == "__main__":
    main()
