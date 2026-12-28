// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/*
 * FlashArbBSC — atomic flash-swap arbitrage for BNB Smart Chain.
 *
 * Flash sources : PancakeSwap V2 pair flash swap (pancakeCall, 0.25% fee)
 *                 PancakeSwap V3 pool.flash (pancakeV3FlashCallback, fee = pool fee tier)
 * Swap legs     : PancakeSwap V2 pairs, BiSwap pairs, THENA V1 (Solidly-style) pairs,
 *                 PancakeSwap V3 pools (pancakeV3SwapCallback)
 *
 * Safety properties
 *  - Only the owner can start a trade. Callbacks only accept the exact pool this contract
 *    is currently borrowing from / swapping with (anyone else gets BadCaller).
 *  - Every leg talks to pair/pool contracts directly: the contract never calls approve(),
 *    so it can never leave an ERC-20 allowance behind.
 *  - If the final balance does not cover repayment + minProfit, the whole transaction
 *    reverts: the flash loan never happened and nothing is owed.
 *  - Transfer-tax / honeypot tokens are rejected: any leg that loses more than
 *    MAX_TAX_BPS (0.5%) in transfer is reverted with TransferTax.
 *  - After every trade all touched balances are swept to profitWallet (zero idle funds).
 *
 * STORAGE LAYOUT IS READ BY bot/ (shadow-mode state override). Do not reorder state variables
 * without rebuilding; the bot reads the layout from the forge artifact automatically.
 */

interface IERC20 {
    function balanceOf(address) external view returns (uint256);
}

interface IV2Pair {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function getReserves() external view returns (uint112, uint112, uint32);
    function swap(uint256 amount0Out, uint256 amount1Out, address to, bytes calldata data) external;
}

interface IBiswapPair {
    function swapFee() external view returns (uint32); // out of 1000
}

interface ISolidlyPair {
    function getAmountOut(uint256 amountIn, address tokenIn) external view returns (uint256);
}

interface IV3Pool {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function flash(address recipient, uint256 amount0, uint256 amount1, bytes calldata data) external;
    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160 sqrtPriceLimitX96,
        bytes calldata data
    ) external returns (int256 amount0, int256 amount1);
}

