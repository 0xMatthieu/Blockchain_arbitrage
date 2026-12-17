# Blockchain Arbitrage Bot

Atomic DEX arbitrage bot for the Base network. Discovers pools on-chain, monitors price spreads across multiple DEXes, and executes profitable trades via a smart contract that reverts if not profitable (you only lose ~$0.001 gas on failed attempts).

Supports: Uniswap V2/V3, PancakeSwap V3, Aerodrome/Solidly, BaseSwap, SushiSwap, AlienBase, Equalizer, and more.

---

## How It Works

1. **Pool discovery** — queries factory contracts on-chain for each configured DEX + token
2. **Price polling** — reads on-chain prices every 0.5s (V2 reserves, V3 slot0, Solidly prices)
3. **Spread detection** — compares prices across pools, accounting for fees
4. **Simulation** — calls the contract via `eth_call` (free, no gas) to check profitability
5. **Execution** — if simulation passes, sends a real transaction. Buy + sell happen atomically in one tx. If the trade isn't profitable, the contract reverts and you lose only gas (~$0.001 on Base).

---

## Setup

### Prerequisites

- Python 3.10+
- A Base network RPC endpoint (Alchemy, Infura, QuickNode, etc.)
- A wallet with some ETH (for gas) and WETH (for trading) on Base

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure environment

Copy the example config and fill in your values:

```bash
cp .env.example .env
```

Edit `.env` with your settings:

| Variable | Description |
|----------|-------------|
| `BASE_RPC_URL` | WebSocket or HTTP RPC URL for Base network |
| `PRIVATE_KEY` | Your wallet private key (starts with `0x`). **Keep secret.** |
| `BASE_CURRENCY_ADDRESS` | Base token address (WETH on Base: `0x4200000000000000000000000000000000000006`) |
| `TOKEN_ADDRESSES` | Tokens to monitor, format: `NAME:0xAddress,NAME2:0xAddress2` |
| `TRADE_AMOUNT_BASE_TOKEN` | Amount of WETH per trade (e.g., `0.001` for 0.001 WETH) |
| `MIN_SPREAD_PERCENT` | Minimum spread to trigger a trade (default: `1.0`) |
| `SLIPPAGE_TOLERANCE_PERCENT` | Max slippage tolerance (default: `1.0`) |
| `MAX_GAS_LIMIT` | Gas limit for transactions (default: `500000`) |
| `DEX_ROUTERS` | JSON dict of DEX router configs (see `.env.example`) |
| `ON_CHAIN_POLL_INTERVAL` | Seconds between price polls (default: `0.5`) |
| `MAX_PRICE_IMPACT_PCT` | Max price impact per pool (default: `1.0`) |
| `ARB_CONTRACT_ADDRESS` | Deployed contract address (set after step 3) |

### 3. Deploy the smart contract

The bot uses an on-chain contract for atomic execution. Deploy it:

```bash
# Compile the Solidity contract
python deploy.py compile

# Deploy to Base (uses your PRIVATE_KEY from .env)
python deploy.py deploy
```

This will print the deployed contract address. Add it to your `.env`:

```
ARB_CONTRACT_ADDRESS=0x_your_deployed_contract_address
```

### 4. Approve routers

The contract needs token approvals for each DEX router. Run this once (and again if you add new tokens or DEXes):

```bash
python deploy.py approve
```

### 5. Fund the contract

Send WETH to your contract address. This is the trading capital. The amount should match or exceed your `TRADE_AMOUNT_BASE_TOKEN`.

You can send WETH via any wallet (MetaMask, etc.) or via cast/web3:

```python
# Example: send 0.01 WETH to the contract
from config import w3, account, PRIVATE_KEY
weth = w3.eth.contract(address="0x4200000000000000000000000000000000000006", abi=[{"inputs":[{"name":"to","type":"address"},{"name":"amount","type":"uint256"}],"name":"transfer","outputs":[{"name":"","type":"bool"}],"type":"function"}])
tx = weth.functions.transfer("YOUR_CONTRACT_ADDRESS", w3.to_wei(0.01, 'ether')).build_transaction({
    'from': account.address,
    'nonce': w3.eth.get_transaction_count(account.address),
    'gas': 60000,
    'maxFeePerGas': w3.eth.gas_price * 2,
    'maxPriorityFeePerGas': w3.eth.max_priority_fee,
})
signed = w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
w3.eth.send_raw_transaction(signed.raw_transaction)
```

### 6. Run the bot

```bash
python main.py
```

The bot will:
- Discover pools on-chain for your configured tokens
- Poll prices every 0.5s
- Simulate trades for free via `eth_call`
- Execute only profitable trades atomically

