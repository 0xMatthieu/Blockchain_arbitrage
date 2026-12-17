"""Conservative Polymarket <-> Kalshi market matcher. Pure functions; the watcher feeds it market dicts.

A pair is accepted when either
  * it is listed in polywatch/matches.json under "pairs" (manual, always wins), or
  * auto: the resolution dates are within MATCH_DAYS of each other, every number in one title appears in the
    other (strikes, years, dates must agree), no qualifier word (vice, above, below, primary, ...) appears in
    only one of the two titles, the token-sort similarity of the normalised titles is at least MATCH_MIN_SIM,
    the best Kalshi candidate beats the runner-up by MATCH_MARGIN, and that Kalshi market is the pick of one
    Polymarket market only (no ambiguous picks).
  * pairs listed under "block" are never used.
Auto-matching is a lead, not proof: two titles can read alike and resolve differently (different sources,
cut-off times, tie rules). Treat every auto pair as unverified until you have read both rule sets, then pin
it in matches.json.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Tuple

STOP = set("will the a an be in on of to by at for and or is are does do than this that with from before after "
           "end yes no who what which its it as vs".split())
WORD = re.compile(r"[a-z]+|\d+(?:\.\d+)?")
# Words that change what a market pays on: if one title has one and the other does not, it is not the same bet
# ("Vice-Presidential nominee" vs "Presidential nominee", "above" vs "below", "primary" vs "general").
QUALIFIERS = set("vice vp above below over under not without less more least most fewer first second third last "
                 "runoff primary general senate house governor mayor popular electoral margin tie draw exactly "
                 "between min max high low highest lowest top bottom half quarter round seat seats majority "
                 "control lead leader leads out drop resign impeach indicted convicted acquit".split())
SYNONYMS = {"nomination": "nominee", "nominated": "nominee", "wins": "win", "won": "win", "winner": "win",
            "acquire": "buy", "acquires": "buy", "purchase": "buy", "championship": "champion"}


def normalise(text: str) -> List[str]:
    t = (text or "").lower().replace(",", "").replace("$", " ").replace("%", " pct ")
    return [SYNONYMS.get(w, w) for w in WORD.findall(t.replace("-", " ")) if w not in STOP]


def numbers(tokens: List[str]) -> set:
    return {w for w in tokens if w[0].isdigit()}


def similarity(a: List[str], b: List[str]) -> float:
    """Token-sort ratio in [0, 1]: order-insensitive, tolerant of small wording changes."""
    return SequenceMatcher(None, " ".join(sorted(a)), " ".join(sorted(b))).ratio()


def load_manual(path: Path) -> Tuple[List[dict], set]:
    if not path.exists():
        return [], set()
    data = json.loads(path.read_text(encoding="utf-8"))
    block = {(b.get("polymarket"), b.get("kalshi")) for b in data.get("block", [])}
    return data.get("pairs", []), block


def auto_match(poly: List[dict], kalshi: List[dict], min_sim: float, days: float, margin: float) -> List[dict]:
    """poly: {id, text, end_ts}; kalshi: {ticker, text, end_ts}. Returns [{polymarket, kalshi, score}]."""
    k_tok = {k["ticker"]: normalise(k["text"]) for k in kalshi}
    k_by = {k["ticker"]: k for k in kalshi}
    df: Dict[str, int] = defaultdict(int)
    index: Dict[str, set] = defaultdict(set)
    for t, toks in k_tok.items():
        for w in set(toks):
            df[w] += 1
            index[w].add(t)
    rare_cut = max(20, len(kalshi) // 50)    # words in more than 2% of markets do not select candidates
    out = []
    for p in poly:
        ptok = normalise(p["text"])
        pnum = numbers(ptok)
        cands = set()
        for w in set(ptok):
            if df.get(w, 0) <= rare_cut and not w[0].isdigit():
                cands |= index.get(w, set())
        scored = []
        for t in cands:
            k = k_by[t]
            if p["end_ts"] is None or k["end_ts"] is None or abs(p["end_ts"] - k["end_ts"]) > days * 86400:
                continue
            if numbers(k_tok[t]) != pnum or (set(ptok) ^ set(k_tok[t])) & QUALIFIERS:
                continue
            scored.append((similarity(ptok, k_tok[t]), t))
        if not scored:
            continue
        scored.sort(reverse=True)
        best, ticker = scored[0]
        runner = scored[1][0] if len(scored) > 1 else 0.0
        if best >= min_sim and best - runner >= margin:
            out.append({"polymarket": p["id"], "kalshi": ticker, "score": round(best, 3)})
    claimed: Dict[str, int] = defaultdict(int)
    for m in out:
        claimed[m["kalshi"]] += 1
    return [m for m in out if claimed[m["kalshi"]] == 1]   # one Kalshi market wanted by two: ambiguous, drop both
