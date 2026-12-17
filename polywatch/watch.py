"""Prediction-market inefficiency watcher: read-only, never trades, signs nothing, uses no account or key.

It measures how often, how large and how long two kinds of gaps that pay at resolution exist, after taker
fees, walking the order books for the executable size (not only the top of book):

  binary_buy     Polymarket binary market: ask YES + ask NO < 1. Buy both; one pays $1.
  binary_sell    bid YES + bid NO > 1. Split $1 into YES + NO, sell both.
                 (Kept as a control: the CLOB publishes the NO book as the mirror of the YES book, YES ask =
                 1 - NO bid, so ask + ask = 1 + spread and bid + bid = 1 - spread. Seeing one means a bug or a
                 stale book, not an opportunity.)
  negrisk_buy    Polymarket negRisk event (mutually exclusive outcomes): sum of YES asks over every outcome < 1.
                 Only on events whose outcome set is known to be exhaustive (rule below).
  negrisk_sell   sum of YES bids > 1. Mint each leg (split $1, or negRisk convert) and sell every YES: if a
                 listed outcome wins you keep N-1 NO payouts, if none does N, so this side does not need an
                 exhaustive set.
  cross_pk       Polymarket vs Kalshi on a matched market: YES ask on one venue + NO ask on the other < 1,
                 after both venues' fees.

  !! CROSS-VENUE GAPS ARE NOT RISK-FREE. Two venues can word a market alike and still resolve it differently
  !! (resolution source, cut-off time and time zone, tie / postponement / cancellation rules, "announce" vs
  !! "officially"). If they diverge both legs can lose. Auto-matched pairs (polywatch/match.py) are leads only;
  !! read both rule books before trusting a pair, then pin it in polywatch/matches.json.

Exhaustive-set rule for negrisk_buy (Gamma API flags): event.negRisk true and event.negRiskAugmented false, no
market flagged negRiskOther, and every market of the event either tradeable (active, not closed,
acceptingOrders, enableOrderBook) or closed and resolved NO (outcomePrices ["0", "1"]). Augmented events carry
placeholder and "Other" markets that cannot be bought, so the YES legs we can buy do not cover every outcome.
A market closed and resolved YES means the event is over: skipped.

Fees (verified Dec 2026): each Gamma market carries feesEnabled + feeSchedule {rate, exponent, takerOnly};
taker fee per share = rate * p * (1 - p) (https://docs.polymarket.com/trading/fees), rate 0 to 0.05 by
category, makers pay nothing. We assume taker fills on every leg. Kalshi: round up to the cent of
0.07 * multiplier * C * P * (1 - P) per order, multiplier from the series (polywatch/sets.py has the sources).
Not modelled: Polygon gas, Polymarket's 5-share minimum order, the time to fill N legs one after another (legs
can move in between), capital locked until resolution, and stale books (each leg is a snapshot from the same
batched request, not an atomic view).

Endpoints (public, no auth):
  Gamma   GET  https://gamma-api.polymarket.com/events?active=true&closed=false&order=volume24hr (100 per page)
  CLOB    POST https://clob.polymarket.com/books  [{"token_id": ...}, ...]  (max 500 per request; 500 req/10 s)
  Kalshi  GET  https://api.elections.kalshi.com/trade-api/v2/markets?status=open&mve_filter=exclude&limit=1000
          GET  .../markets/orderbooks?tickers=A&tickers=B  (max 100; bids only: YES ask = 1 - best NO bid)
          GET  .../series/{series_ticker}  (fee_type, fee_multiplier)

Records go to logs/polywatch.sqlite (only when a gap exists):
  observations  one row per gap per poll: type, ids, titles, top-of-book price sum, sets, $ committed, net $
  episodes      stretches when a unit kept a gap: start, end, seconds, max net profit, max size
  polls         what each poll scanned (units per type, books fetched)
Status: logs/polywatch_status.json.

Run:    python -m polywatch.watch [--polls N]      Report: python -m polywatch.watch --report
Settings (env): PW_POLL_S (45), PW_REFRESH_S (900), PW_MIN_EVENT_VOLUME_USD (1000), PW_MIN_MARKET_VOLUME_USD
(1000), PW_MIN_PROFIT_USD (0.01), PW_KALSHI (1), PW_KALSHI_REFRESH_S (3600), PW_KALSHI_MIN_VOLUME (500
contracts/24 h), PW_MATCH_MIN_SIM (0.85), PW_MATCH_DAYS (3), PW_MATCH_MARGIN (0.03), PW_MIN_APR (0.20, report).

A gap that pays at resolution is only an edge if it beats holding the money elsewhere until then: every record
carries the days to resolution and the report shows the annualised return (a 7% gap on an event a year out is
roughly the cost of capital, and is what long-dated negRisk sets typically show).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sqlite3
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

from polywatch import match, sets

logger = logging.getLogger("polywatch")

GAMMA = os.getenv("PW_GAMMA_URL", "https://gamma-api.polymarket.com")
CLOB = os.getenv("PW_CLOB_URL", "https://clob.polymarket.com")
KALSHI = os.getenv("PW_KALSHI_URL", "https://api.elections.kalshi.com/trade-api/v2")
POLL_S = float(os.getenv("PW_POLL_S", 45))
REFRESH_S = float(os.getenv("PW_REFRESH_S", 900))
MIN_EVENT_VOL = float(os.getenv("PW_MIN_EVENT_VOLUME_USD", 1000))
MIN_MARKET_VOL = float(os.getenv("PW_MIN_MARKET_VOLUME_USD", 1000))
MIN_PROFIT = float(os.getenv("PW_MIN_PROFIT_USD", 0.01))
MIN_APR = float(os.getenv("PW_MIN_APR", 0.20))     # report: below this annualised return a gap is just carry
KALSHI_ON = os.getenv("PW_KALSHI", "1") not in ("0", "false", "no")
KALSHI_REFRESH_S = float(os.getenv("PW_KALSHI_REFRESH_S", 3600))
KALSHI_MIN_VOL = float(os.getenv("PW_KALSHI_MIN_VOLUME", 500))
MATCH_MIN_SIM = float(os.getenv("PW_MATCH_MIN_SIM", 0.85))
MATCH_DAYS = float(os.getenv("PW_MATCH_DAYS", 3))
MATCH_MARGIN = float(os.getenv("PW_MATCH_MARGIN", 0.03))
BOOK_BATCH, KALSHI_BATCH = 500, 100
DEFAULT_FEE_RATE = 0.05   # feesEnabled but no feeSchedule: assume the highest category rate
LOGS = Path("logs")
DB_PATH, STATUS_PATH = LOGS / "polywatch.sqlite", LOGS / "polywatch_status.json"
MATCHES_PATH = Path(__file__).with_name("matches.json")
TYPES = ("binary_buy", "binary_sell", "negrisk_buy", "negrisk_sell", "cross_pk")
CROSS_WARNING = ("WARNING: cross_pk gaps are NOT risk-free. Polymarket and Kalshi can resolve look-alike markets"
                 " differently (source, cut-off time, tie/cancel rules); auto-matched pairs are unverified leads.")

SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (ts REAL, type TEXT, venue TEXT, unit TEXT, event_id TEXT, market_ids TEXT,
    event_title TEXT, title TEXT, n_outcomes INTEGER, price_sum REAL, sets REAL, size_usd REAL, net_usd REAL,
    detail TEXT, days REAL);
CREATE INDEX IF NOT EXISTS obs_unit ON observations (type, unit, ts);
CREATE TABLE IF NOT EXISTS episodes (type TEXT, unit TEXT, event_title TEXT, title TEXT, start REAL, end REAL,
    seconds REAL, polls INTEGER, max_net REAL, max_size REAL, min_price_sum REAL, ended TEXT, days REAL,
    max_apr REAL);
CREATE TABLE IF NOT EXISTS polls (ts REAL, seconds REAL, tokens INTEGER, books INTEGER, binary INTEGER,
    negrisk_buy INTEGER, negrisk_sell INTEGER, cross_pairs INTEGER, kalshi_books INTEGER, gaps INTEGER);
"""

