"""Summarise what the radar saw: where gaps stay open, who takes them, how young pools behave.

Two profit figures per gap:
  provable  lower bound: each trade stays inside the current tick interval of concentrated pools, where the
            constant-product maths is exact (Uniswap V4 pools with hooks count as zero). Gaps open on this.
  model     upper estimate: same pools without that limit, can be far too high on thin or new pools.
Both are before gas.

Usage: python -m radar.report [--chain base] [--min-seconds 2] [--top 20]
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from pathlib import Path

from radar.chains import CHAINS

BLOCK_S = 0.2  # set from the chain in main()
PUBLIC_SENDERS = 30  # a contract called by this many distinct senders is probably a public router or wallet


def db_path(chain: str) -> Path:
    """Same naming as radar.scan: Base keeps the original file name."""
    return Path("logs") / ("radar.sqlite" if chain == "base" else f"radar_{chain}.sqlite")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-seconds", type=float, default=2.0, help="a gap open this long or longer counts as 'left open'")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--chain", default=os.getenv("RADAR_CHAIN", "base"), choices=sorted(CHAINS))
    args = ap.parse_args()
    global BLOCK_S
    BLOCK_S = float(os.getenv("RADAR_BLOCK_S", CHAINS[args.chain]["block_s"]))
    db = sqlite3.connect(db_path(args.chain))
    q = lambda sql, *p: db.execute(sql, p).fetchall()
    sym = dict(q("SELECT addr, COALESCE(symbol, substr(addr,1,8)) FROM tokens"))
    s = lambda t: sym.get(t, t[:8])
    gaps = "gaps WHERE max_bounded_usd IS NOT NULL"  # rows written before provable bounds existed are ignored

    first, last = q(f"SELECT MIN(open_block), MAX(close_block) FROM {gaps}")[0]
    print(f"blocks with gap data: {first} .. {last}" + (f" (~{(last - first) * BLOCK_S / 3600:.1f} h)" if first else ""))
    print("pools by kind:", dict(q("SELECT kind, COUNT(*) FROM pools WHERE ok=1 GROUP BY kind")),
          "| unreadable:", q("SELECT COUNT(*) FROM pools WHERE ok=0")[0][0],
          "| created while watching:", q("SELECT COUNT(*) FROM created")[0][0])

    print("\n== Gap outcomes (profits before gas) ==")
    for outcome, n, avg, prov, model in q(f"SELECT outcome, COUNT(*), AVG(blocks_open), SUM(max_bounded_usd), SUM(max_profit_usd)"
                                          f" FROM {gaps} GROUP BY outcome"):
        print(f"  {outcome:8s} {n:6d} gaps | mean open {avg * BLOCK_S:7.1f} s | provable ${prov:,.0f} | model ${model:,.0f}")
    print("  arb = an arbitrage tx closed it; drift = ordinary trading closed it; expired = open 30 min (often untradeable)")

    min_blocks = int(args.min_seconds / BLOCK_S)
    print(f"\n== Pairs where gaps stayed open >= {args.min_seconds:g} s (candidate niches, by provable profit) ==")
    rows = q(f"""SELECT token_a, token_b, COUNT(*), AVG(blocks_open), SUM(max_bounded_usd), MAX(max_bounded_usd),
                        SUM(max_profit_usd), SUM(outcome='arb')
                 FROM {gaps} AND blocks_open >= ? AND outcome != 'expired' GROUP BY token_a, token_b
                 ORDER BY SUM(max_bounded_usd) DESC LIMIT ?""", min_blocks, args.top)
    print("  pair                       gaps  avg_open_s  provable$  max_prov$  model$  closed_by_arb")
    for a, b, n, avg, prov, mx, model, by_arb in rows:
        print(f"  {s(a) + '/' + s(b):26s} {n:5d} {avg * BLOCK_S:10.1f} {prov:10.0f} {mx:10.1f} {model:7.0f} {by_arb:12d}")

    print("\n== Who takes arbitrage: dedicated contracts ==")
    rows = q("""SELECT to_addr, COUNT(*), COUNT(DISTINCT sender), COUNT(DISTINCT token_a||token_b), SUM(gap_seen)
                FROM arbs WHERE COALESCE(via, 'own contract') = 'own contract' GROUP BY to_addr
                HAVING COUNT(DISTINCT sender) < ? ORDER BY COUNT(*) DESC LIMIT ?""", PUBLIC_SENDERS, args.top)
    print("  contract                                    arbs  senders  pairs  after_visible_gap")
    for to, n, senders, pairs, seen in rows:
        print(f"  {to:42s} {n:6d} {senders:8d} {pairs:6d} {seen:8d}")
    rows = q("""SELECT COALESCE(via, 'own contract') AS v, to_addr, COUNT(*), COUNT(DISTINCT sender) FROM arbs GROUP BY to_addr
                HAVING v != 'own contract' OR COUNT(DISTINCT sender) >= ? ORDER BY COUNT(*) DESC LIMIT ?""",
             PUBLIC_SENDERS, args.top)
    print(f"  via public routers / wallets (named, or >= {PUBLIC_SENDERS} distinct senders):")
    for via, to, n, senders in rows:
        label = via if via != "own contract" else "unnamed, many senders"
        print(f"    {label:30s} {to} {n:6d} arbs {senders:5d} senders")

    print("\n== Competition per pair (arbitrage txs, inside the block vs after a visible gap) ==")
    rows = q("""SELECT token_a, token_b, COUNT(*), SUM(gap_seen), COUNT(DISTINCT to_addr) FROM arbs
                GROUP BY token_a, token_b ORDER BY COUNT(*) DESC LIMIT ?""", args.top)
    for a, b, n, seen, bots in rows:
        print(f"  {s(a) + '/' + s(b):26s} {n:5d} arbs | {n - seen:5d} inside the block | {bots} contracts")

    print("\n== Gaps by pool age (pools created while watching) ==")
    # A gap's age is that of its younger pool.
    rows = q("""SELECT CASE WHEN born IS NULL THEN 'older / unknown'
                            WHEN (open_block - born) * ? < 3600 THEN '< 1 h'
                            WHEN (open_block - born) * ? < 86400 THEN '1-24 h' ELSE '> 24 h' END AS age,
                       COUNT(*), AVG(blocks_open), SUM(max_bounded_usd), SUM(max_profit_usd)
                FROM (SELECT g.open_block, g.blocks_open, g.max_bounded_usd, g.max_profit_usd,
                             (SELECT MAX(created_block) FROM pools WHERE addr IN (g.buy_pool, g.sell_pool)) AS born
                      FROM gaps g WHERE g.max_bounded_usd IS NOT NULL) GROUP BY age""", BLOCK_S, BLOCK_S)
    for age, n, avg, prov, model in rows:
        print(f"  {age:16s} {n:6d} gaps | mean open {avg * BLOCK_S:7.1f} s | provable ${prov or 0:,.0f} | model ${model or 0:,.0f}")
    print("\nCaveats: before gas; Uniswap V2 forks assumed at 0.3% fee; check transfer taxes and sellability"
          " before trusting any gap on a young token.")


if __name__ == "__main__":
    main()
