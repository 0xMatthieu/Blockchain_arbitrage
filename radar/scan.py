"""Inefficiency radar for EVM DEX pools (Base by default, RADAR_CHAIN to pick another): read-only, never trades.

Every block it reads the price events of all DEX pools (Uniswap V2/V3/V4, Aerodrome, Slipstream, Pancake V3),
keeps a constant-product view of each pool, and for every token pair with two or more pools computes the
best two-pool arbitrage after fees. It records:

  gaps     a pair whose provable arbitrage (a lower bound: concentrated pools only within their current
           tick interval, where the maths is exact) exceeds RADAR_MIN_PROFIT_USD at the end of a block: when it opened,
           how long it stayed open, its peak size, and whether an arbitrage transaction or ordinary trading
           closed it. Gaps that stay open for long are the interesting ones: nobody is competing there
           (or the token cannot really be traded: transfer tax, honeypot, model error).
  arbs     transactions that traded two pools of one pair in opposite directions in the same transaction:
           who competes on which pairs, and whether they act inside the block (no gap ever seen at a block
           boundary) or after a visible gap.
  created  new pools as factories create them, to see how young pools behave.

Run:    python -m radar.scan            (Ctrl+C to stop; resumes from the last block it saw if under 2 min old)
        RADAR_CHAIN=robinhood python -m radar.scan     (chains: radar/chains.py)
Report: python -m radar.report [--chain robinhood];  python -m radar.compare  (all chains side by side)
Data:   logs/radar.sqlite, logs/radar_status.json for Base; logs/radar_<chain>.sqlite, logs/radar_<chain>_status.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sqlite3
import time
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from eth_abi import decode, encode
from eth_utils import keccak

from radar import amm
from radar.chain import (
    CHAIN, CHAIN_NAME, CREATE_TOPICS, INIT_V4, LIQUIDITY_TOPICS, MODIFY_V4, NATIVE, POOL_CREATED_V3, PRICE_TOPICS,
    PUBLIC_CONTRACTS, QUOTE, SEL, STABLES, USDC, V4_POOL_MANAGER, V4_POSITION_MANAGERS, WETH, Rpc,
)

logger = logging.getLogger("radar")

LOGS_DIR = Path("logs")
_SUFFIX = "" if CHAIN_NAME == "base" else "_" + CHAIN_NAME  # Base keeps the original file names
DB_PATH = LOGS_DIR / f"radar{_SUFFIX}.sqlite"
STATUS_PATH = LOGS_DIR / f"radar{_SUFFIX}_status.json"

MIN_PROFIT_USD = float(os.getenv("RADAR_MIN_PROFIT_USD", 1.0))     # gap threshold, after pool fees, before gas
MIN_DEPTH_USD = float(os.getenv("RADAR_MIN_DEPTH_USD", 2000))      # ignore pools thinner than this (one side)
BLOCK_S = float(os.getenv("RADAR_BLOCK_S", CHAIN["block_s"]))     # e.g. Base 0.2 s since 2026 (was 2 s)
EXPIRE_BLOCKS = int(float(os.getenv("RADAR_EXPIRE_S", 1800)) / BLOCK_S)   # open 30 min: close as "expired", then cool down
COOLDOWN_BLOCKS = int(float(os.getenv("RADAR_COOLDOWN_S", 3600)) / BLOCK_S)
MAX_LAG = int(float(os.getenv("RADAR_MAX_LAG_S", 120)) / BLOCK_S)       # 2 min behind: skip to the chain head
MAX_RANGE = int(os.getenv("RADAR_MAX_RANGE", CHAIN["max_range"]))  # blocks per eth_getLogs
POLL_S = float(os.getenv("RADAR_POLL_S", 5))                      # wait between fetches once caught up
HEAD_MARGIN = int(os.getenv("RADAR_HEAD_MARGIN", 2))              # stay behind the head: load-balanced nodes disagree
V2_DEFAULT_FEE = 0.003                                             # Uniswap V2 forks; real fee varies by fork

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS tokens (addr TEXT PRIMARY KEY, symbol TEXT, decimals INTEGER);
CREATE TABLE IF NOT EXISTS pools (addr TEXT PRIMARY KEY, kind TEXT, token0 TEXT, token1 TEXT, fee REAL,
    fee_known INTEGER, stable INTEGER, hooks TEXT, ok INTEGER, first_seen_block INTEGER, created_block INTEGER);
CREATE TABLE IF NOT EXISTS gaps (id INTEGER PRIMARY KEY, token_a TEXT, token_b TEXT, buy_pool TEXT, sell_pool TEXT,
    open_block INTEGER, close_block INTEGER, blocks_open INTEGER, open_profit_usd REAL, max_profit_usd REAL,
    outcome TEXT, closer_tx TEXT, closer_from TEXT, closer_to TEXT, approx INTEGER, opened_at TEXT);
CREATE TABLE IF NOT EXISTS arbs (tx TEXT, block INTEGER, token_a TEXT, token_b TEXT, pools TEXT, sender TEXT,
    to_addr TEXT, gap_seen INTEGER, PRIMARY KEY (tx, token_a, token_b));
CREATE TABLE IF NOT EXISTS created (pool TEXT PRIMARY KEY, kind TEXT, block INTEGER, token0 TEXT, token1 TEXT);
"""
# Columns added after the first release: (table, column, type).
MIGRATIONS = [("pools", "spacing", "INTEGER"), ("gaps", "open_bounded_usd", "REAL"), ("gaps", "max_bounded_usd", "REAL"),
              ("arbs", "via", "TEXT")]
