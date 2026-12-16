"""Per-chain settings for the radar. Pick one with RADAR_CHAIN (default: base).

Addresses were found on-chain in Dec 2026, not copied from docs:
  - V4 PoolManager: the contract that emits the V4 Swap/Initialize events.
  - V4 PositionManager(s): ModifyLiquidity senders whose poolKeys(bytes25) hash back to live pool ids.
  - wrapped native, USD stablecoins: the tokens most traded in the chain's busiest pools (symbol and decimals read).
Public endpoints were tested for unfiltered eth_getLogs over 100 blocks and for JSON-RPC batches of 10
(rpc.nodeflare.app is left out: 17 free log queries a day).
block_s is measured over the last 2000 blocks.
"""

from __future__ import annotations

from typing import Dict, List, Optional, TypedDict


class Chain(TypedDict):
    chain_id: int
    block_s: float                  # seconds per block
    rpcs: List[str]                 # public endpoints, tried in order (rotation on refusal)
    batch: int                      # JSON-RPC batch size every listed endpoint accepts
    max_range: int                  # blocks per eth_getLogs
    wnative: str                    # wrapped native token: V4's native currency (0x0) is treated as this
    quote: str                      # main volatile quote token, priced in USD through `usd`
    usd: str                        # reference USD stablecoin
    stables: List[str]              # counted as exactly $1
    v4_pool_manager: Optional[str]
    v4_position_managers: List[str]
    routers: Dict[str, str]         # chain-specific public routers (labels for the arbs table)