SESSION = requests.Session()
SESSION.headers["User-Agent"] = "polywatch-readonly/1.0"


def call(method: str, url: str, **kw) -> object:
    """HTTP with backoff on 429 / 5xx (honours Retry-After)."""
    for attempt in range(6):
        try:
            r = SESSION.request(method, url, timeout=30, **kw)
        except requests.RequestException:
            if attempt == 5:
                raise
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            wait = float(r.headers.get("Retry-After") or 2 ** attempt)
            logger.warning("%s %s -> %d, backing off %.0f s", method, url.split("?")[0], r.status_code, wait)
            time.sleep(min(wait, 60))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"{url.split('?')[0]}: still throttled after retries")


def jlist(v) -> list:
    if isinstance(v, list):
        return v
    try:
        return json.loads(v or "[]")
    except ValueError:
        return []


def iso_ts(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def annualised(net: float, size: float, days: Optional[float]) -> Optional[float]:
    """Return on the dollars committed, per year until resolution: a 3% gap a year out is carry, not an edge."""
    if not size or days is None:
        return None
    return net / size * 365 / max(days, 1.0)


def tradeable(m: dict) -> bool:
    return bool(m.get("active") and not m.get("closed") and m.get("acceptingOrders") and m.get("enableOrderBook", True)
                and len(jlist(m.get("clobTokenIds"))) == 2)


def poly_fee(m: dict) -> sets.FeeFn:
    if not m.get("feesEnabled"):
        return sets.polymarket_fee(0)
    fs = m.get("feeSchedule") or {}
    if "rate" not in fs:
        return sets.polymarket_fee(DEFAULT_FEE_RATE)
    return sets.polymarket_fee(float(fs["rate"]), float(fs.get("exponent") or 1))


def kalshi_ladders(book: dict) -> Tuple[sets.Ladder, sets.Ladder]:
    """Kalshi orderbook_fp -> (YES asks, NO asks). The book lists bids only: a NO bid at q is a YES ask at 1 - q."""
    yes_bids = sets.bids(book.get("yes_dollars") or [])
    no_bids = sets.bids(book.get("no_dollars") or [])
    return sets.complement(no_bids), sets.complement(yes_bids)


class Watcher:
    def __init__(self) -> None:
        LOGS.mkdir(exist_ok=True)
        self.db = sqlite3.connect(DB_PATH)
        self.db.executescript(SCHEMA)
        self.binary: List[dict] = []       # {unit, event_id, event_title, title, yes, no, fee, cid}
        self.negrisk: List[dict] = []      # {unit, event_id, event_title, legs: [{yes, fee, title, cid}], buy_ok}
        self.poly_markets: Dict[str, dict] = {}   # conditionId and slug -> market summary (for matching)
        self.kalshi: List[dict] = []
        self.pairs: List[dict] = []        # {unit, poly, kalshi ticker, invert, how, score, mult}
        self.fee_mult: Dict[str, Tuple[str, float]] = {}
        self.open: Dict[Tuple[str, str], dict] = {}
        self.loaded_at = self.kalshi_at = 0.0
        self.kalshi_thread: Optional[threading.Thread] = None
        self.kalshi_new: Optional[List[dict]] = None
        self.counters: Dict[str, int] = {"polls": 0, "errors": 0, "episodes": 0}
        self.last_scan: Dict[str, int] = {}
        self.running = True

    # -- market lists ----------------------------------------------------------------------------
    def refresh(self) -> None:
        events, offset = [], 0
        while True:
            page = call("GET", f"{GAMMA}/events", params={"active": "true", "closed": "false", "limit": 100,
                                                        "offset": offset, "order": "volume24hr", "ascending": "false"})
            if not page:
                break
            events += page
            offset += len(page)
            if float(page[-1].get("volume24hr") or 0) < MIN_EVENT_VOL:
                break
        binary, negrisk, poly = [], [], {}
        skipped = {"augmented": 0, "placeholder": 0, "resolved": 0}
        for e in events:
            if float(e.get("volume24hr") or 0) < MIN_EVENT_VOL:
                continue
            ev = {"event_id": str(e.get("id")), "event_title": e.get("title") or ""}
            legs = []
            buy_ok = bool(e.get("negRisk")) and not e.get("negRiskAugmented")
            for m in e.get("markets") or []:
                toks = jlist(m.get("clobTokenIds"))
                if m.get("negRiskOther"):
                    buy_ok = False
                if not tradeable(m):
                    prices = jlist(m.get("outcomePrices"))
                    if m.get("closed") and prices[:1] == ["0"]:
                        continue                         # resolved NO: no longer an outcome
                    if m.get("closed") and prices[:1] == ["1"]:
                        skipped["resolved"] += buy_ok
                    elif buy_ok:
                        skipped["placeholder"] += 1
                    buy_ok = False
                    continue
                title = m.get("groupItemTitle") or m.get("question") or ""
                summ = {"cid": m.get("conditionId"), "yes": toks[0], "no": toks[1], "fee": poly_fee(m),
                        "title": m.get("question") or title, "short": title, "end_ts": iso_ts(m.get("endDate")),
                        **ev}
                poly[summ["cid"]] = summ
                if m.get("slug"):
                    poly[m["slug"]] = summ
                if float(m.get("volume24hr") or 0) >= MIN_MARKET_VOL:
                    binary.append({"unit": summ["cid"], **summ})
                legs.append(summ)
            if e.get("negRisk") and len(legs) >= 2:
                if e.get("negRiskAugmented"):
                    skipped["augmented"] += 1
                negrisk.append({"unit": ev["event_id"], "legs": legs, "buy_ok": buy_ok,
                                "end_ts": max(filter(None, (lg["end_ts"] for lg in legs)), default=None), **ev})
        self.binary, self.negrisk, self.poly_markets = binary, negrisk, poly
        self.loaded_at = time.time()
        logger.info("Polymarket: %d events >= $%.0f/24h, %d binary markets >= $%.0f/24h, %d negRisk events "
                    "(%d exhaustive for the buy side; not: %s)", sum(float(e.get("volume24hr") or 0) >= MIN_EVENT_VOL
                    for e in events), MIN_EVENT_VOL, len(binary), MIN_MARKET_VOL, len(negrisk),
                    sum(n["buy_ok"] for n in negrisk), skipped)
        self.rematch()

    def _load_kalshi(self) -> None:
        try:
            out, cursor = [], None
            while True:
                params = {"status": "open", "limit": 1000, "mve_filter": "exclude"}
                if cursor:
                    params["cursor"] = cursor
                d = call("GET", f"{KALSHI}/markets", params=params)
                for k in d.get("markets") or []:
                    if float(k.get("volume_24h_fp") or 0) >= KALSHI_MIN_VOL:
                        out.append({"ticker": k["ticker"], "event": k.get("event_ticker") or "",
                                    "text": f"{k.get('title') or ''} {k.get('yes_sub_title') or ''}",
                                    "end_ts": iso_ts(k.get("expected_expiration_time") or k.get("close_time"))})
                cursor = d.get("cursor")
                if not cursor or not d.get("markets") or not self.running:
                    break
            self.kalshi_new = out
        except Exception as exc:  # retry at the next refresh
            logger.warning("Kalshi market list failed: %s", str(exc)[:200])
            self.kalshi_new = []

    def kalshi_tick(self) -> None:
        """Kalshi's open list is ~140 pages: load it in the background, swap it in when done."""
        if not KALSHI_ON:
            return
        if self.kalshi_thread is None and time.time() - self.kalshi_at > KALSHI_REFRESH_S:
            self.kalshi_thread = threading.Thread(target=self._load_kalshi, daemon=True)
            self.kalshi_thread.start()
        elif self.kalshi_thread is not None and not self.kalshi_thread.is_alive():
            self.kalshi_thread = None
            self.kalshi_at = time.time()
            if self.kalshi_new:
                self.kalshi = self.kalshi_new
                logger.info("Kalshi: %d open markets >= %.0f contracts/24h", len(self.kalshi), KALSHI_MIN_VOL)
                self.rematch()

    def series_fee(self, event_ticker: str) -> float:
        series = event_ticker.split("-")[0]
        if series not in self.fee_mult:
            try:
                s = call("GET", f"{KALSHI}/series/{series}").get("series") or {}
                ftype, mult = s.get("fee_type") or "?", float(s.get("fee_multiplier") or 1)
                if not ftype.startswith("quadratic"):
                    logger.warning("Kalshi series %s fee_type %s: using the quadratic formula", series, ftype)
                    mult = max(mult, 1.0)
            except Exception:
                ftype, mult = "?", 1.0
            self.fee_mult[series] = (ftype, mult)
        return self.fee_mult[series][1]

    def rematch(self) -> None:
        if not KALSHI_ON:
            return
        manual, block = match.load_manual(MATCHES_PATH)
        kal = {k["ticker"]: k for k in self.kalshi}
        uniq = {m["cid"]: m for m in self.poly_markets.values()}
        pairs = []
        for mp in manual:
            p = self.poly_markets.get(mp.get("polymarket"))
            if p is None:
                p = self._fetch_poly(mp.get("polymarket") or "")
            k = kal.get(mp.get("kalshi"))
            if k is None and mp.get("kalshi"):
                try:
                    km = call("GET", f"{KALSHI}/markets/{mp['kalshi']}").get("market") or {}
                    k = {"ticker": km["ticker"], "event": km.get("event_ticker") or "", "text": km.get("title") or "",
                         "end_ts": iso_ts(km.get("expected_expiration_time") or km.get("close_time"))}
                except Exception:
                    k = None
            if p and k:
                pairs.append({"poly": p, "kalshi": k, "invert": bool(mp.get("invert")), "how": "manual", "score": 1.0})
            else:
                logger.warning("manual pair not found or not tradeable: %s / %s", mp.get("polymarket"), mp.get("kalshi"))
        seen = {pr["poly"]["cid"] for pr in pairs}
        if self.kalshi:
            auto = match.auto_match([{"id": c, "text": m["title"], "end_ts": m["end_ts"]} for c, m in uniq.items()],
                                    self.kalshi, MATCH_MIN_SIM, MATCH_DAYS, MATCH_MARGIN)
            for a in auto:
                if a["polymarket"] in seen or (a["polymarket"], a["kalshi"]) in block:
                    continue
                pairs.append({"poly": uniq[a["polymarket"]], "kalshi": kal[a["kalshi"]], "invert": False,
                              "how": "auto", "score": a["score"]})
        for pr in pairs:
            pr["mult"] = self.series_fee(pr["kalshi"]["event"] or pr["kalshi"]["ticker"])
            pr["unit"] = f"{pr['poly']['cid']}|{pr['kalshi']['ticker']}"
        self.pairs = pairs
        logger.info("cross-venue pairs: %d (%d manual, %d auto)", len(pairs), sum(p["how"] == "manual" for p in pairs),
                    sum(p["how"] == "auto" for p in pairs))
        for pr in pairs:
            logger.info("  pair [%s %.2f] %s  <->  %s %s", pr["how"], pr["score"], pr["poly"]["title"][:70],
                        pr["kalshi"]["ticker"], pr["kalshi"]["text"][:70])

    def _fetch_poly(self, ident: str) -> Optional[dict]:
        key = "condition_ids" if ident.startswith("0x") else "slug"
        try:
            ms = call("GET", f"{GAMMA}/markets", params={key: ident})
        except Exception:
            return None
        for m in ms or []:
            if tradeable(m):
                toks = jlist(m["clobTokenIds"])
                return {"cid": m.get("conditionId"), "yes": toks[0], "no": toks[1], "fee": poly_fee(m),
                        "title": m.get("question") or "", "short": m.get("question") or "", "end_ts": iso_ts(m.get("endDate")),
                        "event_id": "", "event_title": m.get("question") or ""}
        return None

    # -- one poll --------------------------------------------------------------------------------
    def fetch_books(self, tokens: List[str]) -> Dict[str, dict]:
        chunks = [tokens[i:i + BOOK_BATCH] for i in range(0, len(tokens), BOOK_BATCH)]
        with ThreadPoolExecutor(4) as ex:
            parts = ex.map(lambda c: call("POST", f"{CLOB}/books", json=[{"token_id": t} for t in c]), chunks)
            return {b["asset_id"]: b for part in parts for b in (part or [])}

    def fetch_kalshi_books(self, tickers: List[str]) -> Dict[str, dict]:
        out = {}
        for i in range(0, len(tickers), KALSHI_BATCH):
            q = "&".join("tickers=" + t for t in tickers[i:i + KALSHI_BATCH])
            for ob in call("GET", f"{KALSHI}/markets/orderbooks?{q}").get("orderbooks") or []:
                out[ob.get("ticker")] = ob.get("orderbook_fp") or {}
        return out

    def poll(self) -> None:
        t0 = time.time()
        if t0 - self.loaded_at > REFRESH_S:
            self.refresh()
        self.kalshi_tick()
        tokens = {t for b in self.binary for t in (b["yes"], b["no"])}
        tokens |= {leg["yes"] for n in self.negrisk for leg in n["legs"]}
        tokens |= {t for pr in self.pairs for t in (pr["poly"]["yes"], pr["poly"]["no"])}
        books = self.fetch_books(sorted(tokens))
        kbooks = self.fetch_kalshi_books(sorted({pr["kalshi"]["ticker"] for pr in self.pairs})) if self.pairs else {}
        ask = lambda t: sets.asks((books.get(t) or {}).get("asks"))
        bid = lambda t: sets.bids((books.get(t) or {}).get("bids"))
        now = time.time()
        gaps: Dict[Tuple[str, str], tuple] = {}   # (type, unit) -> observation row

        def record(typ, venue, unit, event_id, market_ids, event_title, title, n, fill, net, end_ts, detail=""):
            if net >= MIN_PROFIT and fill.sets > 0:
                days = max((end_ts - now) / 86400, 0.0) if end_ts else None
                gaps[(typ, unit)] = (now, typ, venue, unit, event_id, ",".join(market_ids), event_title, title, n,
                                     fill.first_sum, fill.sets, fill.cost, net, detail, days)

        for b in self.binary:
            fees = [b["fee"], b["fee"]]
            for typ, side, lad in (("binary_buy", "buy", ask), ("binary_sell", "sell", bid)):
                f = sets.walk_set([lad(b["yes"]), lad(b["no"])], fees, side)
                record(typ, "polymarket", b["unit"], b["event_id"], [b["cid"]], b["event_title"], b["title"], 2,
                       f, f.profit, b["end_ts"])
        nr_buy = 0
        for n in self.negrisk:
            fees = [leg["fee"] for leg in n["legs"]]
            ids = [leg["cid"] for leg in n["legs"]]
            if n["buy_ok"]:
                nr_buy += 1
                f = sets.walk_set([ask(leg["yes"]) for leg in n["legs"]], fees, "buy")
                record("negrisk_buy", "polymarket", n["unit"], n["event_id"], ids, n["event_title"], n["event_title"],
                       len(ids), f, f.profit, n["end_ts"])
            f = sets.walk_set([bid(leg["yes"]) for leg in n["legs"]], fees, "sell")
            record("negrisk_sell", "polymarket", n["unit"], n["event_id"], ids, n["event_title"], n["event_title"],
                   len(ids), f, f.profit, n["end_ts"])
        for pr in self.pairs:
            kb = kbooks.get(pr["kalshi"]["ticker"])
            if kb is None:
                continue
            k_yes, k_no = kalshi_ladders(kb)
            if pr["invert"]:
                k_yes, k_no = k_no, k_yes
            p = pr["poly"]
            kfee = sets.kalshi_fee_per_share(pr["mult"])
            best = None
            for label, poly_lad, k_lad in (("poly YES + kalshi NO", ask(p["yes"]), k_no),
                                           ("poly NO + kalshi YES", ask(p["no"]), k_yes)):
                f = sets.walk_set([poly_lad, k_lad], [p["fee"], kfee], "buy")
                net = sets.kalshi_exact(f, k_lad, pr["mult"]) if f.sets > 0 else 0.0
                if best is None or net > best[1]:
                    best = (f, net, label)
            f, net, label = best
            record("cross_pk", "polymarket+kalshi", pr["unit"], p["event_id"], [p["cid"], pr["kalshi"]["ticker"]],
                   p["event_title"], f"{p['title']}  <->  {pr['kalshi']['text']}", 2, f, net,
                   max(filter(None, (p["end_ts"], pr["kalshi"].get("end_ts"))), default=None), f"{label}; match={pr['how']}:{pr['score']}")

        self.db.executemany(f"INSERT INTO observations VALUES ({','.join('?' * 15)})", list(gaps.values()))
        for key, row in gaps.items():
            ep = self.open.get(key)
            apr = annualised(row[12], row[11], row[14])
            if ep is None:
                self.open[key] = {"start": now, "last": now, "polls": 1, "max_net": row[12], "max_size": row[11],
                                  "min_sum": row[9], "event_title": row[6], "title": row[7], "days": row[14],
                                  "max_apr": apr}
                self.counters["episodes"] += 1
            else:
                ep.update(last=now, polls=ep["polls"] + 1, max_net=max(ep["max_net"], row[12]),
                          max_size=max(ep["max_size"], row[11]), min_sum=min(ep["min_sum"], row[9]),
                          max_apr=max(filter(None, (ep["max_apr"], apr)), default=None))
        for key in [k for k in self.open if k not in gaps]:
            self._close(key, now, "gone")
        self.last_scan = {"tokens": len(tokens), "books": len(books), "binary": len(self.binary),
                          "negrisk_buy": nr_buy, "negrisk_sell": len(self.negrisk), "cross_pairs": len(self.pairs),
                          "kalshi_books": len(kbooks), "gaps": len(gaps)}
        self.db.execute("INSERT INTO polls VALUES (?,?,?,?,?,?,?,?,?,?)", (now, time.time() - t0, *self.last_scan.values()))
        self.db.commit()
        self.counters["polls"] += 1
        by_type: Dict[str, int] = {}
        for typ, _ in gaps:
            by_type[typ] = by_type.get(typ, 0) + 1
        logger.info("poll %d: %s | gaps %s | %.1f s", self.counters["polls"], self.last_scan, by_type or "-",
                    time.time() - t0)

    def _close(self, key: Tuple[str, str], end: float, why: str) -> None:
        ep = self.open.pop(key)
        self.db.execute("INSERT INTO episodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (key[0], key[1], ep["event_title"], ep["title"], ep["start"], end, end - ep["start"],
                         ep["polls"], ep["max_net"], ep["max_size"], ep["min_sum"], why, ep["days"], ep["max_apr"]))

    def close_all(self) -> None:
        """At exit: close open episodes at their last sighting, flagged so the report can tell them apart."""
        for key in list(self.open):
            self._close(key, self.open[key]["last"], "still_open_at_exit")
        self.db.commit()

    def write_status(self) -> None:
        tmp = STATUS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), **self.counters, "scan": self.last_scan,
                                   "open": [f"{t}:{self.open[(t, u)]['title'][:60]}" for t, u in self.open],
                                   "kalshi_markets": len(self.kalshi)}, indent=2), encoding="utf-8")
        tmp.replace(STATUS_PATH)

    def run(self, polls: Optional[int] = None) -> None:
        done = 0
        while self.running and (polls is None or done < polls):
            t0 = time.time()
            try:
                self.poll()
            except Exception as exc:  # keep watching through API hiccups
                self.counters["errors"] += 1
                logger.warning("poll error: %s", str(exc)[:200])
            done += 1
            self.write_status()
            if polls is not None and done >= polls:
                break
            while self.running and time.time() - t0 < POLL_S:
                time.sleep(0.5)
        self.close_all()
        self.write_status()