CL_KINDS = ("v3", "pcs3", "v4")  # concentrated liquidity


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canon(token: str) -> str:
    """The native coin (Uniswap V4's 0x0) and its wrapped token are the same asset for arbitrage purposes."""
    return WETH if token == NATIVE else token


class Radar:
    def __init__(self, rpc: Rpc, db_path: Path = DB_PATH, logs_rpc: Optional[Rpc] = None) -> None:
        self.rpc = rpc                    # point lookups: pool metadata, tokens, transactions
        self.logs_rpc = logs_rpc or rpc   # head and eth_getLogs: the bulk of the traffic
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path)
        self.db.executescript(SCHEMA)
        for table, column, typ in MIGRATIONS:
            if column not in {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {typ}")
        self.tokens: Dict[str, dict] = {r[0]: {"symbol": r[1], "decimals": r[2]} for r in self.db.execute("SELECT * FROM tokens")}
        self.pools: Dict[str, dict] = {}
        self.pair_pools: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
        self._missing_tokens: Set[str] = set()   # tokens of usable pools without metadata yet
        for r in self.db.execute("SELECT addr, kind, token0, token1, fee, fee_known, stable, hooks, ok, created_block, spacing FROM pools"):
            self._index_pool({"addr": r[0], "kind": r[1], "token0": r[2], "token1": r[3], "fee": r[4], "fee_known": r[5],
                              "stable": r[6], "hooks": r[7], "ok": r[8], "created_block": r[9], "spacing": r[10]})
        self.state: Dict[str, Tuple[float, float]] = {}       # pool -> (reserve0, reserve1) raw, pool's own order
        self.cl: Dict[str, List[int]] = {}                    # concentrated pool -> [sqrtPriceX96, liquidity, tick]
        self._need_spacing: Set[str] = set()
        self.open_gaps: Dict[Tuple[str, str], dict] = {}
        self.cooldown: Dict[Tuple[str, str], int] = {}
        self.counters = defaultdict(int)
        self.last_block = int((self.db.execute("SELECT v FROM meta WHERE k='last_block'").fetchone() or ["0"])[0])
        self.started_at = now_iso()
        self._recheck_stable()
        self._recheck_sol_fees()
        self._usd_cache: Dict[str, Optional[float]] = {}
        self.running = True

    # -- registry --------------------------------------------------------------------------------
    def _index_pool(self, p: dict) -> None:
        self.pools[p["addr"]] = p
        if p.get("ok"):
            # Tracked here, not by scanning every pool per block: that scan grew with the pool count
            # (100k+ on Base) until it alone took longer than a 0.2 s block.
            self._missing_tokens.update(canon(t) for t in (p.get("token0"), p.get("token1")) if t and canon(t) not in self.tokens)
        if p.get("ok") and p.get("token0") and p.get("token1"):
            a, b = sorted((canon(p["token0"]), canon(p["token1"])))
            if a != b:
                p["pair"] = (a, b)
                p["flip"] = canon(p["token0"]) != a
                self.pair_pools[(a, b)].add(p["addr"])

    def _save_pool(self, p: dict, block: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO pools (addr, kind, token0, token1, fee, fee_known, stable, hooks, ok,"
                        " first_seen_block, created_block, spacing) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (p["addr"], p["kind"], p.get("token0"), p.get("token1"), p.get("fee"), p.get("fee_known", 0),
                         p.get("stable", 0), p.get("hooks"), p.get("ok", 0), block, p.get("created_block"), p.get("spacing")))
        self._index_pool(p)

    def register(self, new: Dict[str, str], block: int) -> None:
        """Fetch metadata (and current state, where cheap) of pools seen for the first time."""
        v4 = [a for a, k in new.items() if k == "v4"]
        other = [(a, k) for a, k in new.items() if k != "v4"]
        calls, plan = [], []
        for addr, kind in other:
            names = ["token0", "token1"] + (["fee", "slot0", "globalState", "liquidity", "tickSpacing"] if kind in ("v3", "pcs3") else ["getReserves"])
            if kind == "sol":
                names += ["stable", "factory", "symbol"]
            for n in names:
                calls.append(self.rpc.eth_call(addr, "0x" + SEL[n]))
                plan.append((addr, n))
        for pid in v4:
            for i, call in enumerate(_pool_key_calls(self.rpc, pid)):
                calls.append(call)
                plan.append((pid, f"poolKeys{i}"))
        res: Dict[str, dict] = defaultdict(dict)
        for (addr, n), out in zip(plan, self.rpc.batch(calls)):
            res[addr][n] = out if out and out != "0x" else None

        fee_calls, fee_plan = [], []
        for addr, kind in other:
            r = res[addr]
            created = self.db.execute("SELECT block FROM created WHERE pool=?", (addr,)).fetchone()
            p = {"addr": addr, "kind": kind, "ok": 0, "created_block": created[0] if created else None}
            try:
                p["token0"] = amm.word_address(amm.words(r["token0"])[0])
                p["token1"] = amm.word_address(amm.words(r["token1"])[0])
                if kind in ("v3", "pcs3"):
                    # Algebra pools emit the Uniswap V3 Swap event but expose globalState() = (price, tick, fee, ...)
                    # instead of slot0() and fee(); their fee is dynamic, so the one read here is a snapshot.
                    algebra = not r.get("slot0") and r.get("globalState")
                    slot0 = amm.words(r["globalState"] if algebra else r["slot0"])
                    p["fee"], p["fee_known"] = (slot0[2] / 1e6, 0) if algebra else (amm.words(r["fee"])[0] / 1e6, 1)
                    liq = amm.words(r["liquidity"])[0]
                    self.cl[addr] = [slot0[0], liq, amm.signed(slot0[1])]
                    self.state[addr] = amm.v3_virtual_reserves(slot0[0], liq)
                    p["spacing"] = amm.signed(amm.words(r["tickSpacing"])[0]) if r.get("tickSpacing") else None
                else:
                    w = amm.words(r["getReserves"])
                    self.state[addr] = (float(w[0]), float(w[1]))
                    p["fee"], p["fee_known"] = V2_DEFAULT_FEE, 0
                if kind == "sol":
                    # Some Solidly forks (e.g. "StableV2 AMM" pools on Base) have no stable(): their symbol says it.
                    p["stable"] = amm.words(r["stable"])[0] if r.get("stable") else _symbol_stable(r.get("symbol"))
                    if r.get("factory"):
                        factory = amm.word_address(amm.words(r["factory"])[0])
                        data = "0x" + SEL["getFee"] + encode(["address", "bool"], [addr, bool(p["stable"])]).hex()
                        fee_calls.append(self.rpc.eth_call(factory, data))
                        fee_plan.append(p)
                p["ok"] = 1
            except (TypeError, KeyError, IndexError, ValueError):
                self.counters["pools_unreadable"] += 1
            self._save_pool(p, block)
        for p, out in zip(fee_plan, self.rpc.batch(fee_calls) if fee_calls else []):
            if out and out != "0x":
                bps = amm.words(out)[0]
                if 0 < bps < 1000:  # Aerodrome/Velodrome factories return basis points
                    p["fee"], p["fee_known"] = bps / 10_000, 1
                    self._save_pool(p, block)
        self._quote_fees([a for a, k in other if k == "sol"])
        for pid in v4:
            p = {"addr": pid, "kind": "v4", "ok": 0}
            for i in range(len(V4_POSITION_MANAGERS)):
                out = res[pid].get(f"poolKeys{i}")
                if not out or len(out) < 2 + 64 * 5:
                    continue
                key = decode(["address", "address", "uint24", "int24", "address"], bytes.fromhex(out[2:2 + 64 * 5]))
                if "0x" + keccak(encode(["address", "address", "uint24", "int24", "address"], list(key))).hex() == pid:
                    p.update(token0=key[0].lower(), token1=key[1].lower(), hooks=key[4].lower(), ok=1, spacing=key[3],
                             fee=None if key[2] & 0x800000 else key[2] / 1e6, fee_known=0 if key[2] & 0x800000 else 1)
                    break
            if not p["ok"]:
                self.counters["v4_unresolved"] += 1
            self._save_pool(p, block)
        self._register_tokens(block)

    def _recheck_stable(self) -> None:
        """At start: Solidly pools saved as volatile because stable() reverted may be stable-curve pools."""
        rows = [p for p in self.pools.values() if p["kind"] == "sol" and p.get("ok") and not p.get("stable")]
        for _ in range(3):  # public endpoints drop part of a big batch: retry the unanswered
            if not rows:
                break
            outs = self.rpc.batch([self.rpc.eth_call(p["addr"], "0x" + SEL["symbol"]) for p in rows])
            missed = []
            for p, out in zip(rows, outs):
                if out is None:
                    missed.append(p)
                elif _symbol_stable(out):
                    p["stable"] = 1
                    self.db.execute("UPDATE pools SET stable=1 WHERE addr=?", (p["addr"],))
                    self.counters["stable_rechecked"] += 1
            rows = missed
        self.counters["stable_unchecked"] = len(rows)
        self.db.commit()

    def _recheck_sol_fees(self) -> None:
        """At start: measure the still guessed fees of volatile Solidly pools that share their pair with another pool."""
        rows = [a for a, p in self.pools.items() if p["kind"] == "sol" and p.get("pair") and not p.get("stable")
                and not p.get("fee_known") and len(self.pair_pools[p["pair"]]) > 1]
        self.counters["sol_fees_unmeasured"] = len(self._quote_fees(rows))
        self.db.commit()

    def _quote_fees(self, addrs: Sequence[str], rounds: int = 2) -> List[str]:
        """Measure the fee of volatile Solidly pools from their own getAmountOut(); returns the pools left unmeasured.

        Some forks have no getFee() on the factory, so the fee stored at discovery is a guess (0.3% for a pool
        that charges 1.05%, say). A pool that gives no consistent quote keeps the fee it had.
        """
        todo = [a for a in addrs if self.pools[a].get("ok") and not self.pools[a].get("stable")]
        for _ in range(rounds):  # unanswered calls, or a swap between the two reads
            if not todo:
                break
            sized = {}
            for a, out in zip(todo, self.rpc.batch([self.rpc.eth_call(a, "0x" + SEL["getReserves"]) for a in todo])):
                w = amm.words(out) if out and out != "0x" else []
                if len(w) >= 2 and min(w[:2]) >= 10_000_000:  # smaller: integer rounding would hide the fee
                    sized[a] = (w[0] // 1000, w[1] // 1000)
            calls = []
            for a, (dx, dy) in sized.items():
                calls.append(self.rpc.eth_call(a, "0x" + SEL["getReserves"]))
                for amount, token in ((dx, self.pools[a]["token0"]), (dy, self.pools[a]["token1"])):
                    calls.append(self.rpc.eth_call(a, "0x" + SEL["getAmountOut"] + encode(["uint256", "address"], [amount, token]).hex()))
            outs = self.rpc.batch(calls) if calls else []
            for i, (a, (dx, dy)) in enumerate(sized.items()):
                try:
                    res, q0, q1 = (amm.words(o) for o in outs[3 * i:3 * i + 3])
                    fee = amm.implied_fee(res[0], res[1], dx, q0[0], dy, q1[0])
                except (ValueError, IndexError):
                    continue
                if fee is None:
                    continue
                todo.remove(a)
                p = self.pools[a]
                if abs(fee - p["fee"]) > 1.5e-5:  # beyond rounding
                    p["fee"] = fee
                    self.counters["fees_changed"] += 1
                p["fee_known"] = 1
                self.db.execute("UPDATE pools SET fee=?, fee_known=1 WHERE addr=?", (p["fee"], a))
        return todo

    def _refresh_fees(self, addrs: Sequence[str]) -> None:
        """Re-read the fee of concentrated pools (many, such as Algebra and some V3 forks, change it swap by swap)
        and measure that of Solidly pools."""
        self._quote_fees([a for a in addrs if self.pools[a]["kind"] == "sol"])
        cl = [a for a in addrs if self.pools[a]["kind"] in ("v3", "pcs3")]
        calls = [self.rpc.eth_call(a, "0x" + SEL["globalState" if self.pools[a].get("fee_known") == 0 else "fee"]) for a in cl]
        for a, out in zip(cl, self.rpc.batch(calls) if calls else []):
            if out and out != "0x":
                w = amm.words(out)
                fee = (w[2] if self.pools[a].get("fee_known") == 0 else w[0]) / 1e6
                if fee != self.pools[a]["fee"]:
                    self.pools[a]["fee"] = fee
                    self.counters["fees_changed"] += 1

    def _fill_spacing(self, block: int) -> None:
        """Tick spacing of concentrated pools registered before it was stored."""
        todo = sorted(a for a in self._need_spacing if a in self.pools)
        self._need_spacing.clear()
        if not todo:
            return
        plan = [(a, c) for a in todo for c in (_pool_key_calls(self.rpc, a) if self.pools[a]["kind"] == "v4"
                                                else [self.rpc.eth_call(a, "0x" + SEL["tickSpacing"])])]
        found: Dict[str, int] = {}
        for (addr, _), out in zip(plan, self.rpc.batch([c for _, c in plan])):
            try:
                w = amm.words(out)
                spacing = amm.signed(w[3] if self.pools[addr]["kind"] == "v4" else w[0])
            except (ValueError, IndexError):
                continue
            if spacing > 0:
                found.setdefault(addr, spacing)  # V4: first PositionManager that knows the pool
        for addr in todo:
            p = self.pools[addr]
            p["spacing"] = found.get(addr, 0)  # 0: unknown for good, never bounded
            if p["spacing"] and p["spacing"] > 0:
                self.db.execute("UPDATE pools SET spacing=? WHERE addr=?", (p["spacing"], addr))

    def _register_tokens(self, block: int) -> None:
        missing = sorted(t for t in self._missing_tokens if t not in self.tokens)
        self._missing_tokens.clear()
        if not missing:
            return
        calls = [c for t in missing for c in (self.rpc.eth_call(t, "0x" + SEL["decimals"]), self.rpc.eth_call(t, "0x" + SEL["symbol"]))]
        out = self.rpc.batch(calls)
        for i, t in enumerate(missing):
            dec, sym = out[2 * i], out[2 * i + 1]
            decimals = amm.words(dec)[0] if dec and dec != "0x" else None
            symbol = _decode_symbol(sym)
            if decimals is None or decimals > 36:
                decimals = None
            self.tokens[t] = {"symbol": symbol, "decimals": decimals}
            self.db.execute("INSERT OR REPLACE INTO tokens VALUES (?,?,?)", (t, symbol, decimals))

    # -- prices ----------------------------------------------------------------------------------
    def oriented(self, addr: str) -> Optional[Tuple[float, float, float, float, float]]:
        """(reserve of pair token a, reserve of pair token b, 1 - fee, cap_a_in, cap_b_in) or None if unusable.

        The caps are the most the pool can absorb while the maths stays exact: unlimited for constant-product
        pools, the current tick-spacing interval for concentrated ones, zero when that is unknown or when a
        Uniswap V4 hook can change the outcome.
        """
        p = self.pools.get(addr)
        st = self.state.get(addr)
        if not p or not st or not p.get("pair") or p.get("stable") or p.get("fee") is None:
            return None
        x, y = st
        if p["flip"]:
            x, y = y, x
        if p["kind"] not in CL_KINDS:
            return x, y, 1.0 - p["fee"], amm.INF, amm.INF
        c = self.cl.get(addr)
        hooked = p["kind"] == "v4" and p.get("hooks") not in (None, NATIVE)
        if hooked or not c or not p.get("spacing") or p["spacing"] <= 0:
            return x, y, 1.0 - p["fee"], 0.0, 0.0
        p_lo, p_hi = amm.interval_prices(c[2], p["spacing"], p["flip"])
        cap_a, cap_b = amm.interval_caps(x, y, p_lo, p_hi)
        return x, y, 1.0 - p["fee"], cap_a, cap_b

    def _price_in(self, token: str, quote: str) -> Optional[float]:
        """Human units of `quote` per 1 `token`, from the deepest pool of that pair."""
        pair = tuple(sorted((token, quote)))
        best, best_depth = None, 0.0
        dt, dq = self.tokens.get(token, {}).get("decimals"), self.tokens.get(quote, {}).get("decimals")
        if dt is None or dq is None:
            return None
        for addr in self.pair_pools.get(pair, ()):
            o = self.oriented(addr)
            if not o:
                continue
            ra, rb = o[0], o[1]
            r_tok, r_q = (ra, rb) if pair[0] == token else (rb, ra)
            if r_tok <= 0 or r_q <= best_depth:
                continue
            best, best_depth = (r_q / 10 ** dq) / (r_tok / 10 ** dt), r_q
        return best

    def usd(self, token: str) -> Optional[float]:
        if token in self._usd_cache:
            return self._usd_cache[token]
        if token in STABLES:
            v = 1.0
        elif token == QUOTE:
            v = self._price_in(QUOTE, USDC)
        else:
            v = self._price_in(token, USDC)
            if v is None:
                q, quote_usd = self._price_in(token, QUOTE), self.usd(QUOTE)
                v = q * quote_usd if q and quote_usd else None
        self._usd_cache[token] = v
        return v

    def depth_usd(self, addr: str, o: Optional[tuple] = None) -> float:
        p, o = self.pools[addr], o or self.oriented(addr)
        if not o:
            return 0.0
        best = 0.0
        for token, reserve in zip(p["pair"], o[:2]):
            dec, px = self.tokens.get(token, {}).get("decimals"), self.usd(token)
            if dec is not None and px:
                best = max(best, reserve / 10 ** dec * px)
        return best

    def pair_gap(self, pair: Tuple[str, str]) -> Optional[dict]:
        a, b = pair
        da, db = self.tokens.get(a, {}).get("decimals"), self.tokens.get(b, {}).get("decimals")
        if da is None or db is None:
            return None
        usable = []   # (price b per a, pool, oriented), sorted by price
        for addr in self.pair_pools.get(pair, ()):
            o = self.oriented(addr)
            if o and o[0] > 0 and o[1] > 0 and o[2] > 0 and self.depth_usd(addr, o) >= MIN_DEPTH_USD:
                usable.append((o[1] / o[0], addr, o))
        if len(usable) < 2:
            return None
        if self.usd(a):
            to_usd = lambda amount, pool: amount / 10 ** da * self.usd(a)
        elif self.usd(b):
            to_usd = lambda amount, pool: amount * amm.mid_price(pool[0], pool[1]) / 10 ** db * self.usd(b)
        else:
            return None
        # Buying in pool i and selling in pool j pays only if P_j * g_i * g_j > P_i (amm.best_route: k > m), so
        # with pools sorted by price, pool i needs comparing only with pools priced above P_i / (g_i * g_max).
        # Exact pruning: busy pairs (WETH/USDC: 200+ pools) made the all-pairs loop the per-block bottleneck.
        usable.sort(key=lambda u: u[0])
        prices = [u[0] for u in usable]
        g_max = max(u[2][2] for u in usable)
        best = None
        for i, (price_i, pool_i, pi) in enumerate(usable):
            for j in range(bisect_right(prices, price_i / (pi[2] * g_max), lo=i + 1), len(usable)):
                pool_j, pj = usable[j][1], usable[j][2]
                upper = amm.best_arb(pi[:3], pj[:3])
                if not upper:
                    continue
                bounded = amm.best_arb_bounded(pi, pj)
                pools = (pool_i, pool_j)
                gap = {"profit_usd": to_usd(upper["profit0"], pi), "bounded_usd": to_usd(bounded["profit0"], pi) if bounded else 0.0,
                       "buy_pool": pools[upper["buy"]], "sell_pool": pools[upper["sell"]],
                       "approx": int(any(self.pools[p]["kind"] in CL_KINDS for p in pools))}
                if not best or (gap["bounded_usd"], gap["profit_usd"]) > (best["bounded_usd"], best["profit_usd"]):
                    best = gap
        return best

    # -- per block -------------------------------------------------------------------------------
    def process(self, logs: List[dict]) -> None:
        by_block: Dict[int, List[dict]] = defaultdict(list)
        new: Dict[str, str] = {}
        for lg in logs:
            if not lg.get("topics"):
                continue
            t0, addr = lg["topics"][0], lg["address"].lower()
            kind = PRICE_TOPICS.get(t0)
            if kind == "v4":
                if addr != V4_POOL_MANAGER:
                    continue
                addr = lg["topics"][1]
            if t0 in (INIT_V4, MODIFY_V4) and addr != V4_POOL_MANAGER:
                continue
            by_block[int(lg["blockNumber"], 16)].append(lg)
            if kind and addr not in self.pools:
                new[addr] = kind
        for bn in sorted(by_block):
            block_logs = sorted(by_block[bn], key=lambda l: int(l["logIndex"], 16))
            self._creations(bn, block_logs)
            todo = {a: k for a, k in new.items() if a not in self.pools}
            if todo:
                self.register(todo, bn)
            self._block(bn, block_logs)
            self.last_block = bn
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('last_block', ?)", (str(self.last_block),))
        self.db.commit()

    def _creations(self, bn: int, logs: List[dict]) -> None:
        for lg in logs:
            kind = CREATE_TOPICS.get(lg["topics"][0])
            if not kind:
                continue
            try:
                t0 = amm.word_address(int(lg["topics"][1], 16)) if kind != "v4" else amm.word_address(int(lg["topics"][2], 16))
                t1 = amm.word_address(int(lg["topics"][2], 16)) if kind != "v4" else amm.word_address(int(lg["topics"][3], 16))
                w = amm.words(lg["data"])
                if kind == "v4":
                    pool = lg["topics"][1]
                    fee, hooks = w[0], amm.word_address(w[2])
                    p = {"addr": pool, "kind": "v4", "token0": t0, "token1": t1, "hooks": hooks, "ok": 1, "created_block": bn,
                         "fee": None if fee & 0x800000 else fee / 1e6, "fee_known": 0 if fee & 0x800000 else 1,
                         "spacing": amm.signed(w[1])}
                    self._save_pool(p, bn)
                    self.cl[pool] = [w[3], 0, amm.signed(w[4])]
                    self.state[pool] = (0.0, 0.0)
                else:
                    # Uniswap/Pancake V3: data = (tickSpacing, pool); V2, Solidly and Slipstream: pool first
                    pool = amm.word_address(w[1] if lg["topics"][0] == POOL_CREATED_V3 else w[0])
                self.db.execute("INSERT OR IGNORE INTO created VALUES (?,?,?,?,?)", (pool, kind, bn, t0, t1))
                self.counters["pools_created"] += 1
            except (IndexError, ValueError):
                continue
        self._register_tokens(bn)

    def _block(self, bn: int, logs: List[dict]) -> None:
        self._usd_cache = {}
        touched: Set[Tuple[str, str]] = set()
        per_tx: Dict[str, List[Tuple[str, int]]] = defaultdict(list)   # tx -> [(pool, +1 if pool received token a)]
        for lg in logs:
            t0 = lg["topics"][0]
            if t0 in LIQUIDITY_TOPICS:
                self._liquidity(lg, touched)
                continue
            kind = PRICE_TOPICS.get(t0)
            if not kind:
                continue
            addr = lg["topics"][1] if kind == "v4" else lg["address"].lower()
            p = self.pools.get(addr)
            if not p or not p.get("ok"):
                continue
            w = amm.words(lg["data"])
            prev = self.state.get(addr)
            if kind in ("v2", "sol"):
                new = (float(w[0]), float(w[1]))
                in0 = (new[0] > prev[0]) if prev else None
            elif kind in ("v3", "pcs3"):
                new = amm.v3_virtual_reserves(w[2], w[3])
                in0 = amm.signed(w[0]) > 0
            else:  # v4: amounts are the swapper's deltas, negative = paid into the pool
                new = amm.v3_virtual_reserves(w[2], w[3])
                in0 = amm.signed(w[0], 128) < 0
                p["fee"] = w[5] / 1e6
            if kind in CL_KINDS:
                self.cl[addr] = [w[2], w[3], amm.signed(w[4])]
                if p.get("spacing") is None:
                    self._need_spacing.add(addr)
            self.state[addr] = new
            self.counters["swaps"] += 1
            if p.get("pair"):
                touched.add(p["pair"])
                if in0 is not None:
                    received_a = in0 != p["flip"]
                    per_tx[lg["transactionHash"]].append((addr, 1 if received_a else -1))

        self._fill_spacing(bn)
        arbs = self._arbs(bn, per_tx)
        for pair in touched:
            if self.cooldown.get(pair, 0) > bn:
                continue
            gap = self.pair_gap(pair)
            opened = self.open_gaps.get(pair)
            # A gap counts only if its provable lower bound clears the threshold.
            above = gap is not None and gap["bounded_usd"] >= MIN_PROFIT_USD
            if above and not opened:
                # The fee stored at discovery may be stale: check the gap again with the pools' current fees.
                self._refresh_fees((gap["buy_pool"], gap["sell_pool"]))
                gap = self.pair_gap(pair)
                if gap is None or gap["bounded_usd"] < MIN_PROFIT_USD:
                    self.counters["gaps_fee_rejected"] += 1
                    continue
                self.open_gaps[pair] = {"open_block": bn, "open_profit": gap["profit_usd"], "max_profit": gap["profit_usd"],
                                        "open_bounded": gap["bounded_usd"], "max_bounded": gap["bounded_usd"],
                                        "buy_pool": gap["buy_pool"], "sell_pool": gap["sell_pool"], "approx": gap["approx"],
                                        "opened_at": now_iso()}
                self.counters["gaps_opened"] += 1
            elif above and opened:
                opened["max_profit"] = max(opened["max_profit"], gap["profit_usd"])
                opened["max_bounded"] = max(opened["max_bounded"], gap["bounded_usd"])
            elif opened and not above:
                self._close(pair, bn, arbs.get(pair))
        for pair, g in list(self.open_gaps.items()):
            if bn - g["open_block"] >= EXPIRE_BLOCKS:
                self._close(pair, bn, None, outcome="expired")
                self.cooldown[pair] = bn + COOLDOWN_BLOCKS

    def _liquidity(self, lg: dict, touched: Set[Tuple[str, str]]) -> None:
        """Keep the active liquidity of concentrated pools current between swaps."""
        kind = LIQUIDITY_TOPICS[lg["topics"][0]]
        w = amm.words(lg["data"])
        try:
            if kind == "v4":
                addr = lg["topics"][1]
                lower, upper, delta = amm.signed(w[0]), amm.signed(w[1]), amm.signed(w[2])
            else:
                addr = lg["address"].lower()
                lower, upper = amm.signed(int(lg["topics"][2], 16)), amm.signed(int(lg["topics"][3], 16))
                delta = w[1] if kind == "mint" else -w[0]
        except (IndexError, ValueError):
            return
        c, p = self.cl.get(addr), self.pools.get(addr)
        if not c or not p or not delta:
            return
        if lower <= c[2] < upper:
            c[1] = max(c[1] + delta, 0)
            self.state[addr] = amm.v3_virtual_reserves(c[0], c[1])
            if p.get("pair"):
                touched.add(p["pair"])
            self.counters["liquidity_updates"] += 1

    def _arbs(self, bn: int, per_tx: Dict[str, List[Tuple[str, int]]]) -> Dict[Tuple[str, str], dict]:
        found: Dict[Tuple[str, str], dict] = {}
        rows = []
        for tx, hits in per_tx.items():
            by_pair: Dict[Tuple[str, str], Dict[int, Set[str]]] = defaultdict(lambda: defaultdict(set))
            for addr, direction in hits:
                by_pair[self.pools[addr]["pair"]][direction].add(addr)
            for pair, dirs in by_pair.items():
                if dirs[1] and dirs[-1]:
                    rows.append([tx, bn, pair, sorted(dirs[1] | dirs[-1]), pair in self.open_gaps])
        if not rows:
            return found
        txs = sorted({r[0] for r in rows})
        info = dict(zip(txs, self.rpc.batch([("eth_getTransactionByHash", [t]) for t in txs])))
        for tx, block, pair, pools, gap_seen in rows:
            t = info.get(tx) or {}
            sender, to = (t.get("from") or "").lower(), (t.get("to") or "").lower()
            self.db.execute("INSERT OR IGNORE INTO arbs (tx, block, token_a, token_b, pools, sender, to_addr, gap_seen, via)"
                            " VALUES (?,?,?,?,?,?,?,?,?)", (tx, block, pair[0], pair[1], json.dumps(pools), sender, to,
                                                            int(gap_seen), PUBLIC_CONTRACTS.get(to, "own contract")))
            found.setdefault(pair, {"tx": tx, "from": sender, "to": to})
            self.counters["arbs"] += 1
        return found

    def _close(self, pair: Tuple[str, str], bn: int, arb: Optional[dict], outcome: Optional[str] = None) -> None:
        g = self.open_gaps.pop(pair)
        outcome = outcome or ("arb" if arb else "drift")
        self.db.execute(
            "INSERT INTO gaps (token_a, token_b, buy_pool, sell_pool, open_block, close_block, blocks_open, open_profit_usd,"
            " max_profit_usd, outcome, closer_tx, closer_from, closer_to, approx, opened_at, open_bounded_usd, max_bounded_usd)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pair[0], pair[1], g["buy_pool"], g["sell_pool"], g["open_block"], bn, bn - g["open_block"], g["open_profit"],
             g["max_profit"], outcome, (arb or {}).get("tx"), (arb or {}).get("from"), (arb or {}).get("to"), g["approx"],
             g["opened_at"], g["open_bounded"], g["max_bounded"]))
        self.counters["gaps_" + outcome] += 1

    # -- loop ------------------------------------------------------------------------------------
    def write_status(self, head: int) -> None:
        sym = lambda t: self.tokens.get(t, {}).get("symbol") or t[:8]
        status = {"chain": CHAIN_NAME, "generated_at": now_iso(), "started_at": self.started_at, "rpc": self.rpc.host, "logs_rpc": self.logs_rpc.host,
                  "last_block": self.last_block, "head": head, "lag_blocks": head - self.last_block,
                  "pools": len(self.pools), "pairs_multi_pool": sum(1 for v in self.pair_pools.values() if len(v) > 1),
                  "counters": dict(self.counters), "quote_usd": self.usd(QUOTE),
                  "open_gaps": [{"pair": f"{sym(a)}/{sym(b)}", "blocks_open": self.last_block - g["open_block"],
                                 "max_bounded_usd": round(g["max_bounded"], 2)} for (a, b), g in self.open_gaps.items()]}
        tmp = STATUS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, indent=2), encoding="utf-8")
        tmp.replace(STATUS_PATH)

    def run(self, start: Optional[int] = None, poll_s: float = POLL_S, max_blocks: Optional[int] = None) -> None:
        head = self.logs_rpc.block_number()
        nxt = start if start is not None else (self.last_block + 1 if self.last_block and head - self.last_block < MAX_LAG else head)
        stop_at = nxt + max_blocks if max_blocks else None
        self.db.execute("INSERT OR IGNORE INTO meta VALUES ('first_block', ?)", (str(nxt),))  # for radar.compare
        logger.info("radar %s from block %d (head %d), rpc %s, logs %s", CHAIN_NAME, nxt, head, self.rpc.host, self.logs_rpc.host)
        last_status = 0.0
        while self.running and (stop_at is None or nxt < stop_at):
            try:
                head = self.logs_rpc.block_number() - HEAD_MARGIN
                if nxt > head:
                    time.sleep(poll_s)
                    continue
                if head - nxt > MAX_LAG and stop_at is None:
                    # A slow or rate-limited RPC: better a hole in the data than hours of lag. Gaps that were
                    # open cannot be timed across the hole, so they are dropped, not recorded.
                    logger.warning("lag %d blocks: skipping to head, dropping %d open gaps", head - nxt, len(self.open_gaps))
                    self.counters["blocks_skipped"] += head - MAX_RANGE + 1 - nxt
                    self.open_gaps.clear()
                    nxt = head - MAX_RANGE + 1
                to = min(head, nxt + MAX_RANGE - 1, stop_at - 1 if stop_at else head)
                self.process(self.logs_rpc.logs(nxt, to))
                self.last_block = max(self.last_block, to)
                nxt = to + 1
            except Exception as exc:  # keep watching through RPC hiccups
                logger.warning("loop error: %s", str(exc)[:200])
                time.sleep(5)
            if time.time() - last_status > 30:
                self.write_status(head)
                logger.info("block %d lag %d | pools %d | %s", self.last_block, head - self.last_block, len(self.pools),
                            dict(self.counters))
                last_status = time.time()
        self.write_status(head)
        self.db.commit()


