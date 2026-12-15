"""Summarise what the radar saw: where gaps stay open, who takes them, how young pools behave.

Usage: python -m radar.report [--min-blocks 10] [--top 20]
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

DB_PATH = Path("logs") / "radar.sqlite"
import os

BLOCK_S = float(os.getenv("RADAR_BLOCK_S", 0.2))  # Base block time, as in radar.scan


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-blocks", type=int, default=10, help="a gap open this many blocks (0.2 s each) or more counts as 'left open'")
    ap.add_argument("--top", type=int, default=20)
    args = ap.parse_args()
    db = sqlite3.connect(DB_PATH)
    q = lambda sql, *p: db.execute(sql, p).fetchall()
    sym = dict(q("SELECT addr, COALESCE(symbol, substr(addr,1,8)) FROM tokens"))
    s = lambda t: sym.get(t, t[:8])

    first, last = q("SELECT MIN(open_block), MAX(close_block) FROM gaps")[0]
    print(f"blocks with gap data: {first} .. {last}" + (f" (~{(last - first) * BLOCK_S / 3600:.1f} h)" if first else ""))
    print("pools by kind:", dict(q("SELECT kind, COUNT(*) FROM pools WHERE ok=1 GROUP BY kind")),
          "| unreadable:", q("SELECT COUNT(*) FROM pools WHERE ok=0")[0][0],
          "| created while watching:", q("SELECT COUNT(*) FROM created")[0][0])

    print("\n== Gap outcomes ==")
    for outcome, n, med, tot in q("SELECT outcome, COUNT(*), AVG(blocks_open), SUM(max_profit_usd) FROM gaps GROUP BY outcome"):
        print(f"  {outcome:8s} {n:6d} gaps | mean open {(med or 0) * BLOCK_S:7.1f} s | sum of peaks ${tot or 0:,.0f}")
    print("  arb = an arbitrage tx closed it; drift = ordinary trading closed it; expired = open 30 min (often untradeable)")

    print(f"\n== Pairs where gaps stayed open >= {args.min_blocks} blocks (candidate niches) ==")
    rows = q("""SELECT token_a, token_b, COUNT(*), AVG(blocks_open), SUM(max_profit_usd), MAX(max_profit_usd),
                       SUM(outcome='arb'), SUM(outcome='expired'), MAX(approx)
                FROM gaps WHERE blocks_open >= ? AND outcome != 'expired' GROUP BY token_a, token_b
                ORDER BY SUM(max_profit_usd) DESC LIMIT ?""", args.min_blocks, args.top)
    print("  pair                     gaps  avg_open_s  sum_peak$  max$   taken_by_arb  expired  approx")
    for a, b, n, avg, tot, mx, by_arb, exp, approx in rows:
        print(f"  {s(a) + '/' + s(b):24s} {n:5d} {avg * BLOCK_S:10.1f} {tot:10.0f} {mx:6.0f} {by_arb:13d} {exp:8d}  {'yes' if approx else 'no'}")

    print("\n== Who takes arbitrage (by contract called) ==")
    rows = q("""SELECT to_addr, COUNT(*), COUNT(DISTINCT sender), COUNT(DISTINCT token_a||token_b), SUM(gap_seen)
                FROM arbs GROUP BY to_addr ORDER BY COUNT(*) DESC LIMIT ?""", args.top)
    print("  contract                                    arbs  senders  pairs  after_visible_gap")
    for to, n, senders, pairs, seen in rows:
        print(f"  {to:42s} {n:6d} {senders:8d} {pairs:6d} {seen:8d}")

    print("\n== Competition per pair (arbitrage txs, inside-block vs after a visible gap) ==")
    rows = q("""SELECT token_a, token_b, COUNT(*), SUM(gap_seen), COUNT(DISTINCT to_addr) FROM arbs
                GROUP BY token_a, token_b ORDER BY COUNT(*) DESC LIMIT ?""", args.top)
    for a, b, n, seen, bots in rows:
        print(f"  {s(a) + '/' + s(b):24s} {n:5d} arbs | {n - seen:5d} inside the block | {bots} contracts")

    print("\n== Gaps by pool age (pools created while watching) ==")
    # A gap's age is that of its younger pool.
    rows = q("""SELECT CASE WHEN born IS NULL THEN 'older / unknown'
                            WHEN (open_block - born) * ? < 3600 THEN '< 1 h'
                            WHEN (open_block - born) * ? < 86400 THEN '1-24 h' ELSE '> 24 h' END AS age,
                       COUNT(*), AVG(blocks_open), SUM(max_profit_usd)
                FROM (SELECT g.open_block, g.blocks_open, g.max_profit_usd,
                             (SELECT MAX(created_block) FROM pools WHERE addr IN (g.buy_pool, g.sell_pool)) AS born
                      FROM gaps g) GROUP BY age""", BLOCK_S, BLOCK_S)
    for age, n, avg, tot in rows:
        print(f"  {age:16s} {n:6d} gaps | mean open {avg * BLOCK_S:7.1f} s | sum of peaks ${tot or 0:,.0f}")
    print("\nCaveats: profits are before gas and use single-tick estimates for concentrated pools (approx=yes);"
          " check transfer taxes and sellability before trusting any gap on a young token.")


if __name__ == "__main__":
    main()
