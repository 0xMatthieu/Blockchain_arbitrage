"""Bittensor opportunity watcher: records data and prints an event when something becomes actionable.

Read-only: no wallet, no transaction. Run with `python -m tao.watch` (`--once` for a single pass,
`--report` to print what was collected).

Watched:
  pools      every subnet pool (price, EMA, reserves, chain buys)
  dereg      free subnet slots, pruning order, payout compared with price
  switches   runtime version, shorting / longing and basket trading flags
  sn39       reward paid per dollar of Hyperliquid builder fee
  miners     pay of the median miner, registration cost and churn of selected subnets

Outputs (under ./logs): tao_watch.sqlite, tao_events.jsonl
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from tao import chain
from tao.dereg import pruning_order

logger = logging.getLogger("tao.watch")

LOGS_DIR = Path("logs")
DB_PATH = LOGS_DIR / "tao_watch.sqlite"
EVENTS_PATH = LOGS_DIR / "tao_events.jsonl"

POOL_INTERVAL_S = 120
MINER_INTERVAL_S = 6 * 3600
SN39_INTERVAL_S = 3600

MINER_SUBNETS = (5, 19, 24, 28, 41, 50, 58, 61, 82, 92, 123)
ALPHA_PER_BLOCK = 1.0

DEREG_SLOTS_ALERT = 5        # the next subnets can be pruned once this few slots are free
DEREG_CANDIDATES = 5
DEREG_MIN_PROFIT_TAO = 20.0
SN39_RATIO_ALERT = 1.6       # at the base fee tier a maker pays 1.33 in total per $ of builder fee, a taker 2.0
SN39_URL = "https://api.kokoah.com/subnet/days/latest"

SCHEMA = """
CREATE TABLE IF NOT EXISTS pools(ts REAL, block INT, netuid INT, price REAL, ema REAL, tao REAL, alpha_in REAL,
  alpha_out REAL, alpha_protocol REAL, chain_buy REAL, tao_in REAL, registered_at INT, PRIMARY KEY(block, netuid));
CREATE TABLE IF NOT EXISTS dereg(ts REAL, block INT, rank INT, netuid INT, payout_ratio REAL, best_size REAL,
  best_profit REAL, slots_free INT, PRIMARY KEY(block, rank));
CREATE TABLE IF NOT EXISTS sn39(day TEXT, address TEXT, reward_usd REAL, builder_fee_usd REAL, total_fee_usd REAL,
  closed_pnl_usd REAL, notional_usd REAL, equity_usd REAL, PRIMARY KEY(day, address));
CREATE TABLE IF NOT EXISTS miners(ts REAL, block INT, netuid INT, uids INT, max_uids INT, earners INT,
  register_tao REAL, median_tao_day REAL, new_uids_1d INT, PRIMARY KEY(block, netuid));
