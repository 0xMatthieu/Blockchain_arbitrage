"""Compare chains side by side: where do gaps stay open, and how crowded is arbitrage?

Reads every logs/radar*.sqlite the scanners wrote. Per chain, over the time watched:
  gaps/h        provable gaps (>= RADAR_MIN_PROFIT_USD at a block boundary) opened per hour
  open>=Ns      of those, how many stayed open at least --min-seconds (time to react without being in the block)
  prov$/day     summed peak provable profit of gaps that stayed open that long and did not expire, per day
  median_open   median lifetime of a gap, seconds
  by_arb        share of closed gaps an arbitrage tx closed (the rest: ordinary trading, or expiry)
  arbs/h        arbitrage transactions seen (two pools of one pair, opposite directions, one tx)
  bots          distinct dedicated contracts doing them; top2 = their share of all arbitrage txs

Usage: python -m radar.compare [--min-seconds 2]
"""

from __future__ import annotations

import argparse
import sqlite3
import statistics
from pathlib import Path

from radar.chains import CHAINS
from radar.report import PUBLIC_SENDERS, db_path


def chain_row(chain: str, min_s: float) -> dict | None:
    path = db_path(chain)
    if not path.exists():
        return None
    bs = CHAINS[chain]["block_s"]
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    q = lambda sql, *p: db.execute(sql, p).fetchall()
    meta = dict(q("SELECT k, v FROM meta"))
    last = int(meta.get("last_block", 0))
    first = int(meta.get("first_block") or q("SELECT MIN(b) FROM (SELECT MIN(open_block) b FROM gaps UNION SELECT MIN(block) FROM arbs)")[0][0] or last)
    hours = max((last - first) * bs / 3600, 1e-9)
    gaps = q("SELECT blocks_open, max_bounded_usd, outcome FROM gaps WHERE max_bounded_usd IS NOT NULL AND open_block >= ?", first)
    long_ = [g for g in gaps if g[0] * bs >= min_s and g[2] != "expired"]
    closed = [g for g in gaps if g[2] in ("arb", "drift")]
    arbs = q("SELECT to_addr, COUNT(*), COUNT(DISTINCT sender) FROM arbs WHERE block >= ? AND COALESCE(via,'own contract')='own contract'"
             " GROUP BY to_addr", first)
    bots = sorted((n for _, n, senders in arbs if senders < PUBLIC_SENDERS), reverse=True)
    n_arbs = q("SELECT COUNT(*) FROM arbs WHERE block >= ?", first)[0][0]
    return {"chain": chain, "hours": hours, "pools": q("SELECT COUNT(*) FROM pools WHERE ok=1")[0][0],
            "gaps_h": len(gaps) / hours, "long": len(long_), "prov_day": sum(g[1] for g in long_) / hours * 24,
            "median_open": statistics.median(g[0] * bs for g in gaps) if gaps else None,
            "by_arb": sum(g[2] == "arb" for g in closed) / len(closed) if closed else None,
            "arbs_h": n_arbs / hours, "bots": len(bots), "top2": sum(bots[:2]) / n_arbs if n_arbs else None}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-seconds", type=float, default=2.0)
    args = ap.parse_args()
    rows = [r for r in (chain_row(c, args.min_seconds) for c in CHAINS) if r]
    rows.sort(key=lambda r: -r["prov_day"])
    f = lambda v, fmt: "-" if v is None else format(v, fmt)
    print(f"{'chain':10s} {'hours':>6s} {'pools':>7s} {'gaps/h':>7s} {'open>=' + format(args.min_seconds, 'g') + 's':>9s}"
          f" {'prov$/day':>10s} {'median_s':>9s} {'by_arb':>7s} {'arbs/h':>8s} {'bots':>5s} {'top2':>6s}")
    for r in rows:
        print(f"{r['chain']:10s} {r['hours']:6.1f} {r['pools']:7d} {r['gaps_h']:7.1f} {r['long']:9d} {r['prov_day']:10,.0f}"
              f" {f(r['median_open'], '9.1f')} {f(r['by_arb'], '7.0%')} {r['arbs_h']:8.0f} {r['bots']:5d} {f(r['top2'], '6.0%')}")
    print("\nprov$ is before gas and an upper bound on what one searcher could take; check tokens before trusting a niche.")


if __name__ == "__main__":
    main()
