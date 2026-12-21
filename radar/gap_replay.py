"""Check radar gaps against real swaps on a local fork (Foundry), not the radar's price model.

For each gap exported by radar.gap_export, radar/replay/test/GapReplay.t.sol forks Base at the block the gap was
seen and 1, 5 and 25 blocks later (0.2, 1 and 5 s), swaps token A -> buy pool -> token B -> sell pool -> token A
with the best input size it can find, and reports the profit. Nothing is sent to the chain: forks are local and
only read state from the RPC.

    python -m radar.gap_replay gaps.json [--limit 50] [--workers 3]

Needs forge (Foundry) and archive state on the RPC: public Base endpoints serve at least a week back.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

ROOT = Path(__file__).resolve().parent / "replay"
RESULTS = ROOT / "results"
OUT_CSV = Path("logs") / "gap_replay.csv"
RPCS = ["https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.drpc.org"]
WETH = "0x4200000000000000000000000000000000000006"
STABLES = {"0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca",
           "0x50c5725949a6f0c72e6c4a641f24049a917db0cb"}
ETH_USD_FEED = "0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70"   # Chainlink ETH / USD on Base, 8 decimals
OFFSETS = (0, 1, 5, 25)
KIND = {"v2": 0, "sol": 0, "v3": 1, "pcs3": 1, "v4": 2}
ZERO = "0x" + "0" * 40


def forge_bin() -> str:
    return shutil.which("forge") or str(Path.home() / ".foundry" / "bin" / ("forge.exe" if os.name == "nt" else "forge"))


def pool_env(prefix: str, p: dict) -> Dict[str, str]:
    fee = p.get("fee")
    raw_fee = 0x800000 if p["kind"] == "v4" and (fee is None or not p.get("fee_known")) else round((fee or 0) * 1e6)
    return {f"{prefix}_KIND": str(KIND[p["kind"]]), f"{prefix}_ADDR": "0x" + p["addr"][2:].rjust(64, "0"),
            f"{prefix}_T0": p["token0"], f"{prefix}_T1": p["token1"], f"{prefix}_FEE": str(raw_fee),
            f"{prefix}_SPACING": str(p.get("spacing") or 0), f"{prefix}_HOOKS": p.get("hooks") or ZERO}


def replayable(g: dict) -> Optional[str]:
    for side in ("buy", "sell"):
        p = g[side]
        if not p or p.get("kind") not in KIND:
            return f"{side} pool unknown"
        if p.get("stable"):
            return f"{side} pool stable-curve"
    return None


def start_is_a(g: dict) -> bool:
    """Run the cycle from the token with a known USD price: a stablecoin, else WETH, else token A."""
    for known in (lambda t: t in STABLES, lambda t: t == WETH):
        if known(g["token_a"]):
            return True
        if known(g["token_b"]):
            return False
    return True


def start_sizes(g: dict, eth: Optional[float]) -> Tuple[int, int]:
    """First trial (~$1) and smallest size at which the search may stop early (~$100), raw start-token units."""
    s = "a" if start_is_a(g) else "b"
    dec = g[s].get("decimals") or 18
    token = g["token_" + s]
    usd = 1.0 if token in STABLES else eth if token == WETH else None
    if not usd:  # unknown price: begin at a millionth of a token, allow 30 doublings before stopping
        x0 = max(10 ** dec // 10 ** 6, 1)
        return x0, x0 * 2 ** 30
    x0 = max(int(10 ** dec / usd), 1)
    return x0, x0 * 100


def workdir(i: int) -> Path:
    """One copy of the Foundry project per worker: parallel forge runs in one folder trip over its cache."""
    d = RESULTS / f"w{i}"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    for name in ("foundry.toml", "test", "out", "cache"):
        src = ROOT / name
        (shutil.copytree if src.is_dir() else shutil.copy)(src, d / name)
    (d / "results").mkdir()
    return d


def run_one(g: dict, rpc: str, root: Path = ROOT, eth: Optional[float] = None, timeout: int = 900) -> List[dict]:
    out = root / "results" / f"gap_{g['id']}.csv"
    out.unlink(missing_ok=True)
    x0, xstop = start_sizes(g, eth)
    env = dict(os.environ, RPC_URL=rpc, OUT=f"results/{out.name}", TOKEN_A=g["token_a"], TOKEN_B=g["token_b"],
               BLOCK=str(g["open_block"]), X0=str(x0), XSTOP=str(xstop), START_IS_A="1" if start_is_a(g) else "0", **pool_env("BUY", g["buy"]), **pool_env("SELL", g["sell"]))
    t = time.time()
    for attempt, url in enumerate((rpc, *[u for u in RPCS if u != rpc][:1])):  # one retry on another endpoint
        env["RPC_URL"] = url
        proc = subprocess.run([forge_bin(), "test", "--offline", "--match-test", "testReplay"], cwd=root, env=env,
                              capture_output=True, text=True, timeout=timeout)
        if out.exists():
            break
    rows = []
    if out.exists():
        for line in out.read_text().splitlines():
            off, block, status, profit, inp, gas, probe_in, probe_mid, basefee = line.split(",")
            rows.append({"offset": int(off), "block": int(block), "status": status, "profit_raw": int(profit),
                         "input_raw": int(inp), "gas": int(gas), "probe_in": int(probe_in), "probe_mid": int(probe_mid),
                         "basefee": int(basefee)})
    if not rows:
        err = (proc.stdout + proc.stderr).strip().splitlines()
        tail = [l for l in err if "Error" in l or "error" in l or "FAIL" in l] or err
        rows = [{"offset": 0, "status": "forge_error: " + (tail[-1][:120] if tail else f"exit {proc.returncode}, no output")}]
    for r in rows:
        r["seconds"] = round(time.time() - t, 1)
    return rows


def eth_usd(block: int, rpc: str) -> Optional[float]:
    data = "0xfeaf968c"  # latestRoundData()
    try:
        r = requests.post(rpc, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                     "params": [{"to": ETH_USD_FEED, "data": data}, hex(block)]}, timeout=20).json()
        return int(r["result"][2 + 64:2 + 128], 16) / 1e8
    except (KeyError, ValueError, TypeError, requests.RequestException):
        return None


def usd_per_start(g: dict, r: dict, eth: Optional[float]) -> Tuple[Optional[float], bool]:
    """USD value of one whole start token, and whether it is approximate (from the replay's own swap rate)."""
    s, o = ("a", "b") if start_is_a(g) else ("b", "a")
    st, ot = g["token_" + s], g["token_" + o]
    if st in STABLES:
        return 1.0, False
    if st == WETH:
        return eth, False
    ds, do = g[s].get("decimals"), g[o].get("decimals")
    if not r.get("probe_in") or not r.get("probe_mid") or ds is None or do is None:
        return None, True
    rate = (r["probe_mid"] / 10 ** do) / (r["probe_in"] / 10 ** ds)   # at the best size, after the first pool's fee
    if ot in STABLES:
        return rate, True
    if ot == WETH and eth:
        return rate * eth, True
    return None, True


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("gaps", type=Path)
    ap.add_argument("--limit", type=int, default=0, help="replay at most this many gaps (largest model profit first)")
    ap.add_argument("--random", type=int, default=0, help="plus this many gaps drawn at random from the rest (seed 1)")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--ids", help="comma-separated gap ids only")
    args = ap.parse_args()
    gaps = json.loads(args.gaps.read_text())
    if args.ids:
        keep = {int(i) for i in args.ids.split(",")}
        gaps = [g for g in gaps if g["id"] in keep]
    skipped = [(g, why) for g in gaps if (why := replayable(g))]
    gaps = [g for g in gaps if not replayable(g)]
    gaps.sort(key=lambda g: -(g["bounded_usd"] or 0))
    if args.limit:
        rest = gaps[args.limit:]
        gaps = gaps[:args.limit] + (random.Random(1).sample(rest, min(args.random, len(rest))) if args.random else [])
    RESULTS.mkdir(exist_ok=True)
    OUT_CSV.parent.mkdir(exist_ok=True)
    subprocess.run([forge_bin(), "build", "--offline", "-q"], cwd=ROOT, check=True)
    print(f"replaying {len(gaps)} gaps ({len(skipped)} not replayable), {args.workers} workers", flush=True)

    rows_out = []
    dirs = [workdir(i) for i in range(args.workers)]
    free = list(range(args.workers))
    lock = threading.Lock()

    def job(g: dict):
        with lock:
            w = free.pop()
        try:
            eth = eth_usd(g["open_block"], RPCS[w % len(RPCS)])
            return eth, run_one(g, RPCS[w % len(RPCS)], dirs[w], eth)
        finally:
            with lock:
                free.append(w)

    with ThreadPoolExecutor(args.workers) as ex:
        futs = {ex.submit(job, g): g for g in gaps}
        for n, (fut, g) in enumerate(futs.items(), 1):
            try:
                eth, rows = fut.result()
            except subprocess.TimeoutExpired:
                eth, rows = None, [{"offset": 0, "status": "timeout"}]
            for r in rows:
                px, approx = usd_per_start(g, r, eth) if r["status"] == "ok" else (None, True)
                da = g["a" if start_is_a(g) else "b"].get("decimals")
                profit = r["profit_raw"] / 10 ** da * px if px is not None and da is not None else None
                gas_usd = r["gas"] * r["basefee"] / 1e18 * eth if r.get("gas") and eth else None
                rows_out.append({"id": g["id"], "pair": f"{g['a'].get('symbol')}/{g['b'].get('symbol')}",
                                 "kinds": f"{g['buy']['kind']}>{g['sell']['kind']}", "outcome": g["outcome"],
                                 "blocks_open": (g["close_block"] or 0) - g["open_block"], "model_bounded_usd": g["bounded_usd"],
                                 "offset": r.get("offset"), "status": r["status"], "usd_approx": int(approx),
                                 "profit_usd": None if profit is None else round(profit, 4),
                                 "input_usd": None if px is None or da is None else round(r["input_raw"] / 10 ** da * px, 2),
                                 "gas": r.get("gas"), "gas_usd": None if gas_usd is None else round(gas_usd, 5),
                                 "seconds": r.get("seconds")})
            first = rows[0]
            print(f"[{n}/{len(gaps)}] gap {g['id']} {g['a'].get('symbol')}/{g['b'].get('symbol')} model ${g['bounded_usd']:.2f}"
                  f" -> " + " | ".join(f"+{x['offset']}:{x['status'] if x['status'] != 'ok' else x['profit_usd']}"
                                     for x in rows_out if x["id"] == g["id"]) + f" ({first.get('seconds')} s)", flush=True)
    with OUT_CSV.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows_out[0]))
        w.writeheader()
        w.writerows(rows_out)
    summarize(rows_out)
    print(f"rows in {OUT_CSV}")


def summarize(rows: List[dict]) -> None:
    by_gap: Dict[int, Dict[int, dict]] = {}
    for r in rows:
        by_gap.setdefault(r["id"], {})[r["offset"]] = r
    print(f"\n{len(by_gap)} gaps | model (bounded) total ${sum(next(iter(v.values()))['model_bounded_usd'] for v in by_gap.values()):,.2f}")
    for off in OFFSETS:
        rs = [v[off] for v in by_gap.values() if off in v]
        ok = [r for r in rs if r["status"] == "ok" and r["profit_usd"] is not None]
        net = [r["profit_usd"] - (r["gas_usd"] or 0) for r in ok]
        print(f"  +{off:>2} blocks: {len(ok)}/{len(rs)} replayed, {sum(1 for x in net if x > 0)} profitable after gas,"
              f" real profit ${sum(x for x in net if x > 0):,.2f}")
    fails = {}
    for r in rows:
        if r["status"] != "ok":
            fails[r["status"][:40]] = fails.get(r["status"][:40], 0) + 1
    if fails:
        print("  not replayed:", fails)


if __name__ == "__main__":
    sys.exit(main())
