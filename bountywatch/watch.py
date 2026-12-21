"""Watch audit-contest and bug-bounty listings; record what is new or changed. Read-only, public pages only.

    python -m bountywatch.watch            # one pass: fetch every source, store, log events (run from a timer)
    python -m bountywatch.watch --report   # what is open now and what changed lately

The first pass of a source only records a baseline (no events), so the first report is not a flood.
Events: new (a program or contest appeared), opened (status became live/upcoming), changed (reward, end date,
scope or the program's own "updated" date moved). Output: logs/bountywatch.sqlite, logs/bountywatch_events.jsonl.
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

from bountywatch.sources import AI_RULES, SOURCES

logger = logging.getLogger("bountywatch")

DB_PATH = Path("logs") / "bountywatch.sqlite"
EVENTS_PATH = Path("logs") / "bountywatch_events.jsonl"
OPEN_STATUSES = {"live", "upcoming", "active", "running", "created", "scheduled", "invite_only"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (platform TEXT, id TEXT, kind TEXT, name TEXT, url TEXT, status TEXT, reward_usd REAL,
    start TEXT, end_ TEXT, fee_usd REAL, kyc TEXT, tags TEXT, watch TEXT, first_seen TEXT, last_seen TEXT,
    PRIMARY KEY (platform, id));
CREATE TABLE IF NOT EXISTS events (ts TEXT, platform TEXT, id TEXT, kind TEXT, event TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS baseline (platform TEXT PRIMARY KEY, ts TEXT);
CREATE TABLE IF NOT EXISTS runs (ts TEXT, platform TEXT, ok INTEGER, items INTEGER, error TEXT);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_date(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    for fmt in (None, "%d %b %Y"):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00")) if fmt is None else datetime.strptime(s, fmt)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _day(s: Optional[str]) -> str:
    d = parse_date(s)
    return d.strftime("%Y-%m-%d") if d else "?"


def is_open(item: dict, now: Optional[datetime] = None) -> bool:
    """Listed as live/upcoming and not past its end date (some listings keep ended contests as "live")."""
    now = now or datetime.now(timezone.utc)
    end = parse_date(item.get("end") or item.get("end_"))
    return str(item.get("status") or "").lower() in OPEN_STATUSES and (end is None or end > now)


class Watch:
    def __init__(self, db_path: Path = DB_PATH, events_path: Path = EVENTS_PATH) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path)
        self.db.executescript(SCHEMA)
        self.events_path = events_path

    def _event(self, item: dict, event: str, detail: str) -> dict:
        e = {"ts": now_iso(), "platform": item["platform"], "id": item["id"], "kind": item["kind"], "event": event,
             "detail": detail, "name": item["name"], "url": item["url"], "reward_usd": item.get("reward_usd")}
        self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)", (e["ts"], e["platform"], e["id"], e["kind"], event, detail))
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(e) + "\n")
        return e

    def ingest(self, platform: str, items: List[dict]) -> List[dict]:
        """Store one source's items; return the events (none on the source's first, baseline pass)."""
        ts = now_iso()
        baseline = self.db.execute("SELECT 1 FROM baseline WHERE platform=?", (platform,)).fetchone() is None
        events = []
        for it in items:
            row = self.db.execute("SELECT status, watch FROM items WHERE platform=? AND id=?", (platform, it["id"])).fetchone()
            watch = json.dumps(it["watch"], sort_keys=True, default=str)
            if row is None:
                if not baseline:
                    events.append(self._event(it, "new", f"{it['kind']} {it['status']}"))
                first = ts
            else:
                old_status, old_watch = row
                if not baseline and old_watch != watch:
                    old = json.loads(old_watch)
                    changed = {k: [old.get(k), v] for k, v in it["watch"].items() if json.dumps(old.get(k), default=str) != json.dumps(v, default=str)}
                    became_open = it["status"] != old_status and is_open(it)
                    events.append(self._event(it, "opened" if became_open else "changed", json.dumps(changed, default=str)))
                first = None
            self.db.execute(
                "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(platform, id) DO UPDATE SET"
                " kind=excluded.kind, name=excluded.name, url=excluded.url, status=excluded.status,"
                " reward_usd=excluded.reward_usd, start=excluded.start, end_=excluded.end_, fee_usd=excluded.fee_usd,"
                " kyc=excluded.kyc, tags=excluded.tags, watch=excluded.watch, last_seen=excluded.last_seen",
                (platform, it["id"], it["kind"], it["name"], it["url"], it["status"], it.get("reward_usd"), it.get("start"),
                 it.get("end"), it.get("fee_usd"), str(it.get("kyc")), json.dumps(it.get("tags") or []), watch, first or ts, ts))
        if baseline and items:
            self.db.execute("INSERT INTO baseline VALUES (?,?)", (platform, ts))
        self.db.commit()
        return events

    def run_once(self, sources: Optional[Dict[str, Callable[[], List[dict]]]] = None) -> List[dict]:
        events = []
        for name, fetch in (sources or SOURCES).items():
            try:
                items = fetch()
                events += self.ingest(name, items)
                self.db.execute("INSERT INTO runs VALUES (?,?,?,?,?)", (now_iso(), name, 1, len(items), None))
                logger.info("%s: %d items", name, len(items))
            except Exception as exc:  # one broken source must not stop the others
                self.db.execute("INSERT INTO runs VALUES (?,?,?,?,?)", (now_iso(), name, 0, 0, str(exc)[:300]))
                logger.warning("%s failed: %s", name, str(exc)[:200])
            self.db.commit()
        for e in events:
            logger.info("EVENT %s %s %s | %s | %s", e["platform"], e["event"], e["name"], e["detail"][:160], e["url"])
        return events

    def report(self, days: int = 14) -> str:
        now = datetime.now(timezone.utc)
        lines = []
        rows = self.db.execute("SELECT platform, id, kind, name, url, status, reward_usd, start, end_, fee_usd, kyc, tags,"
                               " first_seen FROM items").fetchall()
        cols = ["platform", "id", "kind", "name", "url", "status", "reward_usd", "start", "end_", "fee_usd", "kyc", "tags", "first_seen"]
        items = [dict(zip(cols, r)) for r in rows]
        contests = sorted((i for i in items if i["kind"] == "contest" and is_open(i, now)),
                          key=lambda i: parse_date(i["end_"]) or now + timedelta(days=999))
        lines.append(f"== Open audit contests ({len(contests)}) ==")
        for i in contests:
            lines.append(f"  {i['platform']:<11} ${(i['reward_usd'] or 0):>10,.0f}  ends {_day(i['end_']):<10} {i['name'][:50]:<50} {i['url']}")
        fresh = [i for i in items if i["kind"] == "bounty" and is_open(i, now)
                 and (parse_date(i["start"]) or datetime.min.replace(tzinfo=timezone.utc)) > now - timedelta(days=days)]
        lines.append(f"\n== Bounties launched in the last {days} days ({len(fresh)}) ==")
        for i in sorted(fresh, key=lambda i: i["start"] or "", reverse=True):
            fee = f"fee ${i['fee_usd']:.0f}" if i["fee_usd"] else "no fee"
            lines.append(f"  {i['platform']:<11} up to ${(i['reward_usd'] or 0):>10,.0f}  {(i['start'] or '')[:10]}  {fee:<8} {i['name'][:45]:<45} {i['url']}")
        since = (now - timedelta(days=days)).isoformat(timespec="seconds")
        ev = self.db.execute("SELECT e.ts, e.platform, e.event, e.detail, i.name, i.url FROM events e JOIN items i"
                             " ON i.platform=e.platform AND i.id=e.id WHERE e.ts >= ? ORDER BY e.ts DESC LIMIT 60", (since,)).fetchall()
        lines.append(f"\n== Events in the last {days} days ({len(ev)}) ==")
        for ts, platform, event, detail, name, url in ev:
            lines.append(f"  {ts[:16]} {platform:<11} {event:<8} {name[:40]:<40} {detail[:70]}  {url}")
        runs = self.db.execute("SELECT platform, max(ts), sum(ok), count(*) FROM runs GROUP BY platform").fetchall()
        lines.append("\n== Sources ==")
        for platform, last, ok, n in runs:
            lines.append(f"  {platform:<11} last run {last[:16]}  {ok}/{n} runs ok  | AI rule: {AI_RULES.get(platform, '?')}")
        return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--days", type=int, default=14)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    w = Watch()
    if args.report:
        print(w.report(args.days))
    else:
        w.run_once()


if __name__ == "__main__":
    main()
