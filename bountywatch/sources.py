"""Public listings of smart-contract audit contests and bug bounties, normalised to one item shape.

Each fetcher reads one public page or API (no login, no API key) and returns items:
    {"platform", "kind": "contest" | "bounty", "id", "name", "url", "status", "reward_usd", "start", "end",
     "fee_usd", "kyc", "tags", "watch": {fields whose change is worth an alert}}

Parsers take the raw text so the tests run offline on saved samples.
CodeHawks answers automated requests with HTTP 429 (bot check): it is left out rather than worked around.
"""
from __future__ import annotations

import hashlib
import html as _html
import json
import re
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

import requests

UA = "Mozilla/5.0 (compatible; bountywatch/0.1; read-only listing monitor)"
TIMEOUT = 30

# What each platform says about AI-assisted findings (read 2026-12-18; re-check a program's own rules before
# submitting). Shown in reports, not used to filter.
AI_RULES = {
    "cantina": "allowed if validated by you (PoC); unvalidated AI findings can mean a ban",
    "immunefi": "AI reports without impact info banned; third-party tracker says researcher terms ban AI reports: check",
    "sherlock": "no contest rule found",
    "hackenproof": "human validation / runnable PoC required",
}


def _get(url: str) -> str:
    r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
    r.raise_for_status()
    return r.text


def _hash(obj) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _num(x) -> Optional[float]:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _ts(epoch) -> Optional[str]:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds") if epoch else None


# -- Cantina ---------------------------------------------------------------------------------------------------------
def parse_cantina(text: str, kind: str) -> List[dict]:
    items = []
    for x in json.loads(text):
        tf = x.get("timeframe") or {}
        scope = x.get("assetGroups")
        items.append({
            "platform": "cantina", "kind": kind, "id": x["id"], "name": x.get("name") or "?",
            "url": x.get("url") or f"https://cantina.xyz/{'competitions' if kind == 'contest' else 'bounties'}/{x['id']}",
            "status": x.get("status"), "reward_usd": _num(x.get("totalRewardPot")), "start": tf.get("start"),
            "end": tf.get("end"), "fee_usd": _num(x.get("submissionFee")), "kyc": x.get("kycRequired"),
            "tags": [(x.get("company") or {}).get("name") or ""],
            "watch": {"status": x.get("status"), "reward": x.get("totalRewardPot"), "end": tf.get("end"),
                      "scope": _hash(scope) if scope is not None else None},
        })
    return items


def cantina(get: Callable[[str], str] = _get) -> List[dict]:
    return (parse_cantina(get("https://cantina.xyz/api/v0/competitions"), "contest")
            + parse_cantina(get("https://cantina.xyz/api/v0/bounties"), "bounty"))


# -- Sherlock --------------------------------------------------------------------------------------------------------
def parse_sherlock(text: str) -> List[dict]:
    data = json.loads(text)
    items = []
    for x in data.get("items", []):
        items.append({
            "platform": "sherlock", "kind": "contest", "id": str(x["id"]), "name": x.get("title") or x.get("short_description") or str(x["id"]),
            "url": f"https://audits.sherlock.xyz/contests/{x['id']}", "status": x.get("status"),
            "reward_usd": _num(x.get("prize_pool") or x.get("rewards")), "start": _ts(x.get("starts_at")),
            "end": _ts(x.get("ends_at")), "fee_usd": None, "kyc": None, "tags": [],
            "watch": {"status": x.get("status"), "reward": x.get("prize_pool"), "end": x.get("ends_at")},
        })
    return items


def sherlock(get: Callable[[str], str] = _get, pages: int = 2) -> List[dict]:
    items: List[dict] = []
    for page in range(1, pages + 1):
        items += parse_sherlock(get(f"https://mainnet-contest.sherlock.xyz/contests?page={page}"))
    return items