### 7. (Optional) Web dashboard

```bash
streamlit run ui.py
```

---

## Detect-and-attribute mode (default)

`ARB_MODE=detect` (the default) never trades and needs no private key. It watches every new Base block, prices all discovered pools, and for each fee-adjusted spread above `DETECT_MIN_SPREAD_PERCENT`:

1. logs `spread_open` with the block, the two pools and how late we saw the block (`seen_latency_s` = our clock minus block timestamp);
2. logs `spread_close` when the spread drops below the threshold (or after `ATTRIBUTION_MAX_BLOCKS`);
3. reads the logs of the two pools between those blocks, resolves the transactions, and logs `attribution`: the first tx that touched **both** pools after the opening block is the winner, with sender, contract, tx index and priority fee. A leaderboard of senders is kept in `logs/arb_status.json`.

Read the leaderboard after a day. If the same few addresses win every spread with a priority fee you are not paying and a block latency you cannot match, that is your answer about atomic arb on Base. Events go to `logs/arb_events.jsonl`; the Dex perp bot dashboard renders them (set `ARB_LOGS_DIR` there). `logs/control.json` with `{"mode": "pause"}` pauses the detector; the dashboard writes it.

```bash
ARB_MODE=detect python main.py
```

## Inefficiency radar (`radar/`)

A read-only scanner of the whole Base DEX market, not just the tokens in `.env`. It reads the price events of every pool (Uniswap V2/V3/V4, Aerodrome, Slipstream, Pancake V3) block by block, finds token pairs whose pools disagree by more than the fees, and records how long each gap stays open, whether an arbitrage transaction or ordinary trading closed it, which contracts take arbitrage on which pairs, and how pools created while it runs behave. Gaps that stay open for many blocks point at pairs nobody competes on (or at tokens that cannot really be traded: check transfer taxes).

It needs no key and no `.env`. By default it rotates between three public endpoints (`base.drpc.org`, `1rpc.io/base`, `mainnet.base.org`), moving to the next one whenever one rate-limits. Public endpoints still leave holes in the data when the scanner falls more than 2 minutes behind (it then skips to the chain head). For full coverage set `RADAR_RPC_URL` to your own http(s) endpoint (several can be given, comma-separated) and raise `RADAR_BATCH_SIZE` (3 by default, the drpc free-plan limit). `RADAR_LOGS_RPC_URL` (same format) sends the head and `eth_getLogs` traffic elsewhere: useful with Alchemy's free plan, which caps log queries at 10 blocks (2 s of Base), so it serves the point lookups while public endpoints stream the logs.

On an always-on Linux box it runs as a systemd user unit, no sudo needed (see `deploy/radar.service`): create the environment with `uv venv -p 3.12 .venv-radar && uv pip install -p .venv-radar/bin/python requests eth-abi eth-utils "eth-hash[pycryptodome]"`, then `systemctl --user enable --now radar`. Settings go in `radar.env` next to the code (not in git).

```bash
python -m radar.scan             # Ctrl+C to stop; resumes from the last block (if under 2 min old)
python -m radar.report           # summary from logs/radar.sqlite
```

### Other chains

The same scanner runs on other EVM chains: `RADAR_CHAIN=<name>` picks one of `radar/chains.py` (`base` by default, then `robinhood`, `bsc`, `arbitrum`, `hyperevm`, `monad`, `xlayer`, `unichain`, `ink`, `arc`). Each entry holds the chain's tested public endpoints, block time, wrapped native token, USD stablecoins and Uniswap V4 contracts; the addresses were found on-chain (the contracts that emit the events, and the tokens the busiest pools trade), not copied from docs. Algebra pools (Camelot, Kittenswap) are read through `globalState()`. Every chain writes its own `logs/radar_<chain>.sqlite`; Base keeps `logs/radar.sqlite`.

```bash
RADAR_CHAIN=robinhood python -m radar.scan
python -m radar.report --chain robinhood
python -m radar.compare          # all chains side by side: gaps left open, provable $/day, arbitrage bots
```

On the always-on box each chain is an instance of `deploy/radar@.service` (`systemctl --user enable --now radar@robinhood`), with optional settings in `radar-<chain>.env`.

### HyperCore vs HyperEVM spreads (`radar/hypercore.py`)

Hyperliquid's spot order book (HyperCore) and the AMM pools on HyperEVM trade the same tokens (HYPE as WHYPE, UBTC, UETH, ...). The watcher polls the Core books and those pools every few seconds and simulates buy-on-one, sell-on-the-other round trips at $500, $2k and $10k after the Core taker fee (0.07%) and the pool fee, assuming inventory on both sides. It takes its pool list from `logs/radar_hyperevm.sqlite`, so `radar@hyperevm` must run too. `python -m radar.hypercore --report` shows, per token, the mean price distance, how often the $2k round trip was profitable, and how long such stretches lasted. Deploy with `deploy/hypercore.service`.