CHAINS: Dict[str, Chain] = {
    "base": {
        "chain_id": 8453, "block_s": 0.2, "batch": 3, "max_range": 50,
        "rpcs": ["https://base.drpc.org", "https://1rpc.io/base", "https://mainnet.base.org"],
        "wnative": "0x4200000000000000000000000000000000000006",
        "quote": "0x4200000000000000000000000000000000000006",
        "usd": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
        "stables": ["0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",   # USDC
                    "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca",   # USDbC
                    "0x50c5725949a6f0c72e6c4a641f24049a917db0cb"],  # DAI
        "v4_pool_manager": "0x498581ff718922c3f8e6a244956af099b2652b2b",
        "v4_position_managers": ["0x7c5f5a4bbd8fd63184577525326123b519429bdc"],
        "routers": {"0x2626664c2603336e57b271c5c0b26f421741e481": "Uniswap SwapRouter02",
                    "0x6ff5693b99212da76ad316178a184ab56d299b43": "Uniswap Universal Router",
                    "0x3fc91a3afd70395cd496c647d5a6cc9d4b2b7fad": "Uniswap Universal Router (v1)",
                    "0xcf77a3ba9a5ca399b7c97c74d54e5b1beb874e43": "Aerodrome Router"},
    },
    "robinhood": {  # Arbitrum Orbit L2, tokenized stocks; 0.1 s blocks
        "chain_id": 4663, "block_s": 0.104, "batch": 10, "max_range": 100,
        "rpcs": ["https://rpc.mainnet.chain.robinhood.com", "https://robinhood.daybreak-rpc.network",
                 "https://rpc-robinhood.blockmachine.io", "https://robinhood.api.pocket.network"],
        "wnative": "0x0bd7d308f8e1639fab988df18a8011f41eacad73",
        "quote": "0x0bd7d308f8e1639fab988df18a8011f41eacad73",
        "usd": "0x5fc5360d0400a0fd4f2af552add042d716f1d168",       # USDG
        "stables": ["0x5fc5360d0400a0fd4f2af552add042d716f1d168"],
        "v4_pool_manager": "0x8366a39cc670b4001a1121b8f6a443a643e40951",
        "v4_position_managers": ["0x58daec3116aae6d93017baaea7749052e8a04fa7"],
        "routers": {},
    },
    "bsc": {
        "chain_id": 56, "block_s": 0.45, "batch": 10, "max_range": 40,
        # rpc-bsc.48.club serves only the latest 250 blocks: fine when live, useless for catch-up, so it comes last
        "rpcs": ["https://bsc-rpc.blockreq.com/v1/rpc/public",
                 "https://rpc-bsc.blockmachine.io", "https://rpc-bsc.48.club"],
        "wnative": "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c",
        "quote": "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c",
        "usd": "0x55d398326f99059ff775485246999027b3197955",       # USDT (18 decimals)
        "stables": ["0x55d398326f99059ff775485246999027b3197955",
                    "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d"],  # USDC (18 decimals)
        "v4_pool_manager": "0x28e2ea090877bf75740558f6bfb36a5ffee9e9df",
        "v4_position_managers": ["0x7a4a5c919ae2541aed11041a1aeee68f1287f95b"],
        "routers": {},
    },
    "arbitrum": {
        "chain_id": 42161, "block_s": 0.264, "batch": 10, "max_range": 100,
        "rpcs": ["https://arb1.arbitrum.io/rpc", "https://arbitrum.gateway.tenderly.co",
                 "https://rpc-arbitrum.blockmachine.io", "https://arbitrum.daybreak-rpc.network"],
        "wnative": "0x82af49447d8a07e3bd95bd0d56f35241523fbab1",
        "quote": "0x82af49447d8a07e3bd95bd0d56f35241523fbab1",
        "usd": "0xaf88d065e77c8cc2239327c5edb3a432268e5831",
        "stables": ["0xaf88d065e77c8cc2239327c5edb3a432268e5831",   # USDC
                    "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9",   # USDT0
                    "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8"],  # USDC.e
        "v4_pool_manager": "0x360e68faccca8ca495c1b759fd9eee466db9fb32",
        "v4_position_managers": ["0xd88f38f930b7952f2db2432cb002e7abbf3dd869"],
        "routers": {},
    },
    "hyperevm": {  # no Uniswap V4; Algebra pools (Kittenswap) are not read
        "chain_id": 999, "block_s": 0.984, "batch": 10, "max_range": 50,
        "rpcs": ["https://rpc.hyperliquid.xyz/evm", "https://hyperliquid.rpc.blxrbdn.com"],
        "wnative": "0x5555555555555555555555555555555555555555",
        "quote": "0x5555555555555555555555555555555555555555",
        "usd": "0xb88339cb7199b77e23db6e890353e22632ba630f",
        "stables": ["0xb88339cb7199b77e23db6e890353e22632ba630f",   # USDC
                    "0xb8ce59fc3717ada4c02eadf9682a9e934f625ebb"],  # USDT0
        "v4_pool_manager": None,
        "v4_position_managers": [],
        "routers": {},
    },
    "monad": {
        "chain_id": 143, "block_s": 0.301, "batch": 10, "max_range": 100,
        "rpcs": ["https://rpc.monad.xyz", "https://rpc-mainnet.monadinfra.com", "https://monad-rpc.huginn.tech"],
        "wnative": "0x3bd359c1119da7da1d913d1c4d2b7c461115433a",
        "quote": "0x3bd359c1119da7da1d913d1c4d2b7c461115433a",
        "usd": "0x754704bc059f8c67012fed69bc8a327a5aafb603",
        "stables": ["0x754704bc059f8c67012fed69bc8a327a5aafb603",   # USDC
                    "0x00000000efe302beaa2b3e6e1b18d08d69a9012a"],  # AUSD
        "v4_pool_manager": "0x188d586ddcf52439676ca21a244753fa19f9ea8e",
        "v4_position_managers": ["0x5b7ec4a94ff9bedb700fb82ab09d5846972f4016"],
        "routers": {},
    },
    "xlayer": {
        "chain_id": 196, "block_s": 1.0, "batch": 10, "max_range": 50,
        "rpcs": ["https://rpc.xlayer.tech", "https://xlayerrpc.okx.com", "https://196.rpc.thirdweb.com"],
        "wnative": "0xe538905cf8410324e03a5a23c1c177a474d59b2b",
        "quote": "0xe538905cf8410324e03a5a23c1c177a474d59b2b",
        "usd": "0x4ae46a509f6b1d9056937ba4500cb143933d2dc8",       # USDG
        "stables": ["0x4ae46a509f6b1d9056937ba4500cb143933d2dc8", "0x779ded0c9e1022225f8e0630b35a9b54be713736",
                    "0xb6ceceab302e2e4948951ee7843fc24e92933061", "0x1e4a5963abfd975d8c9021ce480b42188849d41d"],
        "v4_pool_manager": "0x360e68faccca8ca495c1b759fd9eee466db9fb32",
        "v4_position_managers": ["0xcf1eafc6928dc385a342e7c6491d371d2871458b", "0x9418a8ccb8170814d27c7f3db99e1b9f8c4a7b76"],
        "routers": {},
    },
    "unichain": {
        "chain_id": 130, "block_s": 1.0, "batch": 10, "max_range": 50,
        "rpcs": ["https://mainnet.unichain.org",
                 "https://unichain-rpc.blockreq.com/v1/rpc/public"],
        "wnative": "0x4200000000000000000000000000000000000006",
        "quote": "0x4200000000000000000000000000000000000006",
        "usd": "0x078d782b760474a361dda0af3839290b0ef57ad6",
        "stables": ["0x078d782b760474a361dda0af3839290b0ef57ad6"],
        "v4_pool_manager": "0x1f98400000000000000000000000000000000004",
        "v4_position_managers": ["0x4529a01c7a0410167c5740c487a8de60232617bf"],
        "routers": {},
    },
    "ink": {
        "chain_id": 57073, "block_s": 1.0, "batch": 10, "max_range": 50,
        "rpcs": ["https://rpc-qnd.inkonchain.com", "https://rpc-gel.inkonchain.com", "https://57073.rpc.thirdweb.com"],
        "wnative": "0x4200000000000000000000000000000000000006",
        "quote": "0x4200000000000000000000000000000000000006",
        "usd": "0x0200c29006150606b650577bbe7b6248f58470c1",       # USDT0
        "stables": ["0x0200c29006150606b650577bbe7b6248f58470c1", "0x2d270e6886d130d724215a266106e6832161eaed",
                    "0xe343167631d89b6ffc58b88d6b7fb0228795491d", "0xf1815bd50389c46847f0bda824ec8da914045d14"],
        "v4_pool_manager": "0x360e68faccca8ca495c1b759fd9eee466db9fb32",
        "v4_position_managers": ["0x1b35d13a2e2528f192637f14b05f0dc0e7deb566"],
        "routers": {},
    },
    "arc": {  # Circle's L1: USDC is the gas token (0x3600...0 is its ERC-20 face)
        "chain_id": 5042, "block_s": 0.5, "batch": 10, "max_range": 100,
        "rpcs": ["https://rpc.blockdaemon.mainnet.arc.io", "https://rpc.drpc.mainnet.arc.io", "https://rpc-arc.blockmachine.io"],
        "wnative": "0x3600000000000000000000000000000000000000",
        "quote": "0x128cc466b61f542da60c70e3aa11c10e19b84edb",     # WETH
        "usd": "0x3600000000000000000000000000000000000000",
        "stables": ["0x3600000000000000000000000000000000000000"],
        "v4_pool_manager": "0x8366a39cc670b4001a1121b8f6a443a643e40951",
        "v4_position_managers": ["0x6049c9a0e26405c0985f9e3685c87d0ae917f82b"],
        "routers": {},
    },
}


def get(name: str) -> Chain:
    if name not in CHAINS:
        raise SystemExit(f"unknown RADAR_CHAIN {name!r}; known: {', '.join(CHAINS)}")
    return CHAINS[name]