# -- Immunefi (programs embedded in the page's React Server Components payload) ---------------------------------------
def _rsc_text(html: str) -> str:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html, re.S)
    return json.loads('"' + "".join(chunks).replace("\n", "\\n") + '"') if chunks else ""


def parse_immunefi(html: str, kind: str) -> List[dict]:
    s = _rsc_text(html)
    dec = json.JSONDecoder()
    items, seen = [], set()
    for m in re.finditer(r'\{"contentfulId":', s):
        try:
            x, _ = dec.raw_decode(s, m.start())
        except ValueError:
            continue
        slug = x.get("slug")
        if not slug or slug in seen:
            continue
        seen.add(slug)
        tags = x.get("tags") or {}
        status = "paused" if x.get("pausedAt") else "invite_only" if x.get("inviteOnly") else "live"
        items.append({
            "platform": "immunefi", "kind": kind, "id": slug, "name": x.get("project") or slug,
            "url": "https://immunefi.com" + (x.get("url") or f"/bug-bounty/{slug}/"), "status": status,
            "reward_usd": _num(x.get("maxBounty")), "start": x.get("launchDate"), "end": x.get("endDate"),
            "fee_usd": _num(x.get("payToSubmitFeeUsdc")) if x.get("isPayToSubmit") else 0.0, "kyc": x.get("kyc"),
            "tags": sorted(set((tags.get("language") or []) + (tags.get("ecosystem") or []) + (tags.get("programType") or []))),
            "watch": {"status": status, "reward": x.get("maxBounty"), "updated": x.get("updatedDate")},
        })
    return items


def immunefi(get: Callable[[str], str] = _get) -> List[dict]:
    return (parse_immunefi(get("https://immunefi.com/audit-competition/"), "contest")
            + parse_immunefi(get("https://immunefi.com/bug-bounty/"), "bounty"))


# -- HackenProof audit programs (server-rendered cards) ---------------------------------------------------------------
_HP_CARD = re.compile(r'href="/audit-programs/([a-z0-9-]+)"[^>]*>.*?<h3[^>]*>(?:<!--\[-->)?([^<]+)', re.S)


def parse_hackenproof(html: str) -> List[dict]:
    items = []
    starts = [m for m in _HP_CARD.finditer(html)]
    for i, m in enumerate(starts):
        slug, title = m.group(1), _html.unescape(m.group(2).strip())
        card = html[max(0, m.start() - 600): starts[i + 1].start() if i + 1 < len(starts) else m.end() + 4000]
        text = re.sub(r"<[^>]+>", " ", card)
        text = re.sub(r"\s+", " ", text)
        field = lambda label: (re.search(label + r":\s*([^:]+?)\s{1}(?=[A-Z][a-z]+ ?[a-z]*:|$)", text) or [None, None])[1]
        status = "live" if " Live " in text[:400] else ("upcoming" if "Upcoming" in text[:400] else "other")
        reward = re.search(r"Up to:\s*\$([\d,]+)", text)
        subs = re.search(r"Submissions:\s*([\d,]+)", text)
        items.append({
            "platform": "hackenproof", "kind": "contest", "id": slug, "name": title,
            "url": f"https://hackenproof.com/audit-programs/{slug}", "status": status,
            "reward_usd": _num(reward.group(1).replace(",", "")) if reward else None,
            "start": field("Start date"), "end": field("End date"), "fee_usd": None, "kyc": None,
            "tags": [f"submissions {subs.group(1)}"] if subs else [],
            "watch": {"status": status, "reward": reward.group(1) if reward else None, "end": field("End date")},
        })
    return items


def hackenproof(get: Callable[[str], str] = _get) -> List[dict]:
    return parse_hackenproof(get("https://hackenproof.com/audit-programs"))


SOURCES: Dict[str, Callable[..., List[dict]]] = {
    "cantina": cantina, "sherlock": sherlock, "immunefi": immunefi, "hackenproof": hackenproof,
}