contract FlashArbBSC {
    // ---------------------------------------------------------------- types
    enum Kind {
        PANCAKE_V2, // 0: fee 0.25%
        BISWAP_V2,  // 1: fee read from pair.swapFee()
        SOLIDLY_V2, // 2: THENA V1 volatile/stable pair, pair.getAmountOut()
        PANCAKE_V3  // 3: concentrated liquidity pool
    }

    struct Leg {
        Kind kind;
        address pool;
        address tokenIn;
        address tokenOut;
    }

    struct Route {
        bool flashFromV3;     // false = PancakeSwap V2 pair, true = PancakeSwap V3 pool
        address flashPool;    // pool lending borrowToken (must not appear in legs)
        address borrowToken;
        uint256 amount;       // amount borrowed
        uint256 minProfit;    // in borrowToken units, after repaying the flash fee
        uint256 maxBlock;     // reject if mined after this block (stale opportunity)
        Leg[] legs;           // 2..4 legs, borrowToken -> ... -> borrowToken
    }

    // ---------------------------------------------------------------- storage (slot order matters for bot/)
    address public owner;                        // slot 0
    address public profitWallet;                 // slot 1
    address private _flashPool;                  // slot 2: only caller allowed in flash callbacks
    address private _swapPool;                   // slot 3: only caller allowed in V3 swap callback
    mapping(address => bool) public allowedToken; // slot 4

    // ---------------------------------------------------------------- constants
    uint256 public constant MAX_TAX_BPS = 50; // 0.5%
    uint160 internal constant MIN_SQRT_RATIO = 4295128739;
    uint160 internal constant MAX_SQRT_RATIO = 1461446703485210103287273052203988822378723970342;

    // Verified BSC contract addresses (6 Dec 2026). Ticker clones are blocked because
    // only these exact addresses are allowed. Sources: Coinbase/CoinGecko/CoinDesk token pages.
    address internal constant WBNB = 0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c;
    address internal constant USDT = 0x55d398326f99059fF775485246999027B3197955;
    address internal constant USDC = 0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d;
    address internal constant AKE = 0x2c3a8Ee94dDD97244a93Bc48298f97d2C412F7Db;   // AKEDO
    address internal constant UAI = 0x3E5d4f8aee0D9B3082d5f6DA5D6e225D17ba9ea0;   // UnifAI Network
    address internal constant Q = 0xc07e1300dc138601FA6B0b59f8D0FA477e690589;     // Quack AI
    address internal constant BULLA = 0x595E21b20E78674F8a64C1566A20b2b316Bc3511; // BULLA (Hasbulla)

    // ---------------------------------------------------------------- errors / events
    error NotOwner();
    error BadCaller();
    error BadSender();
    error BadRoute();
    error NotWhitelisted(address token);
    error Stale();
    error TransferTax();
    error NoProfit();
    error TransferFailed();

    event TokenAllowed(address indexed token, bool allowed);
    event ProfitWalletChanged(address indexed wallet);
    event Arbitrage(address indexed borrowToken, uint256 amount, uint256 profit, address indexed flashPool);

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    constructor(address profitWallet_) {
        require(profitWallet_ != address(0), "profit wallet = 0");
        owner = msg.sender;
        profitWallet = profitWallet_;
        address[7] memory list = [WBNB, USDT, USDC, AKE, UAI, Q, BULLA];
        for (uint256 i; i < list.length; ++i) {
            allowedToken[list[i]] = true;
            emit TokenAllowed(list[i], true);
        }
    }

    // ---------------------------------------------------------------- admin
    function setTokenAllowed(address token, bool allowed) external onlyOwner {
        allowedToken[token] = allowed;
        emit TokenAllowed(token, allowed);
    }

    function setProfitWallet(address wallet) external onlyOwner {
        require(wallet != address(0), "profit wallet = 0");
        profitWallet = wallet;
        emit ProfitWalletChanged(wallet);
    }

    /// Sends any token stuck in the contract (e.g. someone donated dust) to profitWallet.
    function rescue(address token) external onlyOwner {
        uint256 bal = IERC20(token).balanceOf(address(this));
        if (bal > 0) _safeTransfer(token, profitWallet, bal);
    }

    // ---------------------------------------------------------------- entrypoint
    /// @return profit amount of borrowToken sent to profitWallet
    function execute(Route calldata r) external onlyOwner returns (uint256 profit) {
        if (block.number > r.maxBlock) revert Stale();
        _validate(r);

        // Zero idle balances: anything already sitting here goes to profitWallet first,
        // so the profit check below only counts this trade.
        uint256 dust = IERC20(r.borrowToken).balanceOf(address(this));
        if (dust > 0) _safeTransfer(r.borrowToken, profitWallet, dust);

        bytes memory data = abi.encode(r);
        _flashPool = r.flashPool;
        if (r.flashFromV3) {
            bool isToken0 = IV3Pool(r.flashPool).token0() == r.borrowToken;
            IV3Pool(r.flashPool).flash(address(this), isToken0 ? r.amount : 0, isToken0 ? 0 : r.amount, data);
        } else {
            bool isToken0 = IV2Pair(r.flashPool).token0() == r.borrowToken;
            IV2Pair(r.flashPool).swap(isToken0 ? r.amount : 0, isToken0 ? 0 : r.amount, address(this), data);
        }
        _flashPool = address(0);

        profit = IERC20(r.borrowToken).balanceOf(address(this));
        if (profit < r.minProfit) revert NoProfit();
        _safeTransfer(r.borrowToken, profitWallet, profit);

        // Sweep any leftover of intermediate tokens (partial V3 fills, rounding dust).
        for (uint256 i; i < r.legs.length; ++i) {
            address t = r.legs[i].tokenOut;
            if (t == r.borrowToken) continue;
            uint256 b = IERC20(t).balanceOf(address(this));
            if (b > 0) _safeTransfer(t, profitWallet, b);
        }
        emit Arbitrage(r.borrowToken, r.amount, profit, r.flashPool);
    }

    // ---------------------------------------------------------------- flash callbacks
    /// PancakeSwap V2 flash swap callback.
    function pancakeCall(address sender, uint256 amount0, uint256 amount1, bytes calldata data) external {
        if (_flashPool == address(0) || msg.sender != _flashPool) revert BadCaller();
        if (sender != address(this)) revert BadSender();
        Route memory r = abi.decode(data, (Route));
        uint256 borrowed = amount0 > 0 ? amount0 : amount1;
        if (borrowed != r.amount) revert BadRoute();
        _runLegs(r);
        // Pancake V2 K-check: repay * 9975 >= borrowed * 10000  (0.25% fee)
        uint256 repay = (borrowed * 10000) / 9975 + 1;
        _settle(r, repay);
    }

    /// PancakeSwap V3 flash callback.
    function pancakeV3FlashCallback(uint256 fee0, uint256 fee1, bytes calldata data) external {
        if (_flashPool == address(0) || msg.sender != _flashPool) revert BadCaller();
        Route memory r = abi.decode(data, (Route));
        bool isToken0 = IV3Pool(msg.sender).token0() == r.borrowToken;
        _runLegs(r);
        uint256 repay = r.amount + (isToken0 ? fee0 : fee1);
        _settle(r, repay);
    }

    /// PancakeSwap V3 swap callback (used by PANCAKE_V3 legs).
    function pancakeV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        if (_swapPool == address(0) || msg.sender != _swapPool) revert BadCaller();
        address tokenIn = abi.decode(data, (address));
        uint256 pay = amount0Delta > 0 ? uint256(amount0Delta) : uint256(amount1Delta);
        _safeTransfer(tokenIn, msg.sender, pay);
    }

    // ---------------------------------------------------------------- internals
    function _validate(Route calldata r) internal view {
        uint256 n = r.legs.length;
        if (n < 2 || n > 4 || r.amount == 0) revert BadRoute();
        if (!allowedToken[r.borrowToken]) revert NotWhitelisted(r.borrowToken);
        if (r.legs[0].tokenIn != r.borrowToken || r.legs[n - 1].tokenOut != r.borrowToken) revert BadRoute();
        for (uint256 i; i < n; ++i) {
            Leg calldata l = r.legs[i];
            if (l.pool == r.flashPool || l.pool == address(0)) revert BadRoute(); // flash pool is locked
            if (!allowedToken[l.tokenIn]) revert NotWhitelisted(l.tokenIn);
            if (!allowedToken[l.tokenOut]) revert NotWhitelisted(l.tokenOut);
            if (i + 1 < n && l.tokenOut != r.legs[i + 1].tokenIn) revert BadRoute();
        }
    }

    function _runLegs(Route memory r) internal {
        uint256 amt = r.amount;
        for (uint256 i; i < r.legs.length; ++i) {
            Leg memory l = r.legs[i];
            amt = l.kind == Kind.PANCAKE_V3 ? _swapV3(l, amt) : _swapV2(l, amt);
        }
    }

    function _settle(Route memory r, uint256 repay) internal {
        uint256 bal = IERC20(r.borrowToken).balanceOf(address(this));
        // The core guarantee: unprofitable trades revert atomically.
        if (bal < repay + r.minProfit) revert NoProfit();
        _safeTransfer(r.borrowToken, msg.sender, repay);
    }

    function _swapV2(Leg memory l, uint256 amountIn) internal returns (uint256 received) {
        IV2Pair pair = IV2Pair(l.pool);
        address t0 = pair.token0();
        address t1 = pair.token1();
        bool zeroForOne = l.tokenIn == t0;
        if (zeroForOne ? t1 != l.tokenOut : (t1 != l.tokenIn || t0 != l.tokenOut)) revert BadRoute();

        (uint112 r0, uint112 r1, ) = pair.getReserves();
        uint256 rin;
        uint256 rout;
        if (zeroForOne) {
            (rin, rout) = (r0, r1);
        } else {
            (rin, rout) = (r1, r0);
        }

        _safeTransfer(l.tokenIn, l.pool, amountIn);
        uint256 actualIn = IERC20(l.tokenIn).balanceOf(l.pool) - rin;
        if (actualIn * 10000 < amountIn * (10000 - MAX_TAX_BPS)) revert TransferTax();

        uint256 out;
        if (l.kind == Kind.PANCAKE_V2) {
            out = (actualIn * 9975 * rout) / (rin * 10000 + actualIn * 9975);
        } else if (l.kind == Kind.BISWAP_V2) {
            uint256 f = 1000 - IBiswapPair(l.pool).swapFee();
            out = (actualIn * f * rout) / (rin * 1000 + actualIn * f);
        } else {
            out = ISolidlyPair(l.pool).getAmountOut(actualIn, l.tokenIn);
        }
        if (out == 0) revert NoProfit();

        uint256 before = IERC20(l.tokenOut).balanceOf(address(this));
        pair.swap(zeroForOne ? 0 : out, zeroForOne ? out : 0, address(this), "");
        received = IERC20(l.tokenOut).balanceOf(address(this)) - before;
        if (received * 10000 < out * (10000 - MAX_TAX_BPS)) revert TransferTax();
    }

    function _swapV3(Leg memory l, uint256 amountIn) internal returns (uint256 received) {
        IV3Pool pool = IV3Pool(l.pool);
        address t0 = pool.token0();
        address t1 = pool.token1();
        bool zeroForOne = l.tokenIn == t0;
        if (zeroForOne ? t1 != l.tokenOut : (t1 != l.tokenIn || t0 != l.tokenOut)) revert BadRoute();

        uint256 before = IERC20(l.tokenOut).balanceOf(address(this));
        _swapPool = l.pool;
        (int256 a0, int256 a1) = pool.swap(
            address(this),
            zeroForOne,
            int256(amountIn),
            zeroForOne ? MIN_SQRT_RATIO + 1 : MAX_SQRT_RATIO - 1,
            abi.encode(l.tokenIn)
        );
        _swapPool = address(0);
        uint256 expected = uint256(-(zeroForOne ? a1 : a0));
        received = IERC20(l.tokenOut).balanceOf(address(this)) - before;
        if (received * 10000 < expected * (10000 - MAX_TAX_BPS)) revert TransferTax();
    }

    /// Works with tokens that return bool and tokens that return nothing.
    function _safeTransfer(address token, address to, uint256 amount) internal {
        (bool ok, bytes memory ret) = token.call(abi.encodeWithSelector(bytes4(0xa9059cbb), to, amount));
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TransferFailed();
    }
}