Settings (env): `RADAR_MIN_PROFIT_USD` (1), `RADAR_MIN_DEPTH_USD` (2000), `RADAR_EXPIRE_S` (1800), `RADAR_COOLDOWN_S` (3600), `RADAR_MAX_LAG_S` (120), `RADAR_MAX_RANGE` (per chain), `RADAR_POLL_S` (5), `RADAR_BLOCK_S` (per chain: Base makes a block every 0.2 s), `RADAR_HEAD_MARGIN` (2 blocks behind the head, as load-balanced endpoints disagree on it). Profits are before gas; for concentrated-liquidity pools they assume the trade stays in the current tick range, so large gaps are overestimated.

---

## Prediction-market gaps (`polywatch/`)

Read-only watcher of Polymarket and Kalshi order books (public endpoints only, no account, no orders). It records
complete-set gaps on Polymarket (buy one YES of every outcome of an exhaustive negRisk event for less than $1, or
sell a set for more than $1) and cross-venue gaps between matched Polymarket and Kalshi markets, sized by walking
the books after each venue's taker fee, with days to resolution and the annualised return. Cross-venue pairs are
NOT risk-free: the venues can resolve look-alike markets differently; `polywatch/matches.json` holds manual pairs
and a block list.

```bash
python -m polywatch.watch            # poll every ~45 s (PW_* env settings)
python -m polywatch.watch --report   # episodes, durations, profit at executable size, apr>=20% column
```

A 10-minute trial (17 Dec 2026, about 9,700 Polymarket books per poll) found only carry: sets priced below $1 because
money is locked until resolution (about 0.2-2% a year), no mispricing.

---

## Withdrawing Profits

To withdraw tokens from the contract back to your wallet:

```python
from config import w3, account, PRIVATE_KEY, ARB_CONTRACT_ADDRESS, ARB_CONTRACT_ABI
contract = w3.eth.contract(address=ARB_CONTRACT_ADDRESS, abi=ARB_CONTRACT_ABI)

# Withdraw WETH
tx = contract.functions.withdraw("0x4200000000000000000000000000000000000006").build_transaction({
    'from': account.address,
    'nonce': w3.eth.get_transaction_count(account.address),
    'gas': 100000,
    'maxFeePerGas': w3.eth.gas_price * 2,
    'maxPriorityFeePerGas': w3.eth.max_priority_fee,
})
signed = w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
w3.eth.send_raw_transaction(signed.raw_transaction)
```

---

## Architecture

```
main.py              Entry point: discovery → polling → trade execution
config.py            Environment config, Web3 setup, constants
dex_utils.py         Pool discovery, on-chain pricing, token approvals, trade sizing
trading.py           Atomic + EOA trade execution, eth_call simulation
abi.py               Contract ABIs for all supported DEXes
deploy.py            Smart contract compilation and deployment
contracts/           Solidity source + compiled artifacts
ui.py                Streamlit dashboard
```

## Supported DEXes

| DEX | Type | Trading | Pricing |
|-----|------|---------|---------|
| Uniswap V2 | V2 | Atomic | getReserves |
| Uniswap V3 | V3 | Atomic | slot0 |
| PancakeSwap V3 | V3 | Atomic | slot0 |
| Aerodrome | Solidly | Atomic | prices() |
| BaseSwap V2/V3 | V2/V3 | Atomic | getReserves/slot0 |
| SushiSwap V2 | V2 | Atomic | getReserves |
| AlienBase | V2 | Atomic | getReserves |
| Equalizer V3 | V3 | Atomic | slot0 |
| Balancer V2 | Balancer | EOA fallback | Not yet |
| Swaap | Balancer | EOA fallback | Not yet |
| 1inch V6 | Aggregator | EOA fallback | Not yet |

## Running Without the Contract

If `ARB_CONTRACT_ADDRESS` is not set, the bot falls back to EOA trading (2 separate transactions). This is less safe but works for testing.

## Running Tests

```bash
pytest tests/
```

---

## Security Notes

- **Private key**: stored in `.env`, never committed to git. Add `.env` to `.gitignore`.
- **Contract**: all functions are `onlyOwner`. Only your wallet can call `executeArb`, `withdraw`, or `approveRouter`.
- **Unverified contract**: bytecode is on-chain but source is not published. This is intentional — your edge is in the off-chain detection logic, not the contract.
- **Honeypot protection**: the `eth_call` simulation catches tokens that can't be sold. Failed tokens are cached and skipped.
