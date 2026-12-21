"""Export radar gaps with everything needed to replay them on a fork (radar.gap_replay). Read-only on the DB.

    python -m radar.gap_export --since 2026-12-21T07:30 > gaps.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3

from radar.scan import DB_PATH

POOL_COLS = "addr, kind, token0, token1, fee, fee_known, hooks, spacing, stable"


def export(db_path, since: str, min_bounded: float) -> list:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    tokens = {r[0]: {"symbol": r[1], "decimals": r[2]} for r in db.execute("SELECT addr, symbol, decimals FROM tokens")}
    pool = lambda a: dict(zip([c.strip() for c in POOL_COLS.split(",")],
                              db.execute(f"SELECT {POOL_COLS} FROM pools WHERE addr=?", (a,)).fetchone() or []))
    rows = db.execute(
        "SELECT id, token_a, token_b, buy_pool, sell_pool, open_block, close_block, outcome, open_profit_usd,"
        " open_bounded_usd, max_bounded_usd, opened_at FROM gaps WHERE opened_at >= ? AND open_bounded_usd >= ?"
        " ORDER BY id", (since, min_bounded)).fetchall()
    out = []
    for (gid, a, b, buy, sell, ob, cb, outcome, model, bounded, max_bounded, opened_at) in rows:
        out.append({"id": gid, "token_a": a, "token_b": b, "a": tokens.get(a, {}), "b": tokens.get(b, {}),
                    "buy": pool(buy), "sell": pool(sell), "open_block": ob, "close_block": cb, "outcome": outcome,
                    "model_usd": model, "bounded_usd": bounded, "max_bounded_usd": max_bounded, "opened_at": opened_at})
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", required=True, help="ISO time, UTC (opened_at is stored as UTC ISO)")
    ap.add_argument("--min-bounded", type=float, default=1.0)
    args = ap.parse_args()
    print(json.dumps(export(DB_PATH, args.since, args.min_bounded)))


if __name__ == "__main__":
    main()
