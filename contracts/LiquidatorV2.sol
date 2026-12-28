// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/*
 * LiquidatorV2 — Base Aave V3 liquidations, the version meant for real money.
 *
 * What changed from LiquidatorL2 (v1):
 *   1. Two keys. OWNER = your cold MetaMask wallet (never on a server). EXECUTOR = the hot key on the server.
 *      The executor can ONLY call liquidate(). It cannot change settings, withdraw, or redirect profits.
 *      Every profit is sent to the owner inside the same transaction; the contract keeps nothing between trades.
 *   2. Gas refill from wins. When the bot asks, up to 20% of a win (MAX_REFILL_BPS, hard-coded) is converted to ETH
 *      and sent to the executor, but never above maxExecutorBalance (default 0.03 ETH). So the hot wallet tops
 *      itself up from profits and can never hold more than a small, capped amount.
 *   3. More swap routes for the seized collateral: Uniswap V3 single pool, Uniswap V3 multi-hop path,
 *      and Aerodrome Slipstream (off until the owner sets its router address after verifying it on Basescan).
 *   4. Pause switch (owner only), two-step owner change, executor rotation, rescue of stray tokens (to owner only).
 *   5. (v2.1) Morpho Blue liquidations: liquidateMorpho(). Morpho hands over the seized collateral first and calls
 *      back onMorphoLiquidate(), where we swap it to the loan token; Morpho then pulls the repayment. No flash loan,
 *      no fee. Same rules as Aave trades: executor only, pause, stale-block, minimum profit, capped refill,
 *      everything swept to the owner in the same transaction.
 *
 * Unchanged safety model: flash callbacks are accepted only from the lender this contract just called;
 * approvals are exact and reset to zero; a stale-block check; an atomic minimum-profit check;
 * if anything is unprofitable the whole transaction reverts and only the executor's gas is spent.
 *
 * Worst case if the server (executor key) is hacked: the attacker can waste the capped gas wallet and could steer
 * future liquidation bonuses through bad swap routes. They cannot touch the owner wallet or past profits.
 * Fix = owner calls setExecutor(newKey) or setPaused(true) from MetaMask.
 *
 * Storage slots (used by the bot's shadow-mode state override, keep this order):
 *   0 owner, 1 executor, 2 _lender, 3 aavePool, 4 morpho, 5 uniRouter, 6 aeroRouter, 7 weth,
 *   8 maxExecutorBalance, 9 paused (+ pendingOwner packed after it), then _inMorphoLiq
 */

interface IERC20V {
    function balanceOf(address) external view returns (uint256);
}

interface IWETHV {
    function withdraw(uint256) external;
}

interface IAavePoolV {
    function flashLoanSimple(address receiver, address asset, uint256 amount, bytes calldata params, uint16 referral)
        external;
    function liquidationCall(address collateral, address debt, address user, uint256 debtToCover, bool receiveAToken)
        external;
}

/// Morpho Blue market identity (same field order as Morpho's MarketParams).
struct MarketParams {
    address loanToken;
    address collateralToken;
    address oracle;
    address irm;
    uint256 lltv;
}

interface IMorphoV {
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
    function liquidate(
        MarketParams memory marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        bytes calldata data
    ) external returns (uint256, uint256);
}

interface ISwapRouter02V {
    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        uint24 fee;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 sqrtPriceLimitX96;
    }

    struct ExactInputParams {
        bytes path;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
    }

    function exactInputSingle(ExactInputSingleParams calldata params) external payable returns (uint256 amountOut);
    function exactInput(ExactInputParams calldata params) external payable returns (uint256 amountOut);
}

/// Aerodrome Slipstream (concentrated liquidity) router. Verify the address AND this struct on Basescan before enabling.
interface IAeroCLRouterV {
    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        int24 tickSpacing;
        address recipient;
        uint256 deadline;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 sqrtPriceLimitX96;
    }

    function exactInputSingle(ExactInputSingleParams calldata params) external payable returns (uint256 amountOut);
}

