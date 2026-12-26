"""Watch the Zama bounty scope on Ethereum for new code. Read-only: eth_call / eth_getStorageAt / Sourcify.

    python -m zamawatch.watch            # one pass (run from a timer)
    python -m zamawatch.watch --report   # current state and recent events

What it tracks, and why (new code is where new bugs are):
  - implementation of every in-scope proxy (8 host contracts, registry, every registered wrapper);
  - the wrapper registry's (underlying, wrapper) pairs: new / revoked;
  - implementation of every upgradeable underlying token.
For every new underlying or underlying upgrade it scans the verified source for low-level calls whose target the
caller might choose. A standard (hooked) wrapper only checks msg.sender == underlying in onTransferReceived, so an
underlying that can be made to call an arbitrary target lets anyone mint unbacked confidential tokens
(Zama moved such a token, nOPAL, to ConfidentialHooklessWrapper). Hits are leads for a human, not findings.

The first pass records a baseline without events. Output: logs/zamawatch.sqlite, logs/zamawatch_events.jsonl,
verified sources of new implementations in logs/zamawatch_src/<address>/ for diffing.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import requests

logger = logging.getLogger("zamawatch")

DB_PATH = Path("logs") / "zamawatch.sqlite"
EVENTS_PATH = Path("logs") / "zamawatch_events.jsonl"
SRC_DIR = Path("logs") / "zamawatch_src"
RPCS = [u for u in os.environ.get("ZW_RPCS", "https://ethereum-rpc.publicnode.com,https://eth.drpc.org").split(",") if u]
SOURCIFY = "https://sourcify.dev/server/v2/contract/1/{}?fields=sources"
ERC1967_IMPL = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
ZERO = "0x" + "0" * 40

HOST = {
    "ACL": "0xcA2E8f1F656CD25C01F05d0b243Ab1ecd4a8ffb6",
    "KMSVerifier": "0x77627828a55156b04Ac0DC0eb30467f1a552BB03",
    "InputVerifier": "0xCe0FC2e05CFff1B719EFF7169f7D80Af770c8EA2",
    "FHEVMExecutor": "0xD82385dADa1ae3E969447f20A3164F6213100e75",
    "KMSGeneration": "0xf102cC9A9D2174630c394f5b7B7D63104E348daa",
    "HCULimit": "0x3b4da65e45Fda2CAa0285A735ab4361a44F171E2",
    "ProtocolConfig": "0xD8236B57394f90726b26aB25D38CeAC776E1a7C4",
    "WrappersRegistry": "0xeb5015fF021DB115aCe010f23F55C2591059bBA0",
}
PAUSER_SET = "0xbBfE1680b4a63ED05f7F80CE330BED7C992A586C"  # immutable: watch its code hash instead
REGISTRY = HOST["WrappersRegistry"]
HOOKLESS_IMPLS = {"0x84b425c6a3089c5f47b62c85f2ecdc48de1751b8"}  # ConfidentialHooklessWrapper v3.1.0
SEL_PAIRS = "0xf63a0980"  # getTokenConfidentialTokenPairs(); checked against keccak in tests
SEL_BALANCE = "0x70a08231"
SEL_SYMBOL = "0x95d89b41"

# Low-level calls and batch entry points worth a look in an underlying token's own (non-library) code.
CALL_PATTERNS = [
    (r"\.call\s*(\{[^}]*\})?\s*\(", "low-level call"),
    (r"\bfunctionCall(WithValue)?\s*\(", "Address.functionCall"),
    (r"\bdelegatecall\b|functionDelegateCall", "delegatecall"),
    (r"function\s+(multicall|execute|exec|executeBatch|batch|batchCall|aggregate\d*|forward|manage|call|"
     r"callContract|arbitraryCall)\s*\(", "batch/execute entry"),
]
LIB_PATH = re.compile(r"(^|/)(@openzeppelin|openzeppelin-contracts|node_modules|lib/forge-std|solady|solmate)(/|$)", re.I)
# Vendored copies of well-known libraries and interface files hold no reachable entry points of their own.
LIB_FILE = re.compile(r"(^|/)(Address|SafeERC20|SafeERC20Lib|SafeTransferLib|TransferHelper|StorageSlot|ERC1967Utils|"
                      r"ERC1967Proxy|Proxy|UUPSUpgradeable|Initializable)\.sol$|(^|/)I[A-Z]\w*\.sol$")
SAFE_LINE = re.compile(r"address\(this\)\.delegatecall|address\(this\)\.call|onlyOwner|onlyRole|onlyGovernance|"
                       r"_requireSenderIsRole|recoverEther|withdrawEther|value:\s*\w+\s*\}\s*\(\s*\"\"\s*\)|"
                       r"delegatecall\(\s*gas\(?\)?\s*,\s*(_?implementation|impl|facet|_facet|logic)\b|"
                       # fixed ERC-20 selector: cannot reach onTransferReceived
                       r"\.call\(\s*abi\.encode(Call|WithSelector)\(\s*I?ERC20(Upgradeable)?\.(transfer|transferFrom|approve)\b")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def addr(word_hex: str) -> str:
    """Last 20 bytes of a 32-byte hex word, lower-case 0x address."""
    h = word_hex[2:] if word_hex.startswith("0x") else word_hex
    return "0x" + h[-40:].lower()


def decode_pairs(ret: str) -> List[Tuple[str, str, bool]]:
    """ABI-decode (address,address,bool)[] returned by getTokenConfidentialTokenPairs()."""
    h = ret[2:] if ret.startswith("0x") else ret
    words = [h[i:i + 64] for i in range(0, len(h), 64)]
    if len(words) < 2:
        return []
    off = int(words[0], 16) // 32
    n = int(words[off], 16)
    out = []
    for k in range(n):
        base = off + 1 + 3 * k
        out.append((addr(words[base]), addr(words[base + 1]), int(words[base + 2], 16) != 0))
    return out


def scan_sources(sources: Dict[str, str]) -> List[dict]:
    """Return call-site leads in first-party files: [{file, line, kind, text, likely_safe}]."""
    hits = []
    for path, content in sources.items():
        if LIB_PATH.search(path) or LIB_FILE.search(path):
            continue
        lines = content.splitlines()
        for i, line in enumerate(lines):
            s = line.strip()
            if s.startswith(("//", "*", "/*")):
                continue
            for pat, kind in CALL_PATTERNS:
                if re.search(pat, line):
                    start = i if kind == "batch/execute entry" else _enclosing_function(lines, i)
                    sig = _signature(lines, start)
                    if re.search(r"\b(view|pure)\b", sig) or sig.rstrip().endswith(";"):
                        break  # view/pure cannot make a state-changing call; ";" = declaration without a body
                    body = " ".join(lines[i:i + 4]) if kind == "batch/execute entry" else line
                    hits.append({"file": path, "line": i + 1, "kind": kind, "text": s[:160],
                                 "likely_safe": bool(SAFE_LINE.search(sig + " " + body))})
                    break
    return hits


def _enclosing_function(lines: List[str], i: int) -> int:
    """Index of the nearest preceding line that starts a function (or fallback/receive), within 60 lines."""
    for j in range(i, max(-1, i - 60), -1):
        if re.search(r"^\s*(function\s|fallback\s*\(|receive\s*\()", lines[j]):
            return j
    return i


def _signature(lines: List[str], start: int) -> str:
    """Function header from `start` up to its opening brace (modifiers live here)."""
    out = []
    for j in range(start, min(len(lines), start + 10)):
        head = lines[j].split("{", 1)[0]
        if "{" not in lines[j] and ";" in head:
            out.append(head.split(";", 1)[0] + ";")
            break
        out.append(head)
        if "{" in lines[j]:
            break
    return " ".join(out)


class Chain:
    """Minimal JSON-RPC client with fallback across public endpoints."""

    def __init__(self, rpcs: Iterable[str] = RPCS, timeout: float = 20.0) -> None:
        self.rpcs = list(rpcs)
        self.timeout = timeout
        self.session = requests.Session()

    def rpc(self, method: str, params: list):
        last = None
        for url in self.rpcs:
            try:
                r = self.session.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                      timeout=self.timeout)
                r.raise_for_status()
                j = r.json()
                if "error" in j:
                    raise RuntimeError(str(j["error"])[:200])
                return j["result"]
            except Exception as exc:  # try the next endpoint
                last = exc
        raise RuntimeError(f"{method} failed on all RPCs: {last}")

    def impl(self, a: str) -> str:
        return addr(self.rpc("eth_getStorageAt", [a, ERC1967_IMPL, "latest"]))

    def call(self, a: str, data: str) -> str:
        return self.rpc("eth_call", [{"to": a, "data": data}, "latest"])

    def code_hash(self, a: str) -> str:
        import hashlib
        code = self.rpc("eth_getCode", [a, "latest"])
        return hashlib.sha256(bytes.fromhex(code[2:])).hexdigest()[:16]

    def balance_of(self, token: str, holder: str) -> int:
        try:
            return int(self.call(token, SEL_BALANCE + holder[2:].lower().rjust(64, "0")), 16)
        except Exception:
            return -1

    def symbol(self, token: str) -> str:
        try:
            h = self.call(token, SEL_SYMBOL)[2:]
            if len(h) >= 192:
                n = int(h[64:128], 16)
                return bytes.fromhex(h[128:128 + 2 * n]).decode("utf-8", "replace")
            return bytes.fromhex(h[:64]).rstrip(b"\0").decode("utf-8", "replace")
        except Exception:
            return "?"


def fetch_sources(a: str, timeout: float = 30.0) -> Optional[Dict[str, str]]:
    r = requests.get(SOURCIFY.format(a), timeout=timeout)
    if r.status_code != 200:
        return None
    return {p: v.get("content", "") for p, v in (r.json().get("sources") or {}).items()}


SCHEMA = """
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS events (ts TEXT, kind TEXT, subject TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS runs (ts TEXT, ok INTEGER, error TEXT);
"""


class Watch:
    def __init__(self, chain: Optional[Chain] = None, sources_fn: Callable[[str], Optional[Dict[str, str]]] = fetch_sources,
                 db_path: Path = DB_PATH, events_path: Path = EVENTS_PATH, src_dir: Path = SRC_DIR) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path)
        self.db.executescript(SCHEMA)
        self.chain = chain or Chain()
        self.sources_fn = sources_fn
        self.events_path = events_path
        self.src_dir = src_dir
        self.baseline = self.db.execute("SELECT 1 FROM state WHERE key='baseline'").fetchone() is None

    # --- state helpers -------------------------------------------------------------------------------------------
    def get(self, key: str) -> Optional[str]:
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def put(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO state VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                        (key, value, now_iso()))

    def event(self, kind: str, subject: str, detail: dict) -> Optional[dict]:
        if self.baseline:
            return None
        e = {"ts": now_iso(), "kind": kind, "subject": subject, "detail": detail}
        self.db.execute("INSERT INTO events VALUES (?,?,?,?)", (e["ts"], kind, subject, json.dumps(detail, default=str)))
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(e, default=str) + "\n")
        logger.warning("EVENT %s %s %s", kind, subject, json.dumps(detail, default=str)[:300])
        return e

    def save_sources(self, a: str) -> Tuple[bool, Optional[Dict[str, str]]]:
        src = self.sources_fn(a)
        if not src:
            return False, None
        for p, c in src.items():
            f = self.src_dir / a.lower() / p.lstrip("/").replace("..", "_")
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(c, encoding="utf-8")
        return True, src

    # --- checks --------------------------------------------------------------------------------------------------
    def track_impl(self, label: str, proxy: str) -> List[dict]:
        new = self.chain.impl(proxy)
        key = f"impl:{proxy.lower()}"
        old = self.get(key)
        events = []
        if old is not None and old != new:
            verified, _ = self.save_sources(new) if new != ZERO else (False, None)
            e = self.event("upgrade", label, {"proxy": proxy, "old": old, "new": new, "verified": verified,
                                              "diff_dir": str(self.src_dir / new) if verified else None})
            if e:
                events.append(e)
        self.put(key, new)
        return events

    def check_underlying(self, underlying: str, wrapper: str, wrapper_impl: str, reason: str) -> Optional[dict]:
        code_addr = underlying
        u_impl = self.chain.impl(underlying)
        if u_impl != ZERO:
            code_addr = u_impl
        verified, src = self.save_sources(code_addr)
        hits = scan_sources(src) if src else []
        leads = [h for h in hits if not h["likely_safe"]]
        hooked = wrapper_impl.lower() not in HOOKLESS_IMPLS
        detail = {"underlying": underlying, "symbol": self.chain.symbol(underlying), "code": code_addr,
                  "wrapper": wrapper, "wrapper_impl": wrapper_impl, "hooked_wrapper": hooked,
                  "wrapped_raw": self.chain.balance_of(underlying, wrapper), "verified": verified,
                  "leads": leads[:12], "likely_safe_hits": len(hits) - len(leads), "reason": reason}
        if not verified:
            kind = "underlying_unverified"
        elif leads and hooked:
            kind = "underlying_call_lead"
        else:
            kind = "underlying_checked"
        return self.event(kind, f"{detail['symbol']} {underlying}", detail)

    def run_once(self) -> List[dict]:
        events: List[dict] = []
        for label, proxy in HOST.items():
            events += self.track_impl(label, proxy)
        ph = self.chain.code_hash(PAUSER_SET)
        old = self.get("code:pauserset")
        if old is not None and old != ph:
            e = self.event("code_change", "PauserSet", {"address": PAUSER_SET, "old": old, "new": ph})
            if e:
                events.append(e)
        self.put("code:pauserset", ph)

        pairs = decode_pairs(self.chain.call(REGISTRY, SEL_PAIRS))
        if not pairs:
            raise RuntimeError("registry returned no pairs")
        known = json.loads(self.get("pairs") or "{}")
        current = {w: {"underlying": u, "valid": v} for u, w, v in pairs}
        for w, info in current.items():
            u = info["underlying"]
            w_impl_before = self.get(f"impl:{w}")
            events += self.track_impl(f"wrapper {w}", w)
            w_impl = self.get(f"impl:{w}") or ZERO
            if w not in known:
                e = self.event("wrapper_new", w, {"underlying": u, "valid": info["valid"], "wrapper_impl": w_impl,
                                                  "hooked_wrapper": w_impl not in HOOKLESS_IMPLS})
                if e:
                    events.append(e)
                    e2 = self.check_underlying(u, w, w_impl, "new wrapper")
                    if e2:
                        events.append(e2)
            elif known[w]["valid"] != info["valid"]:
                e = self.event("wrapper_validity", w, {"underlying": u, "valid": info["valid"]})
                if e:
                    events.append(e)
            elif w_impl_before and w_impl_before != w_impl:
                e2 = self.check_underlying(u, w, w_impl, "wrapper upgraded")
                if e2:
                    events.append(e2)
            # upgradeable underlying: a new implementation can add an arbitrary-call path
            u_key = f"uimpl:{u}"
            u_impl = self.chain.impl(u)
            u_old = self.get(u_key)
            if u_old is not None and u_old != u_impl:
                e2 = self.check_underlying(u, w, w_impl, f"underlying upgraded {u_old} -> {u_impl}")
                if e2:
                    events.append(e2)
            self.put(u_key, u_impl)
        for w in set(known) - set(current):
            e = self.event("wrapper_gone", w, known[w])
            if e:
                events.append(e)
        self.put("pairs", json.dumps(current, sort_keys=True))
        if self.baseline:
            self.put("baseline", now_iso())
        self.db.commit()
        return events

    def report(self, days: int = 30) -> str:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        lines = [f"== Zama watch: events in the last {days} days =="]
        for ts, kind, subject, detail in self.db.execute(
                "SELECT ts, kind, subject, detail FROM events WHERE ts >= ? ORDER BY ts DESC LIMIT 80", (since,)):
            lines.append(f"  {ts[:16]} {kind:<22} {subject[:50]:<50} {detail[:220]}")
        if len(lines) == 1:
            lines.append("  (none)")
        pairs = json.loads(self.get("pairs") or "{}")
        impls: Dict[str, int] = {}
        for w in pairs:
            i = self.get(f"impl:{w}") or "?"
            impls[i] = impls.get(i, 0) + 1
        lines.append(f"\n== State == {len(pairs)} wrappers; wrapper impls: " +
                     ", ".join(f"{i[:10]}x{n}" for i, n in sorted(impls.items(), key=lambda x: -x[1])))
        for label, proxy in HOST.items():
            lines.append(f"  {label:<17} {proxy}  impl {self.get('impl:' + proxy.lower())}")
        runs = self.db.execute("SELECT max(ts), sum(ok), count(*) FROM runs").fetchone()
        last_err = self.db.execute("SELECT ts, error FROM runs WHERE ok=0 ORDER BY ts DESC LIMIT 1").fetchone()
        lines.append(f"\n== Runs == last {runs[0]}  {runs[1]}/{runs[2]} ok" +
                     (f"  | last error {last_err[0][:16]}: {last_err[1][:120]}" if last_err else ""))
        return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--days", type=int, default=30)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    w = Watch()
    if args.report:
        print(w.report(args.days))
        return
    try:
        events = w.run_once()
        w.db.execute("INSERT INTO runs VALUES (?,?,?)", (now_iso(), 1, None))
        logger.info("pass done: %d events%s", len(events), " (baseline)" if w.baseline else "")
    except Exception as exc:
        w.db.rollback()
        w.db.execute("INSERT INTO runs VALUES (?,?,?)", (now_iso(), 0, str(exc)[:300]))
        logger.error("pass failed: %s", exc)
    w.db.commit()


if __name__ == "__main__":
    main()
