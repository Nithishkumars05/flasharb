// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/*
 * LiquidatorL2 — Phase 2 pivot module for Arbitrum One / Base.
 *
 * Flash sources : Morpho (0% fee, onMorphoFlashLoan) or Aave V3 flashLoanSimple (0.05%, executeOperation)
 * Action        : Aave V3 liquidationCall(collateral, debt, user, debtToCover, false)
 * Unwind        : Uniswap V3 SwapRouter02.exactInputSingle(collateral -> debt)
 *
 * Same safety model as FlashArbBSC: onlyOwner entry, callbacks only from the expected lender,
 * exact-amount approvals that are reset to zero in the same transaction, atomic profit check,
 * and every balance swept to profitWallet at the end.
 *
 * Addresses are constructor arguments (see script/Deploy.s.sol and bot/config.py) so one
 * contract works on both chains.
 */

interface IERC20L {
    function balanceOf(address) external view returns (uint256);
}

interface IAavePool {
    function flashLoanSimple(address receiver, address asset, uint256 amount, bytes calldata params, uint16 referral)
        external;
    function liquidationCall(address collateral, address debt, address user, uint256 debtToCover, bool receiveAToken)
        external;
}

interface IMorpho {
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
}

interface ISwapRouter02 {
    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        uint24 fee;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 sqrtPriceLimitX96;
    }

    function exactInputSingle(ExactInputSingleParams calldata params) external payable returns (uint256 amountOut);
}

contract LiquidatorL2 {
    enum Source {
        MORPHO, // 0% fee
        AAVE    // 0.05% fee
    }

    struct Liq {
        Source source;
        address collateral;
        address debt;
        address user;
        uint256 debtToCover;  // borrowed via flash loan
        uint24 swapFee;       // Uniswap V3 fee tier for collateral -> debt (100/500/3000/10000)
        uint256 minSwapOut;   // slippage floor from off-chain simulation
        uint256 minProfit;    // in debt-token units
        uint256 maxBlock;
    }

    // Storage (not immutable) so bot/liquidator_l2.py can simulate this contract via eth_call
    // state override before it is deployed. Slot order is read from the forge artifact.
    address public owner;          // slot 0
    address public profitWallet;   // slot 1
    address private _lender;       // slot 2: only caller allowed in flash callbacks
    IAavePool public aavePool;     // slot 3
    IMorpho public morpho;         // slot 4
    ISwapRouter02 public router;   // slot 5

    error NotOwner();
    error BadCaller();
    error Stale();
    error NoProfit();
    error CallFailed();

    event Liquidated(address indexed user, address collateral, address debt, uint256 profit);

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    constructor(address profitWallet_, address aavePool_, address morpho_, address router_) {
        require(profitWallet_ != address(0), "profit wallet = 0");
        owner = msg.sender;
        profitWallet = profitWallet_;
        aavePool = IAavePool(aavePool_);
        morpho = IMorpho(morpho_); // may be address(0) on a chain without Morpho
        router = ISwapRouter02(router_);
    }

    function setProfitWallet(address w) external onlyOwner {
        require(w != address(0), "profit wallet = 0");
        profitWallet = w;
    }

    function rescue(address token) external onlyOwner {
        uint256 b = IERC20L(token).balanceOf(address(this));
        if (b > 0) _call(token, abi.encodeWithSelector(bytes4(0xa9059cbb), profitWallet, b));
    }

    // ---------------------------------------------------------------- entry
    function liquidate(Liq calldata p) external onlyOwner returns (uint256 profit) {
        if (block.number > p.maxBlock) revert Stale();
        bytes memory data = abi.encode(p);
        if (p.source == Source.MORPHO) {
            _lender = address(morpho);
            morpho.flashLoan(p.debt, p.debtToCover, data);
        } else {
            _lender = address(aavePool);
            aavePool.flashLoanSimple(address(this), p.debt, p.debtToCover, data, 0);
        }
        _lender = address(0);

        profit = IERC20L(p.debt).balanceOf(address(this));
        if (profit < p.minProfit) revert NoProfit();
        _transfer(p.debt, profitWallet, profit);
        uint256 leftover = IERC20L(p.collateral).balanceOf(address(this));
        if (leftover > 0) _transfer(p.collateral, profitWallet, leftover);
        emit Liquidated(p.user, p.collateral, p.debt, profit);
    }

    // ---------------------------------------------------------------- callbacks
    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (_lender == address(0) || msg.sender != _lender || msg.sender != address(morpho)) revert BadCaller();
        Liq memory p = abi.decode(data, (Liq));
        _liquidateAndUnwind(p);
        _checkAndApproveRepay(p, assets, address(morpho)); // Morpho pulls `assets` back (0% fee)
    }

    function executeOperation(address asset, uint256 amount, uint256 premium, address initiator, bytes calldata params)
        external
        returns (bool)
    {
        if (_lender == address(0) || msg.sender != _lender || msg.sender != address(aavePool)) revert BadCaller();
        if (initiator != address(this)) revert BadCaller();
        Liq memory p = abi.decode(params, (Liq));
        require(asset == p.debt, "asset");
        _liquidateAndUnwind(p);
        _checkAndApproveRepay(p, amount + premium, address(aavePool)); // Aave pulls amount + 0.05%
        return true;
    }

    // ---------------------------------------------------------------- internals
    function _liquidateAndUnwind(Liq memory p) internal {
        _approve(p.debt, address(aavePool), p.debtToCover);
        aavePool.liquidationCall(p.collateral, p.debt, p.user, p.debtToCover, false);
        _approve(p.debt, address(aavePool), 0);

        if (p.collateral != p.debt) {
            uint256 seized = IERC20L(p.collateral).balanceOf(address(this));
            _approve(p.collateral, address(router), seized);
            router.exactInputSingle(
                ISwapRouter02.ExactInputSingleParams({
                    tokenIn: p.collateral,
                    tokenOut: p.debt,
                    fee: p.swapFee,
                    recipient: address(this),
                    amountIn: seized,
                    amountOutMinimum: p.minSwapOut,
                    sqrtPriceLimitX96: 0
                })
            );
            _approve(p.collateral, address(router), 0);
        }
    }

    function _checkAndApproveRepay(Liq memory p, uint256 repay, address lender) internal {
        uint256 bal = IERC20L(p.debt).balanceOf(address(this));
        if (bal < repay + p.minProfit) revert NoProfit();
        // Exact approval: the lender's transferFrom consumes it back to zero in this tx.
        _approve(p.debt, lender, repay);
    }

    function _approve(address token, address spender, uint256 amount) internal {
        // USDT-style tokens require resetting to 0 before setting a new non-zero value.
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
