// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// Replays one radar gap on a local fork: real swaps through the two pools, at the block the gap opened and a few
/// blocks later. Read-only with respect to the chain: everything runs in Foundry's local EVM.
///
/// Route (as radar.scan.pair_gap): token A -> buy pool -> token B -> sell pool -> token A, or the same cycle started
/// from token B (B -> sell pool -> A -> buy pool -> B) when START_IS_A=0, so the profit is in a token with a known
/// USD price. For each fork block the input size is searched (doubling, then a golden-section refinement) and the
/// best profit (in the start token) is written as one CSV line to $OUT:
/// offset,block,status,profit,input,gas,input,mid,basefee  (mid: the other token received at the best input)
///
/// Pools are given by env: {BUY,SELL}_{KIND,ADDR,T0,T1,FEE,SPACING,HOOKS}. KIND: 0 = V2-style (Uniswap V2 forks,
/// Aerodrome/Solidly volatile), 1 = V3-style (Uniswap V3, Pancake V3, Slipstream, Algebra), 2 = Uniswap V4.

interface Vm {
    function createSelectFork(string calldata url, uint256 block) external returns (uint256);
    function snapshotState() external returns (uint256);
    function revertToState(uint256) external returns (bool);
    function envString(string calldata) external view returns (string memory);
    function envAddress(string calldata) external view returns (address);
    function envUint(string calldata) external view returns (uint256);
    function envInt(string calldata) external view returns (int256);
    function envBytes32(string calldata) external view returns (bytes32);
    function store(address, bytes32, bytes32) external;
    function load(address, bytes32) external view returns (bytes32);
    function record() external;
    function accesses(address) external returns (bytes32[] memory reads, bytes32[] memory writes);
    function deal(address, uint256) external;
    function toString(uint256) external pure returns (string memory);
    function toString(int256) external pure returns (string memory);
    function writeLine(string calldata path, string calldata data) external;
}

interface IERC20 {
    function balanceOf(address) external view returns (uint256);
    function transfer(address, uint256) external returns (bool);
    function decimals() external view returns (uint8);
}

interface IWETH {
    function deposit() external payable;
    function withdraw(uint256) external;
}

interface IV2Pair {
    function token0() external view returns (address);
    function getReserves() external view returns (uint256, uint256, uint256);
    function swap(uint256 amount0Out, uint256 amount1Out, address to, bytes calldata data) external;
}

interface IV3Pool {
    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160 sqrtPriceLimitX96, bytes calldata data)
        external
        returns (int256, int256);
}

struct PoolKey {
    address currency0;
    address currency1;
    uint24 fee;
    int24 tickSpacing;
    address hooks;
}

struct SwapParams {
    bool zeroForOne;
    int256 amountSpecified;
    uint160 sqrtPriceLimitX96;
}

interface IPoolManager {
    function unlock(bytes calldata data) external returns (bytes memory);
    function swap(PoolKey memory key, SwapParams memory params, bytes calldata hookData) external returns (int256);
    function sync(address currency) external;
    function settle() external payable returns (uint256);
    function take(address currency, address to, uint256 amount) external;
}