def _pool_key_calls(rpc: Rpc, pool_id: str) -> list:
    """poolKeys(bytes25) on every known V4 PositionManager: a pool id resolves on the one that minted into it."""
    return [rpc.eth_call(pm, "0x" + SEL["poolKeys"] + pool_id[2:52] + "0" * 14) for pm in V4_POSITION_MANAGERS]


def _symbol_stable(out: Optional[str]) -> int:
    """Velodrome/Aerodrome-style LP symbols: sAMM-A/B (stable curve) vs vAMM-A/B (x*y)."""
    return int((_decode_symbol(out) or "").startswith("sAMM"))


def _decode_symbol(out: Optional[str]) -> Optional[str]:
    if not out or out == "0x":
        return None
    raw = bytes.fromhex(out[2:])
    try:
        return decode(["string"], raw)[0][:32]
    except Exception:
        return raw[:32].rstrip(b"\0").decode("utf-8", "replace") or None


def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only inefficiency radar for EVM DEX pools (RADAR_CHAIN, default base)")
    ap.add_argument("--start", type=int, help="first block (default: resume, else chain head)")
    ap.add_argument("--blocks", type=int, help="stop after this many blocks")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # RADAR_LOGS_RPC_URL lets the log stream use endpoints with a wide eth_getLogs range (public ones by default)
    # while RADAR_RPC_URL, e.g. a free Alchemy key limited to 10-block log queries, serves the point lookups.
    logs_url = os.getenv("RADAR_LOGS_RPC_URL")
    radar = Radar(Rpc(), logs_rpc=Rpc(logs_url) if logs_url else None)
    signal.signal(signal.SIGINT, lambda *_: setattr(radar, "running", False))
    radar.run(start=args.start, max_blocks=args.blocks)


if __name__ == "__main__":
    main()