contract LiquidatorV2 {
    enum Source {
        MORPHO, // 0% flash-loan fee
        AAVE    // 0.05% flash-loan fee
    }

    enum Route {
        UNI_SINGLE, // Uniswap V3, one pool (uniFee)
        UNI_PATH,   // Uniswap V3, multi-hop (path: collateral, fee, token, fee, ..., debt)
        AERO_SINGLE // Aerodrome Slipstream, one pool (aeroTickSpacing)
    }

    struct Liq {
        Source source;
        Route route;
        address collateral;
        address debt;
        address user;
        uint256 debtToCover;   // flash-borrowed in the debt token
        uint24 uniFee;         // UNI_SINGLE: 100 / 500 / 3000 / 10000
        int24 aeroTickSpacing; // AERO_SINGLE
        bytes path;            // UNI_PATH
        uint256 minSwapOut;    // slippage floor for collateral -> debt
        uint256 minProfit;     // in debt-token units, checked after repaying the flash loan
        uint256 maxBlock;      // transaction is void after this block
        uint256 refillIn;      // debt-token amount to turn into ETH for the executor (0 = no refill)
        uint24 refillFee;      // Uniswap V3 fee tier debt -> WETH (ignored when debt is WETH)
        uint256 refillMinWeth; // slippage floor for the refill swap
    }

    /// A Morpho Blue liquidation. Exactly one of seizedAssets / repaidShares must be non-zero (Morpho's rule).
    struct MLiq {
        MarketParams market;
        address user;
        uint256 seizedAssets;  // collateral to take (partial, or all of it when the loan is under water)
        uint256 repaidShares;  // or: borrow shares to repay (full repayment)
        Route route;
        uint24 uniFee;
        int24 aeroTickSpacing;
        bytes path;
        uint256 minSwapOut;
        uint256 minProfit;     // in loan-token units
        uint256 maxBlock;
        uint256 refillIn;
        uint24 refillFee;
        uint256 refillMinWeth;
    }

    uint256 public constant MAX_REFILL_BPS = 2000; // refill can never exceed 20% of a win

    address public owner;              // slot 0
    address public executor;           // slot 1
    address private _lender;           // slot 2
    IAavePoolV public aavePool;        // slot 3
    IMorphoV public morpho;            // slot 4
    ISwapRouter02V public uniRouter;   // slot 5
    IAeroCLRouterV public aeroRouter;  // slot 6
    address public weth;               // slot 7
    uint256 public maxExecutorBalance; // slot 8
    bool public paused;                // slot 9
    address public pendingOwner;       // packed with paused
    bool private _inMorphoLiq;         // true only while our own Morpho liquidation is running

    error NotOwner();
    error NotExecutor();
    error IsPaused();
    error BadCaller();
    error BadParams();
    error Stale();
    error NothingSeized();
    error NoProfit();
    error RefillTooBig();
    error CallFailed();

    event Liquidated(address indexed user, address collateral, address debt, uint256 profitToOwner, uint256 refillEth);
    event ExecutorSet(address executor);
    event PausedSet(bool paused);
    event OwnerProposed(address pendingOwner);
    event OwnerChanged(address owner);
    event Setting(string what, uint256 value, address addr);

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    modifier onlyExecutor() {
        if (msg.sender != executor) revert NotExecutor();
        _;
    }

    constructor(
        address owner_,
        address executor_,
        address aavePool_,
        address morpho_,
        address uniRouter_,
        address weth_,
        uint256 maxExecutorBalance_
    ) {
        if (owner_ == address(0) || executor_ == address(0) || owner_ == executor_) revert BadParams();
        if (aavePool_ == address(0) || uniRouter_ == address(0) || weth_ == address(0)) revert BadParams();
        owner = owner_;
        executor = executor_;
        aavePool = IAavePoolV(aavePool_);
        morpho = IMorphoV(morpho_); // address(0) disables the Morpho source
        uniRouter = ISwapRouter02V(uniRouter_);
        weth = weth_;
        maxExecutorBalance = maxExecutorBalance_;
    }

    /// Only WETH may send ETH here (when refills unwrap WETH).
    receive() external payable {
        if (msg.sender != weth) revert BadCaller();
    }

    // ------------------------------------------------------------ owner controls (cold wallet)
    function setExecutor(address e) external onlyOwner {
        if (e == address(0) || e == owner) revert BadParams();
        executor = e;
        emit ExecutorSet(e);
    }

    function setPaused(bool p) external onlyOwner {
        paused = p;
        emit PausedSet(p);
    }

    function setMaxExecutorBalance(uint256 v) external onlyOwner {
        maxExecutorBalance = v;
        emit Setting("maxExecutorBalance", v, address(0));
    }

    function setAeroRouter(address r) external onlyOwner {
        aeroRouter = IAeroCLRouterV(r); // address(0) switches Aerodrome off
        emit Setting("aeroRouter", 0, r);
    }

    function setUniRouter(address r) external onlyOwner {
        if (r == address(0)) revert BadParams();
        uniRouter = ISwapRouter02V(r);
        emit Setting("uniRouter", 0, r);
    }

    function setMorpho(address m) external onlyOwner {
        morpho = IMorphoV(m);
        emit Setting("morpho", 0, m);
    }

    function proposeOwner(address o) external onlyOwner {
        pendingOwner = o;
        emit OwnerProposed(o);
    }

    function acceptOwner() external {
        if (msg.sender != pendingOwner || msg.sender == address(0)) revert NotOwner();
        if (msg.sender == executor) revert BadParams();
        owner = msg.sender;
        pendingOwner = address(0);
        emit OwnerChanged(msg.sender);
    }

    /// Sends any token stuck in the contract to the owner (never anywhere else).
    function rescue(address token) external onlyOwner {
        _sweep(token);
    }

    function rescueEth() external onlyOwner {
        (bool ok,) = payable(owner).call{value: address(this).balance}("");
        if (!ok) revert CallFailed();
    }

    // ------------------------------------------------------------ the one thing the executor can do
    function liquidate(Liq calldata p) external onlyExecutor returns (uint256 profitToOwner) {
        if (paused) revert IsPaused();
        if (block.number > p.maxBlock) revert Stale();
        if (p.user == address(0) || p.debtToCover == 0) revert BadParams();

        bytes memory data = abi.encode(p);
        if (p.source == Source.MORPHO) {
            if (address(morpho) == address(0)) revert BadParams();
            _lender = address(morpho);
            morpho.flashLoan(p.debt, p.debtToCover, data);
        } else {
            _lender = address(aavePool);
            aavePool.flashLoanSimple(address(this), p.debt, p.debtToCover, data, 0);
        }
        _lender = address(0);

        // Everything left in the debt token after repaying the flash loan is profit.
        uint256 profit = IERC20V(p.debt).balanceOf(address(this));
        if (profit < p.minProfit || profit == 0) revert NoProfit();

        uint256 refillEth;
        if (p.refillIn > 0) {
            if (p.refillIn * 10_000 > profit * MAX_REFILL_BPS) revert RefillTooBig();
            if (executor.balance < maxExecutorBalance) refillEth = _refill(p.debt, p.refillIn, p.refillFee, p.refillMinWeth);
        }

        // Sweep everything to the owner: the contract holds nothing between trades.
        profitToOwner = IERC20V(p.debt).balanceOf(address(this));
        _sweep(p.debt);
        _sweep(p.collateral);
        _sweep(weth);
        emit Liquidated(p.user, p.collateral, p.debt, profitToOwner, refillEth);
    }

    /// Morpho Blue liquidation: no flash loan needed (Morpho sends the collateral first, then collects the repayment).
    function liquidateMorpho(MLiq calldata p) external onlyExecutor returns (uint256 profitToOwner) {
        if (paused) revert IsPaused();
        if (block.number > p.maxBlock) revert Stale();
        if (address(morpho) == address(0) || p.user == address(0)) revert BadParams();
        if ((p.seizedAssets == 0) == (p.repaidShares == 0)) revert BadParams();
        address loan = p.market.loanToken;
        address col = p.market.collateralToken;

        _lender = address(morpho);
        _inMorphoLiq = true;
        morpho.liquidate(p.market, p.user, p.seizedAssets, p.repaidShares, abi.encode(p));
        _inMorphoLiq = false;
        _lender = address(0);

        uint256 profit = IERC20V(loan).balanceOf(address(this));
        if (profit < p.minProfit || profit == 0) revert NoProfit();

        uint256 refillEth;
        if (p.refillIn > 0) {
            if (p.refillIn * 10_000 > profit * MAX_REFILL_BPS) revert RefillTooBig();
            if (executor.balance < maxExecutorBalance) refillEth = _refill(loan, p.refillIn, p.refillFee, p.refillMinWeth);
        }

        profitToOwner = IERC20V(loan).balanceOf(address(this));
        _sweep(loan);
        _sweep(col);
        _sweep(weth);
        emit Liquidated(p.user, col, loan, profitToOwner, refillEth);
    }

    /// Called by Morpho in the middle of liquidateMorpho(), after it has sent us the seized collateral.
    function onMorphoLiquidate(uint256 repaidAssets, bytes calldata data) external {
        if (!_inMorphoLiq || msg.sender != _lender || msg.sender != address(morpho)) revert BadCaller();
        MLiq memory p = abi.decode(data, (MLiq));
        address loan = p.market.loanToken;
        address col = p.market.collateralToken;
        if (col != loan) {
            uint256 seized = IERC20V(col).balanceOf(address(this));
            if (seized == 0) revert NothingSeized();
            _swap(col, loan, seized, p.route, p.uniFee, p.aeroTickSpacing, p.path, p.minSwapOut);
        }
        if (IERC20V(loan).balanceOf(address(this)) < repaidAssets + p.minProfit) revert NoProfit();
        _approve(loan, address(morpho), repaidAssets); // Morpho pulls exactly this right after we return
    }

    // ------------------------------------------------------------ flash-loan callbacks
    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (_lender == address(0) || msg.sender != _lender || msg.sender != address(morpho) || _inMorphoLiq) {
            revert BadCaller();
        }
        Liq memory p = abi.decode(data, (Liq));
        _liquidateAndSwap(p);
        _approveRepay(p, assets, address(morpho)); // Morpho pulls `assets` back, 0% fee
    }

    function executeOperation(address asset, uint256 amount, uint256 premium, address initiator, bytes calldata params)
        external
        returns (bool)
    {
        if (_lender == address(0) || msg.sender != _lender || msg.sender != address(aavePool)) revert BadCaller();
        if (initiator != address(this)) revert BadCaller();
        Liq memory p = abi.decode(params, (Liq));
        if (asset != p.debt) revert BadParams();
        _liquidateAndSwap(p);
        _approveRepay(p, amount + premium, address(aavePool)); // Aave pulls amount + 0.05%
        return true;
    }

    // ------------------------------------------------------------ internals
    function _liquidateAndSwap(Liq memory p) internal {
        _approve(p.debt, address(aavePool), p.debtToCover);
        aavePool.liquidationCall(p.collateral, p.debt, p.user, p.debtToCover, false);
        _approve(p.debt, address(aavePool), 0);

        if (p.collateral == p.debt) return;
        uint256 seized = IERC20V(p.collateral).balanceOf(address(this));
        if (seized == 0) revert NothingSeized();
        _swap(p.collateral, p.debt, seized, p.route, p.uniFee, p.aeroTickSpacing, p.path, p.minSwapOut);
    }

    /// Sells `amountIn` of tokenIn for tokenOut on the chosen route (exact approvals, reset to zero after).
    function _swap(
        address tokenIn,
        address tokenOut,
        uint256 amountIn,
        Route route,
        uint24 uniFee,
        int24 aeroTickSpacing,
        bytes memory path,
        uint256 minOut
    ) internal {
        if (route == Route.UNI_SINGLE) {
            _approve(tokenIn, address(uniRouter), amountIn);
            uniRouter.exactInputSingle(
                ISwapRouter02V.ExactInputSingleParams({
                    tokenIn: tokenIn,
                    tokenOut: tokenOut,
                    fee: uniFee,
                    recipient: address(this),
                    amountIn: amountIn,
                    amountOutMinimum: minOut,
                    sqrtPriceLimitX96: 0
                })
            );
            _approve(tokenIn, address(uniRouter), 0);
        } else if (route == Route.UNI_PATH) {
            _checkPath(path, tokenIn, tokenOut);
            _approve(tokenIn, address(uniRouter), amountIn);
            uniRouter.exactInput(
                ISwapRouter02V.ExactInputParams({path: path, recipient: address(this), amountIn: amountIn, amountOutMinimum: minOut})
            );
            _approve(tokenIn, address(uniRouter), 0);
        } else {
            if (address(aeroRouter) == address(0)) revert BadParams();
            _approve(tokenIn, address(aeroRouter), amountIn);
            aeroRouter.exactInputSingle(
                IAeroCLRouterV.ExactInputSingleParams({
                    tokenIn: tokenIn,
                    tokenOut: tokenOut,
                    tickSpacing: aeroTickSpacing,
                    recipient: address(this),
                    deadline: block.timestamp,
                    amountIn: amountIn,
                    amountOutMinimum: minOut,
                    sqrtPriceLimitX96: 0
                })
            );
            _approve(tokenIn, address(aeroRouter), 0);
        }
    }

    function _approveRepay(Liq memory p, uint256 repay, address lender) internal {
        uint256 bal = IERC20V(p.debt).balanceOf(address(this));
        if (bal < repay + p.minProfit) revert NoProfit();
        _approve(p.debt, lender, repay); // the lender's transferFrom uses it up in this transaction
    }

    /// Turns `refillIn` of the debt token into ETH for the executor, capped so the executor never exceeds maxExecutorBalance.
    function _refill(address debt, uint256 refillIn, uint24 refillFee, uint256 refillMinWeth)
        internal
        returns (uint256 ethOut)
    {
        uint256 wethGot;
        if (debt == weth) {
            wethGot = refillIn;
        } else {
            _approve(debt, address(uniRouter), refillIn);
            wethGot = uniRouter.exactInputSingle(
                ISwapRouter02V.ExactInputSingleParams({
                    tokenIn: debt,
                    tokenOut: weth,
                    fee: refillFee,
                    recipient: address(this),
                    amountIn: refillIn,
                    amountOutMinimum: refillMinWeth,
                    sqrtPriceLimitX96: 0
                })
            );
            _approve(debt, address(uniRouter), 0);
        }
        uint256 room = maxExecutorBalance - executor.balance; // > 0, checked by the caller
        ethOut = wethGot < room ? wethGot : room;
        if (ethOut == 0) return 0;
        IWETHV(weth).withdraw(ethOut);
        (bool ok,) = payable(executor).call{value: ethOut}("");
        if (!ok) revert CallFailed();
        // Any WETH not sent to the executor is swept to the owner by liquidate().
    }

    /// Uniswap path must start at the collateral and end at the debt token.
    function _checkPath(bytes memory path, address tokenIn, address tokenOut) internal pure {
        if (path.length < 43) revert BadParams();
        address first;
        address last;
        assembly {
            first := shr(96, mload(add(path, 32)))
            last := shr(96, mload(add(add(path, 32), sub(mload(path), 20))))
        }
        if (first != tokenIn || last != tokenOut) revert BadParams();
    }

    function _sweep(address token) internal {
        uint256 b = IERC20V(token).balanceOf(address(this));
        if (b > 0) _transfer(token, owner, b);
    }

    function _approve(address token, address spender, uint256 amount) internal {
        // USDT-style tokens need a reset to 0 before a new non-zero allowance.
        if (amount != 0) _call(token, abi.encodeWithSelector(bytes4(0x095ea7b3), spender, 0));
        _call(token, abi.encodeWithSelector(bytes4(0x095ea7b3), spender, amount));
    }

    function _transfer(address token, address to, uint256 amount) internal {
        _call(token, abi.encodeWithSelector(bytes4(0xa9059cbb), to, amount));
    }

    function _call(address token, bytes memory data) internal {
        (bool ok, bytes memory ret) = token.call(data);
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert CallFailed();
    }
}