contract GapReplay {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    address constant WETH = 0x4200000000000000000000000000000000000006;
    IPoolManager constant MANAGER = IPoolManager(0x498581fF718922c3f8e6A244956aF099B2652b2b);
    uint160 constant MIN_SQRT = 4295128739 + 1;
    uint160 constant MAX_SQRT = 1461446703485210103287273052203988822378723970342 - 1;

    struct Pool {
        uint256 kind;
        address addr;
        bytes32 id; // V4 pool id
        address t0;
        address t1;
        uint24 fee;
        int24 spacing;
        address hooks;
    }

    Pool buyPool;
    Pool sellPool;
    address tokenA;
    address tokenB;
    bool startIsA;
    address startToken;
    bytes32 slotA; // storage slot of this contract's token A balance
    string out;

    receive() external payable {}

    function _pool(string memory p) internal view returns (Pool memory q) {
        q.kind = vm.envUint(string.concat(p, "_KIND"));
        q.id = vm.envBytes32(string.concat(p, "_ADDR"));
        q.addr = address(uint160(uint256(q.id)));
        q.t0 = vm.envAddress(string.concat(p, "_T0"));
        q.t1 = vm.envAddress(string.concat(p, "_T1"));
        q.fee = uint24(vm.envUint(string.concat(p, "_FEE")));
        q.spacing = int24(vm.envInt(string.concat(p, "_SPACING")));
        q.hooks = vm.envAddress(string.concat(p, "_HOOKS"));
    }

    function testReplay() public {
        string memory url = vm.envString("RPC_URL");
        out = vm.envString("OUT");
        tokenA = vm.envAddress("TOKEN_A");
        tokenB = vm.envAddress("TOKEN_B");
        buyPool = _pool("BUY");
        sellPool = _pool("SELL");
        startIsA = vm.envUint("START_IS_A") == 1;
        startToken = startIsA ? tokenA : tokenB;
        uint256 base = vm.envUint("BLOCK");
        uint256[4] memory offsets = [uint256(0), 1, 5, 25];
        for (uint256 i = 0; i < offsets.length; i++) {
            vm.createSelectFork(url, base + offsets[i]);
            _replayAt(offsets[i]);
        }
    }

    function _line(uint256 offset, string memory status, int256 profit, uint256 input, uint256 gas, uint256 probeIn, uint256 probeMid)
        internal
    {
        vm.writeLine(
            out,
            string.concat(
                vm.toString(offset), ",", vm.toString(block.number), ",", status, ",", vm.toString(profit), ",",
                vm.toString(input), ",", vm.toString(gas), ",", vm.toString(probeIn), ",", vm.toString(probeMid), ",",
                vm.toString(block.basefee)
            )
        );
    }

    function _replayAt(uint256 offset) internal {
        if (buyPool.kind == 2 && !_keyOk(buyPool) || sellPool.kind == 2 && !_keyOk(sellPool)) {
            return _line(offset, "v4_key_mismatch", 0, 0, 0, 0, 0);
        }
        try this.findSlot(startToken) returns (bytes32 s) {
            slotA = s;
        } catch {
            return _line(offset, "deal_failed", 0, 0, 0, 0, 0);
        }
        // X0 ~ $1 of the start token; no early stop below XSTOP (~$100): tiny trials only measure rounding.
        uint256 x = vm.envUint("X0");
        uint256 xStop = vm.envUint("XSTOP");
        uint256 bestMid;
        int256 best = type(int256).min;
        uint256 bestX;
        uint256 bestGas;
        int256 prev = type(int256).min;
        uint256 falling;
        bool any;
        for (uint256 step = 0; step < 64; step++) {
            (bool ok, int256 p, uint256 mid, uint256 gas) = _probe(x);
            if (ok) {
                any = true;
                if (p > best) (best, bestX, bestGas, bestMid) = (p, x, gas, mid);
                falling = (p < prev && p < 0) ? falling + 1 : 0;
                prev = p;
                if (falling >= 3 && x >= xStop) break;
            } else if (any) {
                break; // too big for the pools
            }
            x *= 2;
        }
        if (!any) return _line(offset, "swap_failed", 0, 0, 0, 0, 0);
        if (best > 0) {
            // golden-section refinement on [bestX/2, bestX*2]
            uint256 lo = bestX / 2;
            uint256 hi = bestX * 2;
            for (uint256 k = 0; k < 10; k++) {
                uint256 m1 = lo + (hi - lo) * 382 / 1000;
                uint256 m2 = lo + (hi - lo) * 618 / 1000;
                (bool ok1, int256 p1, uint256 n1, uint256 g1) = _probe(m1);
                (bool ok2, int256 p2, uint256 n2, uint256 g2) = _probe(m2);
                if (ok1 && p1 > best) (best, bestX, bestGas, bestMid) = (p1, m1, g1, n1);
                if (ok2 && p2 > best) (best, bestX, bestGas, bestMid) = (p2, m2, g2, n2);
                if (!ok2 || (ok1 && p1 >= p2)) hi = m2;
                else lo = m1;
            }
        }
        _line(offset, "ok", best, bestX, bestGas, bestX, bestMid);
    }

    /// One trial, rolled back: profit in the start token, the first pool's output (other token), gas of both swaps.
    function _probe(uint256 x) internal returns (bool ok, int256 profit, uint256 mid, uint256 gas) {
        uint256 snap = vm.snapshotState();
        vm.store(startToken, slotA, bytes32(x));
        try this.route(x) returns (uint256 backA, uint256 m, uint256 g) {
            (ok, profit, mid, gas) = (true, int256(backA) - int256(x), m, g);
        } catch {}
        vm.revertToState(snap);
    }

    function route(uint256 x) external returns (uint256 backA, uint256 mid, uint256 gas) {
        require(msg.sender == address(this));
        uint256 g0 = gasleft();
        if (startIsA) {
            mid = _swap(buyPool, tokenA, tokenB, x);
            backA = _swap(sellPool, tokenB, tokenA, mid);
        } else {
            mid = _swap(sellPool, tokenB, tokenA, x);
            backA = _swap(buyPool, tokenA, tokenB, mid);
        }
        gas = g0 - gasleft();
    }

    /// Storage slot holding this contract's balance of `token` (found by watching balanceOf read storage).
    function findSlot(address token) external returns (bytes32) {
        vm.record();
        IERC20(token).balanceOf(address(this));
        (bytes32[] memory reads,) = vm.accesses(token);
        for (uint256 i = reads.length; i > 0; i--) {
            bytes32 prev = vm.load(token, reads[i - 1]);
            vm.store(token, reads[i - 1], bytes32(uint256(1e30) + 7));
            if (IERC20(token).balanceOf(address(this)) == 1e30 + 7) {
                vm.store(token, reads[i - 1], prev);
                return reads[i - 1];
            }
            vm.store(token, reads[i - 1], prev);
        }
        revert("no balance slot");
    }

    function _bal(address t) internal view returns (uint256) {
        return IERC20(t).balanceOf(address(this));
    }

    function _canon(address t) internal pure returns (address) {
        return t == address(0) ? WETH : t;
    }

    function _swap(Pool memory p, address tin, address tout, uint256 amount) internal returns (uint256 got) {
        uint256 before = _bal(tout);
        bool zf = _canon(p.t0) == tin;
        if (p.kind == 0) _swapV2(p.addr, tin, zf, amount);
        else if (p.kind == 1) IV3Pool(p.addr).swap(address(this), zf, int256(amount), zf ? MIN_SQRT : MAX_SQRT, abi.encode(tin));
        else MANAGER.unlock(abi.encode(p, zf, amount));
        got = _bal(tout) - before;
    }

    // -- V2 / Solidly: pay in, then take the largest output the pool's invariant check accepts --------------------
    function _swapV2(address pair, address tin, bool zf, uint256 amount) internal {
        (uint256 r0, uint256 r1,) = IV2Pair(pair).getReserves();
        IERC20(tin).transfer(pair, amount);
        (uint256 rin, uint256 rout) = zf ? (r0, r1) : (r1, r0);
        uint256 actualIn = IERC20(tin).balanceOf(pair) - rin; // fee-on-transfer tokens arrive short
        uint256 lo = 0;
        uint256 hi = rout * actualIn / (rin + actualIn);
        while (lo < hi) {
            uint256 m = (lo + hi + 1) / 2;
            try this.tryV2(pair, zf, m) {} catch (bytes memory err) {
                if (keccak256(err) == keccak256(abi.encodeWithSignature("Accepted()"))) {
                    lo = m;
                    continue;
                }
            }
            hi = m - 1;
        }
        if (lo > 0) IV2Pair(pair).swap(zf ? 0 : lo, zf ? lo : 0, address(this), "");
    }

    error Accepted();

    function tryV2(address pair, bool zf, uint256 outAmt) external {
        require(msg.sender == address(this));
        IV2Pair(pair).swap(zf ? 0 : outAmt, zf ? outAmt : 0, address(this), "");
        revert Accepted();
    }

    // -- V3 family callbacks: pay what the pool asks of the input token ----------------------------------------
    function _pay(int256 a0, int256 a1, bytes calldata data) internal {
        address tin = abi.decode(data, (address));
        uint256 owed = uint256(a0 > 0 ? a0 : a1);
        IERC20(tin).transfer(msg.sender, owed);
    }

    function uniswapV3SwapCallback(int256 a0, int256 a1, bytes calldata data) external {
        _pay(a0, a1, data);
    }

    function pancakeV3SwapCallback(int256 a0, int256 a1, bytes calldata data) external {
        _pay(a0, a1, data);
    }

    function algebraSwapCallback(int256 a0, int256 a1, bytes calldata data) external {
        _pay(a0, a1, data);
    }

    // -- Uniswap V4 ------------------------------------------------------------------------------------------------
    function _key(Pool memory p) internal pure returns (PoolKey memory) {
        return PoolKey(p.t0, p.t1, p.fee, p.spacing, p.hooks);
    }

    function _keyOk(Pool memory p) internal pure returns (bool) {
        return keccak256(abi.encode(_key(p))) == p.id;
    }

    function unlockCallback(bytes calldata data) external returns (bytes memory) {
        require(msg.sender == address(MANAGER));
        (Pool memory p, bool zf, uint256 amount) = abi.decode(data, (Pool, bool, uint256));
        int256 delta = MANAGER.swap(_key(p), SwapParams(zf, -int256(amount), zf ? MIN_SQRT : MAX_SQRT), "");
        int128 d0 = int128(delta >> 128);
        int128 d1 = int128(delta);
        (address cin, int128 din) = zf ? (p.t0, d0) : (p.t1, d1);
        (address cout, int128 dout) = zf ? (p.t1, d1) : (p.t0, d0);
        if (din < 0) {
            uint256 owe = uint256(int256(-din));
            if (cin == address(0)) {
                IWETH(WETH).withdraw(owe);
                MANAGER.settle{value: owe}();
            } else {
                MANAGER.sync(cin);
                IERC20(cin).transfer(address(MANAGER), owe);
                MANAGER.settle();
            }
        }
        if (dout > 0) {
            uint256 got = uint256(int256(dout));
            MANAGER.take(cout, address(this), got);
            if (cout == address(0)) IWETH(WETH).deposit{value: got}();
        }
        return "";
    }
}
