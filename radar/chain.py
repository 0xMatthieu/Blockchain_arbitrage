"""Minimal JSON-RPC client and chain constants for the radar (read-only: no keys, no transactions).

The chain comes from RADAR_CHAIN (default base); its settings live in radar/chains.py."""

from __future__ import annotations

import logging
import os
import time
from typing import Any, List, Optional, Sequence, Tuple

import requests
from eth_utils import keccak

logger = logging.getLogger(__name__)

from radar import chains

CHAIN_NAME = os.getenv("RADAR_CHAIN", "base")
CHAIN = chains.get(CHAIN_NAME)
# Public endpoints that serve unfiltered eth_getLogs (see radar/chains.py). On Base, 1rpc caps a log query at
# 50 blocks and drpc's free plan refuses JSON-RPC batches above 3 calls.
DEFAULT_RPCS = CHAIN["rpcs"]
BATCH_SIZE = int(os.getenv("RADAR_BATCH_SIZE", CHAIN["batch"]))


def topic(signature: str) -> str:
    return "0x" + keccak(text=signature).hex()


def selector(signature: str) -> str:
    return keccak(text=signature)[:4].hex()


# --- events -------------------------------------------------------------------------------------
SYNC_V2 = topic("Sync(uint112,uint112)")                       # Uniswap V2 and forks
SYNC_SOLIDLY = topic("Sync(uint256,uint256)")                  # Aerodrome / Velodrome style pools
SWAP_V3 = topic("Swap(address,address,int256,int256,uint160,uint128,int24)")  # Uniswap V3, Slipstream, Sushi V3
SWAP_PCS3 = topic("Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)")  # Pancake V3
SWAP_V4 = topic("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)")
INIT_V4 = topic("Initialize(bytes32,address,address,uint24,int24,address,uint160,int24)")
PAIR_CREATED = topic("PairCreated(address,address,address,uint256)")
POOL_CREATED_V3 = topic("PoolCreated(address,address,uint24,int24,address)")
POOL_CREATED_SOLIDLY = topic("PoolCreated(address,address,bool,address,uint256)")
POOL_CREATED_CL = topic("PoolCreated(address,address,int24,address)")

# Liquidity changes in concentrated pools (V3 forks share Mint/Burn; V4 has one event for both).
MINT_V3 = topic("Mint(address,address,int24,int24,uint128,uint256,uint256)")
BURN_V3 = topic("Burn(address,int24,int24,uint128,uint256,uint256)")
MODIFY_V4 = topic("ModifyLiquidity(bytes32,address,int24,int24,int256,bytes32)")

PRICE_TOPICS = {SYNC_V2: "v2", SYNC_SOLIDLY: "sol", SWAP_V3: "v3", SWAP_PCS3: "pcs3", SWAP_V4: "v4"}
CREATE_TOPICS = {PAIR_CREATED: "v2", POOL_CREATED_V3: "v3", POOL_CREATED_SOLIDLY: "sol", POOL_CREATED_CL: "v3", INIT_V4: "v4"}
LIQUIDITY_TOPICS = {MINT_V3: "mint", BURN_V3: "burn", MODIFY_V4: "v4"}
ALL_TOPICS = list(PRICE_TOPICS) + list(CREATE_TOPICS) + list(LIQUIDITY_TOPICS)

# Public contracts anyone can route through. A cyclic trade sent through one of them is still an arbitrage,
# but not by a dedicated bot contract; the report separates them. Canonical deployments, lower case.
PUBLIC_CONTRACTS = {
    "0x5ff137d4b0fdcd49dca30c7cf57e578a026d2789": "ERC-4337 EntryPoint v0.6",
    "0x0000000071727de22e5e9d8baf0edac6f37da032": "ERC-4337 EntryPoint v0.7",
    "0x4337084d9e255ff0702461cf8895ce9e3b5ff108": "ERC-4337 EntryPoint v0.8",
    "0x111111125421ca6dc452d289314280a0f8842a65": "1inch v6",
    "0x1111111254eeb25477b68fb85ed929f73a960582": "1inch v5",
    "0x6131b5fae19ea4f9d964eac0408e4408b66337b5": "KyberSwap",
    "0x19ceead7105607cd444f5ad10dd51356436095a1": "Odos v2",
    "0x6a000f20005980200259b80c5102003040001068": "ParaSwap v6",
    "0xdef1c0ded9bec7f1a1670819833240f027b25eff": "0x Exchange Proxy",
}  # same address on every chain they are deployed on (CREATE2); chain-specific routers come from radar/chains.py

# --- chain addresses ----------------------------------------------------------------------------
V4_POOL_MANAGER = CHAIN["v4_pool_manager"]
V4_POSITION_MANAGERS = CHAIN["v4_position_managers"]  # poolKeys(bytes25) resolves most V4 pool ids
NATIVE = "0x0000000000000000000000000000000000000000"
WETH = CHAIN["wnative"]   # wrapped native: V4's native currency (0x0) counts as this token
QUOTE = CHAIN["quote"]    # volatile quote token used to price tokens with no USD pool
USDC = CHAIN["usd"]       # reference USD stablecoin
STABLES = set(CHAIN["stables"])
PUBLIC_CONTRACTS.update(CHAIN["routers"])