def report() -> None:
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    q = lambda sql, *p: db.execute(sql, p).fetchall()
    n, t0, t1 = q("SELECT COUNT(*), MIN(ts), MAX(ts) FROM polls")[0]
    if not n:
        print("no data yet")
        return
    print(f"{n} polls over {(t1 - t0) / 60:.1f} min. Net = profit at the executable size after taker fees"
          f" (Polymarket rate*p*(1-p); Kalshi 0.07*p*(1-p) rounded up per order), before gas. Gaps >= ${MIN_PROFIT}.")
    avg = q("SELECT AVG(tokens), AVG(books), AVG(binary), AVG(negrisk_buy), AVG(negrisk_sell), AVG(cross_pairs),"
            " AVG(kalshi_books), AVG(seconds) FROM polls")[0]
    print("scanned per poll (mean): %.0f Polymarket tokens (%.0f books returned), %.0f binary markets, %.0f negRisk"
          " events buy side (exhaustive) / %.0f sell side, %.0f cross-venue pairs (%.0f Kalshi books); poll took %.1f s"
          % avg)
    print(f"\n{'type':13s} {'obs':>6s} {'episodes':>8s} {'med_s':>7s} {'max_s':>7s} {'sum max$':>9s} {'max net$':>9s}"
          f" {'max size$':>10s} {'open@exit':>9s} {'apr>=' + format(MIN_APR, '.0%'):>9s}")
    for typ in TYPES:
        obs = q("SELECT COUNT(*) FROM observations WHERE type=?", typ)[0][0]
        eps = q("SELECT seconds, max_net, max_size, ended, max_apr FROM episodes WHERE type=?", typ)
        secs = [e[0] for e in eps]
        f = lambda v, fmt="{:,.2f}": "-" if v is None else fmt.format(v)
        print(f"{typ:13s} {obs:6d} {len(eps):8d} {f(statistics.median(secs) if secs else None, '{:,.0f}'):>7s}"
              f" {f(max(secs, default=None), '{:,.0f}'):>7s} {f(sum(e[1] for e in eps) if eps else None):>9s}"
              f" {f(max((e[1] for e in eps), default=None)):>9s} {f(max((e[2] for e in eps), default=None)):>10s}"
              f" {sum(e[3] != 'gone' for e in eps):9d} {sum((e[4] or 0) >= MIN_APR for e in eps):9d}")
    print("\nduration: a gap seen in one poll only lasts 0 s here (resolution = poll interval). sum max$: one capture per"
          " episode at its best moment. open@exit: still open when the run stopped (duration is a lower bound).\n"
          f"apr: net / size annualised to the resolution date. Below {MIN_APR:.0%} (PW_MIN_APR) a gap is mostly the"
          " price of locking capital until resolution (carry), not a mispricing.")
    top = q("SELECT type, event_title, title, COUNT(*), MAX(max_net), MAX(max_size), MAX(seconds), MIN(min_price_sum),"
            " MIN(days), MAX(max_apr) FROM episodes GROUP BY type, unit ORDER BY MAX(max_net) DESC LIMIT 15")
    if top:
        print(f"\ntop 15 by max net profit:\n{'type':13s} {'eps':>4s} {'max net$':>9s} {'size$':>9s} {'longest_s':>9s}"
              f" {'min sum':>7s} {'days':>5s} {'apr':>7s}  event / market")
        for typ, ev, title, ne, net, size, secs, psum, days, apr in top:
            name = ev if typ.startswith("negrisk") else f"{ev[:40]} / {title}"
            d = "-" if days is None else f"{days:5.0f}"
            a = "-" if apr is None else f"{apr:7.1%}"
            print(f"{typ:13s} {ne:4d} {net:9,.2f} {size:9,.0f} {secs:9,.0f} {psum:7.3f} {d:>5s} {a:>7s}  {name[:110]}")
    else:
        print("\nno gap episodes recorded.")
    if q("SELECT 1 FROM episodes WHERE type='cross_pk' LIMIT 1") or avg[5]:
        print("\n" + CROSS_WARNING)


def main() -> None:
    ap = argparse.ArgumentParser(description="Prediction-market complete-set and cross-venue gap watcher (read-only)")
    ap.add_argument("--report", action="store_true", help="summarise logs/polywatch.sqlite and exit")
    ap.add_argument("--polls", type=int, help="stop after this many polls")
    args = ap.parse_args()
    if args.report:
        report()
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logger.warning(CROSS_WARNING)
    w = Watcher()
    signal.signal(signal.SIGINT, lambda *_: setattr(w, "running", False))
    w.run(args.polls)


if __name__ == "__main__":
    main()
