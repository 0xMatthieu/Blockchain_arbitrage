"""Minimal read-only client for the Bittensor chain (Subtensor): raw storage reads over HTTP JSON-RPC.

No wallet, no signing, no extrinsics. Storage layouts follow pallets/subtensor and pallets/swap
of the subtensor repository (checked against runtime 502).
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

import xxhash

RPC_URL = os.getenv("TAO_RPC_URL", "https://entrypoint-finney.opentensor.ai")
PAUSE_S = float(os.getenv("TAO_RPC_PAUSE", "0.5"))  # the public nodes answer 429 above ~60s quotas
RAO = 10**9
BLOCKS_PER_DAY = 7200
DEFAULT_SWAP_FEE = 33 / 65535
SUBTENSOR = "SubtensorModule"
DEFAULT_SUBNET_LIMIT = 128
DEFAULT_MINER_SHARE = 0.41
MAX_NETUID = 200
KEYS_PER_QUERY = 900


class RpcError(RuntimeError):
    pass


def rpc(method: str, params: List[Any], tries: int = 6) -> Any:
    body = json.dumps({"id": 1, "jsonrpc": "2.0", "method": method, "params": params}).encode()
    request = urllib.request.Request(RPC_URL, body, {"Content-Type": "application/json", "User-Agent": "python"})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(request, timeout=60) as resp:
                payload = json.load(resp)
            break
        except urllib.error.HTTPError as exc:
            if attempt == tries - 1:
                raise
            time.sleep(float(exc.headers.get("Retry-After") or 15 * (attempt + 1)))
        except (urllib.error.URLError, TimeoutError, ValueError, ConnectionError):
            if attempt == tries - 1:
                raise
            time.sleep(3 * (attempt + 1))
    time.sleep(PAUSE_S)
    if "error" in payload:
        raise RpcError(f"{method}: {payload['error']}")
    return payload["result"]


def _twox(data: bytes, rounds: int) -> bytes:
    return b"".join(xxhash.xxh64(data, seed=i).intdigest().to_bytes(8, "little") for i in range(rounds))


def storage_key(pallet: str, item: str, map_key: Optional[bytes] = None, hasher: str = "identity") -> str:
    key = _twox(pallet.encode(), 2) + _twox(item.encode(), 2)
    if map_key is not None:
        if hasher == "identity":
            key += map_key
        elif hasher == "twox64concat":
            key += _twox(map_key, 1) + map_key
        elif hasher == "blake2_128concat":
            key += hashlib.blake2b(map_key, digest_size=16).digest() + map_key
        else:
            raise ValueError(hasher)
    return "0x" + key.hex()


def u16(value: int) -> bytes:
    return value.to_bytes(2, "little")


def le_int(raw: Optional[str], default: int = 0) -> int:
    return int.from_bytes(bytes.fromhex(raw[2:]), "little") if raw else default


def decode_uint_vec(raw: Optional[str], width: int) -> List[int]:
    """SCALE Vec<uN>: compact length prefix, then fixed-width little-endian items."""
    if not raw:
        return []
    data = bytes.fromhex(raw[2:])
    start = {0: 1, 1: 2, 2: 4}[data[0] & 3]
    return [int.from_bytes(data[i:i + width], "little") for i in range(start, len(data) - width + 1, width)]


def query(keys: Iterable[str], block_hash: str) -> Dict[str, str]:
    keys = list(keys)
    out: Dict[str, str] = {}
    for i in range(0, len(keys), KEYS_PER_QUERY):
        result = rpc("state_queryStorageAt", [keys[i:i + KEYS_PER_QUERY], block_hash])
        out.update({k: v for k, v in result[0]["changes"] if v is not None})
    return out


def finalized_head() -> Tuple[int, str]:
    block_hash = rpc("chain_getFinalizedHead", [])
    return int(rpc("chain_getHeader", [block_hash])["number"], 16), block_hash


def spec_version() -> int:
    return rpc("state_getRuntimeVersion", [])["specVersion"]


@dataclass(frozen=True)
class Pool:
    netuid: int
    tao: float          # SubnetTAO: the pot that is shared out on deregistration
    alpha_in: float     # pool side
    alpha_out: float    # held by stakers
    alpha_protocol: float
    quote_weight: float  # weight of TAO in the weighted pool, ~0.5
    ema: float          # slow EMA price: drives emission share and pruning order
    registered_at: int
    chain_buy: float    # TAO the chain market-buys with, per block
    tao_in: float       # TAO injected as liquidity, per block

    @property
    def price(self) -> float:
        if not self.alpha_in:
            return 0.0
        return (1 - self.quote_weight) / self.quote_weight * self.tao / self.alpha_in

    def buy(self, tao: float, fee: float = DEFAULT_SWAP_FEE) -> float:
        """Alpha received for `tao`, fee taken from the input."""
        net = tao * (1 - fee)
        exponent = self.quote_weight / (1 - self.quote_weight)
        return self.alpha_in * (1 - (self.tao / (self.tao + net)) ** exponent)


_POOL_ITEMS = ("SubnetTAO", "SubnetAlphaIn", "SubnetAlphaOut", "SubnetProtocolAlpha", "SubnetMovingPrice",
               "NetworkRegisteredAt", "SubnetExcessTao", "SubnetTaoInEmission", "NetworksAdded")


def read_pools(block_hash: str, max_netuid: int = MAX_NETUID) -> Dict[int, Pool]:
    keys: Dict[Tuple[str, int], str] = {}
    for netuid in range(1, max_netuid + 1):
        for item in _POOL_ITEMS:
            keys[(item, netuid)] = storage_key(SUBTENSOR, item, u16(netuid))
        keys[("SwapBalancer", netuid)] = storage_key("Swap", "SwapBalancer", u16(netuid), "twox64concat")
    values = query(keys.values(), block_hash)

    pools: Dict[int, Pool] = {}
    for netuid in range(1, max_netuid + 1):
        def get(item: str, default: int = 0) -> int:
            return le_int(values.get(keys[(item, netuid)]), default)
        if get("NetworksAdded") != 1:
            continue
        pools[netuid] = Pool(
            netuid=netuid,
            tao=get("SubnetTAO") / RAO,
            alpha_in=get("SubnetAlphaIn") / RAO,
            alpha_out=get("SubnetAlphaOut") / RAO,
            alpha_protocol=get("SubnetProtocolAlpha") / RAO,
            quote_weight=get("SwapBalancer", 5 * 10**17) / 1e18,
            ema=get("SubnetMovingPrice") / 2**32,
            registered_at=get("NetworkRegisteredAt"),
            chain_buy=get("SubnetExcessTao") / RAO,
            tao_in=get("SubnetTaoInEmission") / RAO,
        )
    return pools


_GLOBALS = {
    "subnet_limit": (SUBTENSOR, "SubnetLimit", DEFAULT_SUBNET_LIMIT),
    "immunity_period": (SUBTENSOR, "NetworkImmunityPeriod", 0),
    "refund_deploy_block": (SUBTENSOR, "TaoInRefundDeploymentBlock", 0),
    "shorting_enabled": ("Lending", "IsShortingEnabled", 0),
    "longing_enabled": ("Lending", "IsLongingEnabled", 0),
    "buy_longing_enabled": ("Lending", "IsBuyLongingEnabled", 0),
    "basket_trading_enabled": (SUBTENSOR, "BasketTradingEnabled", 0),
}


def read_globals(block_hash: str) -> Dict[str, int]:
    keys = {name: storage_key(pallet, item) for name, (pallet, item, _) in _GLOBALS.items()}
    values = query(keys.values(), block_hash)
    return {name: le_int(values.get(keys[name]), _GLOBALS[name][2]) for name in _GLOBALS}


@dataclass(frozen=True)
class MinerStats:
    netuid: int
    uids: int
    max_uids: int
    earners: int
    register_tao: float
    median_share: float  # share of the subnet's miner emission earned by the median paid UID
    new_uids_1d: int
    emission_share: float  # miner slot of the subnet's emission split


def read_miner_stats(netuid: int, block: int, block_hash: str) -> MinerStats:
    """Incentive of mechanism 0 only; the owner's burn UID is not filtered out."""
    items = ("SubnetworkN", "MaxAllowedUids", "Burn", "Incentive", "SubnetEmissionWeights")
    keys = {item: storage_key(SUBTENSOR, item, u16(netuid)) for item in items}
    values = query(keys.values(), block_hash)
    uids = le_int(values.get(keys["SubnetworkN"]))
    incentive = [x for x in decode_uint_vec(values.get(keys["Incentive"]), 2)[:uids] if x]
    reg_keys = [storage_key(SUBTENSOR, "BlockAtRegistration", u16(netuid) + u16(uid)) for uid in range(uids)]
    registered = query(reg_keys, block_hash) if reg_keys else {}
    incentive.sort()
    weights = decode_uint_vec(values.get(keys["SubnetEmissionWeights"]), 8)  # burn, recycle, owner, validator, miner
    total = sum(incentive)
    return MinerStats(
        netuid=netuid, uids=uids, max_uids=le_int(values.get(keys["MaxAllowedUids"]), 256), earners=len(incentive),
        register_tao=le_int(values.get(keys["Burn"])) / RAO,
        median_share=incentive[len(incentive) // 2] / total if total else 0.0,
        new_uids_1d=sum(block - le_int(v) < BLOCKS_PER_DAY for v in registered.values()),
        emission_share=weights[4] / 2**64 if len(weights) == 5 else DEFAULT_MINER_SHARE,
    )