# --- call selectors -----------------------------------------------------------------------------
SEL = {name: selector(sig) for name, sig in {
    "token0": "token0()", "token1": "token1()", "fee": "fee()", "stable": "stable()", "factory": "factory()",
    "getReserves": "getReserves()", "getAmountOut": "getAmountOut(uint256,address)", "slot0": "slot0()", "liquidity": "liquidity()",
    "decimals": "decimals()", "symbol": "symbol()", "getFee": "getFee(address,bool)",
    "poolKeys": "poolKeys(bytes25)", "tickSpacing": "tickSpacing()",
    "globalState": "globalState()",  # Algebra pools (Camelot, Kittenswap...): price, tick, fee instead of slot0/fee
}.items()}


class Rpc:
    """JSON-RPC over HTTP with batching and polite retries."""

    def __init__(self, url: Optional[str] = None, timeout: float = 30.0) -> None:
        """`url`, or RADAR_RPC_URL, may list several endpoints separated by commas: a rate-limited or failing
        endpoint hands over to the next one at once, and the client only waits when all of them refuse."""
        urls = url or os.getenv("RADAR_RPC_URL") or ",".join(DEFAULT_RPCS)
        self.urls = [u.strip() for u in urls.split(",") if u.strip()]
        if not self.urls or not all(u.startswith(("http://", "https://")) for u in self.urls):
            raise ValueError("RADAR_RPC_URL must be one or more http(s) URLs, comma-separated")
        self._current = 0
        self.session = requests.Session()
        self.timeout = timeout
        self._id = 0

    @property
    def url(self) -> str:
        return self.urls[self._current]

    @property
    def host(self) -> str:
        """Endpoint host for logs and status, without credentials (user:password@ or API keys in the path)."""
        return self.url.split("/")[2].split("@")[-1]

    def _rotate(self, reason: str) -> None:
        if len(self.urls) > 1:
            self._current = (self._current + 1) % len(self.urls)
            logger.debug("%s: switching to %s", reason, self.host)

    def _post(self, payload: Any) -> Any:
        delay = 2.0
        for attempt in range(8):
            for _ in range(len(self.urls)):
                try:
                    r = self.session.post(self.url, json=payload, timeout=self.timeout)
                    out = r.json() if r.status_code < 500 else None
                except (requests.RequestException, ValueError) as exc:
                    self._rotate(f"error {str(exc)[:80]}")
                    continue
                limited = r.status_code == 429 or (
                    isinstance(out, dict) and "limit" in str(out.get("error", "")).lower())
                if limited or r.status_code >= 500:
                    self._rotate(f"http {r.status_code}")
                    continue
                if r.status_code >= 400:  # refused (e.g. a free-plan restriction): try the next endpoint
                    logger.warning("%s refused (%d): %s", self.host, r.status_code, r.text[:160])
                    self._rotate("refused")
                    continue
                return out
            logger.warning("all %d endpoints busy or failing, waiting %.0fs", len(self.urls), delay)
            time.sleep(delay)
            delay = min(delay * 2, 60)
        raise RuntimeError("no RPC endpoint answered")

    def call(self, method: str, params: Sequence[Any]) -> Any:
        self._id += 1
        out = self._post({"jsonrpc": "2.0", "id": self._id, "method": method, "params": list(params)})
        if "error" in out:
            raise RuntimeError(f"{method}: {out['error']}")
        return out["result"]

    def batch(self, calls: List[Tuple[str, Sequence[Any]]], chunk: int = BATCH_SIZE) -> List[Any]:
        """Results in order; None where a call failed (reverts are normal for odd contracts)."""
        results: List[Any] = []
        for i in range(0, len(calls), chunk):
            part = calls[i:i + chunk]
            base = self._id
            self._id += len(part)
            payload = [{"jsonrpc": "2.0", "id": base + j, "method": m, "params": list(p)} for j, (m, p) in enumerate(part)]
            out = self._post(payload)
            if isinstance(out, dict):  # whole batch refused
                logger.warning("batch refused: %s", str(out.get("error"))[:200])
                results.extend([None] * len(part))
                continue
            by_id = {o.get("id"): o for o in out}
            results.extend((by_id.get(base + j) or {}).get("result") for j in range(len(part)))
        return results

    def eth_call(self, to: str, data: str) -> Tuple[str, Sequence[Any]]:
        return ("eth_call", [{"to": to, "data": data}, "latest"])

    def block_number(self) -> int:
        return int(self.call("eth_blockNumber", []), 16)

    def logs(self, from_block: int, to_block: int) -> List[dict]:
        return self.call("eth_getLogs", [{"fromBlock": hex(from_block), "toBlock": hex(to_block), "topics": [ALL_TOPICS]}])