CREATE TABLE IF NOT EXISTS state(name TEXT PRIMARY KEY, value TEXT);
"""


def event(kind: str, **fields: Any) -> None:
    record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind, **fields}
    with EVENTS_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
    print("EVENT", json.dumps(record), flush=True)


def changed(db: sqlite3.Connection, name: str, value: Any) -> Any:
    """Store `value`; return the previous one if it differs, else None. First sighting is not a change."""
    text = json.dumps(value)
    row = db.execute("SELECT value FROM state WHERE name=?", (name,)).fetchone()
    db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (name, text))
    return json.loads(row[0]) if row and row[0] != text else None


def watch_pools(db: sqlite3.Connection) -> None:
    block, block_hash = chain.finalized_head()
    pools = chain.read_pools(block_hash)
    settings = chain.read_globals(block_hash)
    now = time.time()
    db.executemany("INSERT OR REPLACE INTO pools VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", [
        (now, block, p.netuid, p.price, p.ema, p.tao, p.alpha_in, p.alpha_out, p.alpha_protocol, p.chain_buy,
         p.tao_in, p.registered_at) for p in pools.values()])

    for name, value in {**settings, "spec_version": chain.spec_version()}.items():
        previous = changed(db, name, value)
        if previous is not None:
            event("setting_changed", name=name, before=previous, after=value, block=block)

    registered = {str(p.netuid): p.registered_at for p in pools.values()}
    previous = changed(db, "registered", registered)
    if previous is not None:
        for netuid in sorted(set(previous) | set(registered), key=int):
            if previous.get(netuid) != registered.get(netuid):
                event("subnet_changed", netuid=int(netuid), registered_before=previous.get(netuid),
                      registered_after=registered.get(netuid), block=block)

    slots_free = settings["subnet_limit"] - len(pools)
    order = pruning_order(pools, block, settings["immunity_period"], settings["refund_deploy_block"])
    top = order[:DEREG_CANDIDATES]
    db.executemany("INSERT OR REPLACE INTO dereg VALUES(?,?,?,?,?,?,?,?)", [
        (now, block, rank, c.pool.netuid, c.ratio, c.best_size_tao, c.best_profit_tao, slots_free)
        for rank, c in enumerate(top, 1)])
    good = [(rank, c.pool.netuid, round(c.best_profit_tao, 1)) for rank, c in enumerate(top, 1)
            if c.best_profit_tao >= DEREG_MIN_PROFIT_TAO]
    actionable = [g[1] for g in good] if slots_free <= DEREG_SLOTS_ALERT else []
    if changed(db, "dereg_actionable", actionable) is not None and actionable:
        event("dereg_candidate", slots_free=slots_free, rank_netuid_profit_tao=good, block=block)


def watch_sn39(db: sqlite3.Connection) -> None:
    request = urllib.request.Request(SN39_URL, headers={"User-Agent": "python"})
    with urllib.request.urlopen(request, timeout=30) as resp:
        day = json.load(resp)
    rows = []
    for miner in day["miners"]:
        fees = miner.get("credited") or {}
        if fees.get("builder_fee"):
            rows.append((day["day"], miner["address"], (miner.get("pay_alpha") or 0.0) * day["price_usd"],
                         fees["builder_fee"], fees["total_fee"], fees["closed_pnl"], fees["notional"],
                         miner.get("avg_equity_usd")))
    is_new = db.execute("SELECT 1 FROM sn39 WHERE day=?", (day["day"],)).fetchone() is None
    db.executemany("INSERT OR REPLACE INTO sn39 VALUES(?,?,?,?,?,?,?,?)", rows)
    builder_fees, reward = sum(r[3] for r in rows), sum(r[2] for r in rows)
    if is_new and builder_fees and reward / builder_fees >= SN39_RATIO_ALERT:
        event("sn39_reward_high", day=day["day"], ratio=round(reward / builder_fees, 2),
              builder_fees_usd=round(builder_fees), reward_usd=round(reward))


def watch_miners(db: sqlite3.Connection) -> None:
    block, block_hash = chain.finalized_head()
    pools = chain.read_pools(block_hash)
    now = time.time()
    for netuid in MINER_SUBNETS:
        if netuid not in pools:
            continue
        stats = chain.read_miner_stats(netuid, block, block_hash)
        miner_tao_day = ALPHA_PER_BLOCK * chain.BLOCKS_PER_DAY * stats.emission_share * pools[netuid].price
        db.execute("INSERT OR REPLACE INTO miners VALUES(?,?,?,?,?,?,?,?,?)", (
            now, block, netuid, stats.uids, stats.max_uids, stats.earners, stats.register_tao,
            stats.median_share * miner_tao_day, stats.new_uids_1d))


def report(db: sqlite3.Connection) -> None:
    print("== Deregistration: next in line")
    for row in db.execute("SELECT rank, netuid, round(payout_ratio,2), round(best_size), round(best_profit,1), slots_free "
                          "FROM dereg WHERE block=(SELECT max(block) FROM dereg) ORDER BY rank"):
        print("  #%d SN%d payout/price %.2f best size %d TAO profit %.1f TAO (free slots %d)" % row)
    print("== SN39: reward per $ of builder fee; net = reward - all fees + closed PnL")
    for row in db.execute("SELECT day, round(sum(reward_usd)/sum(builder_fee_usd),2), round(sum(builder_fee_usd)), "
                          "round(sum(reward_usd)), round(sum(reward_usd-total_fee_usd+closed_pnl_usd)), count(*), "
                          "sum(reward_usd-total_fee_usd+closed_pnl_usd>0) FROM sn39 GROUP BY day"):
        print("  %s ratio %.2f builder fees $%d reward $%d net $%d, %d traders, %d with a positive net" % row)
    print("== Median miner (TAO/day, registration TAO)")
    for row in db.execute("SELECT netuid, round(avg(median_tao_day),4), round(avg(register_tao),3), round(avg(new_uids_1d)), "
                          "max(uids), max(max_uids), count(*) FROM miners GROUP BY netuid"):
        print("  SN%d %.4f/day reg %.3f new/day %d uids %d/%d samples %d" % row)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="run every watcher once and exit")
    parser.add_argument("--report", action="store_true", help="print collected data and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    LOGS_DIR.mkdir(exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    if args.report:
        report(db)
        return

    jobs: Dict[Any, int] = {watch_pools: POOL_INTERVAL_S, watch_sn39: SN39_INTERVAL_S, watch_miners: MINER_INTERVAL_S}
    due = {job: 0.0 for job in jobs}
    while True:
        for job, interval in jobs.items():
            if time.time() < due[job]:
                continue
            due[job] = time.time() + interval
            try:
                with db:
                    job(db)
                logger.info("%s ok", job.__name__)
            except Exception:
                # one source being down must not stop the others; it is retried at its next turn
                logger.exception("%s failed", job.__name__)
        if args.once:
            return
        time.sleep(15)


if __name__ == "__main__":
    main()
