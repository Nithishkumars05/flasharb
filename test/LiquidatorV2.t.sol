// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test} from "forge-std/Test.sol";
import {LiquidatorV2, ISwapRouter02V, MarketParams} from "../contracts/LiquidatorV2.sol";

/*
 * Offline tests for LiquidatorV2: no RPC, no fork, no money. Run:
 *     forge test --match-path test/LiquidatorV2.t.sol -vv
 *
 * Every outside contract (tokens, WETH, Aave pool, Morpho, Uniswap router) is a small mock, so these tests check
 * OUR contract's rules: who may do what, where the money goes, the 20% refill cap, the gas-wallet cap,
 * pause, stale-block and profit checks. Real Base behaviour is checked separately by the fork replay test.
 *
 * Scenario used in most tests: flash-borrow 1,000 USDC, Aave gives 1,050 COLL (5% bonus), the router swaps
 * COLL -> USDC 1:1, so after repaying 1,000 the win is 50 USDC.
 */

contract MockToken {
    string public symbol;
    uint8 public constant decimals = 18;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    constructor(string memory s) {
        symbol = s;
    }

    function mint(address to, uint256 a) external {
        balanceOf[to] += a;
    }

    function approve(address s, uint256 a) external returns (bool) {
        allowance[msg.sender][s] = a;
        return true;
    }

    function transfer(address to, uint256 a) external returns (bool) {
        _move(msg.sender, to, a);
        return true;
    }

    function transferFrom(address f, address to, uint256 a) external returns (bool) {
        uint256 al = allowance[f][msg.sender];
        require(al >= a, "allowance");
        allowance[f][msg.sender] = al - a;
        _move(f, to, a);
        return true;
    }

    function _move(address f, address to, uint256 a) internal {
        require(balanceOf[f] >= a, "balance");
        balanceOf[f] -= a;
        balanceOf[to] += a;
    }
}

contract MockWETH is MockToken {
    constructor() MockToken("WETH") {}

    function withdraw(uint256 a) external {
        require(balanceOf[msg.sender] >= a, "balance");
        balanceOf[msg.sender] -= a;
        (bool ok,) = msg.sender.call{value: a}("");
        require(ok, "eth send");
    }

    receive() external payable {}
}

interface IMorphoCb {
    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external;
}

interface IAaveCb {
    function executeOperation(address asset, uint256 amount, uint256 premium, address initiator, bytes calldata params)
        external
        returns (bool);
}

interface IMorphoLiqCb {
    function onMorphoLiquidate(uint256 repaidAssets, bytes calldata data) external;
}

contract MockMorpho {
    function flashLoan(address token, uint256 assets, bytes calldata data) external {
        MockToken(token).transfer(msg.sender, assets);
        IMorphoCb(msg.sender).onMorphoFlashLoan(assets, data);
        MockToken(token).transferFrom(msg.sender, address(this), assets);
    }

    /// Like Morpho Blue: collateral out first, then the callback, then the repayment is pulled.
    /// Mock rule: 5% incentive, collateral priced 1:1 with the loan token, 1 share = 1 asset.
    function liquidate(MarketParams memory m, address, uint256 seizedAssets, uint256 repaidShares, bytes calldata data)
        external
        returns (uint256 seized, uint256 repaid)
    {
        require((seizedAssets == 0) != (repaidShares == 0), "inconsistent input");
        if (seizedAssets > 0) {
            seized = seizedAssets;
            repaid = seizedAssets * 10_000 / 10_500;
        } else {
            repaid = repaidShares;
            seized = repaidShares * 10_500 / 10_000;
        }
        MockToken(m.collateralToken).transfer(msg.sender, seized);
        if (data.length > 0) IMorphoLiqCb(msg.sender).onMorphoLiquidate(repaid, data);
        MockToken(m.loanToken).transferFrom(msg.sender, address(this), repaid);
    }
}

contract MockAavePool {
    address public collateralToken;
    uint256 public bonusBps = 10_500; // 5% liquidation bonus, collateral priced 1:1 with debt

    function setCollateral(address c) external {
        collateralToken = c;
    }

    function flashLoanSimple(address receiver, address asset, uint256 amount, bytes calldata params, uint16) external {
        uint256 premium = amount * 5 / 10_000; // 0.05%
        MockToken(asset).transfer(receiver, amount);
        require(IAaveCb(receiver).executeOperation(asset, amount, premium, msg.sender, params), "op");
        MockToken(asset).transferFrom(receiver, address(this), amount + premium);
    }

    function liquidationCall(address collateral, address debt, address, uint256 debtToCover, bool) external {
        MockToken(debt).transferFrom(msg.sender, address(this), debtToCover);
        MockToken(collateral).transfer(msg.sender, debtToCover * bonusBps / 10_000);
    }
}

contract MockRouter {
    mapping(address => uint256) public rateBps; // output per input, by output token (10_000 = 1:1)

    function setRate(address tokenOut, uint256 bps) external {
        rateBps[tokenOut] = bps;
    }

    function exactInputSingle(ISwapRouter02V.ExactInputSingleParams calldata p) external payable returns (uint256 out) {
        out = _swap(p.tokenIn, p.tokenOut, p.amountIn, p.amountOutMinimum, p.recipient);
    }

    function exactInput(ISwapRouter02V.ExactInputParams calldata p) external payable returns (uint256 out) {
        bytes memory path = p.path;
        address a;
        address b;
        assembly {
            a := shr(96, mload(add(path, 32)))
            b := shr(96, mload(add(add(path, 32), sub(mload(path), 20))))
        }
        out = _swap(a, b, p.amountIn, p.amountOutMinimum, p.recipient);
    }

    function _swap(address tin, address tout, uint256 amt, uint256 minOut, address to) internal returns (uint256 out) {
        MockToken(tin).transferFrom(msg.sender, address(this), amt);
        out = amt * rateBps[tout] / 10_000;
        require(out >= minOut, "slippage");
        MockToken(tout).transfer(to, out);
    }
}

contract LiquidatorV2Test is Test {
    LiquidatorV2 liq;
    MockToken usdc;
    MockToken coll;
    MockWETH weth;
    MockMorpho morpho;
    MockAavePool pool;
    MockRouter router;

    address cold = makeAddr("cold-owner");
    address hot = makeAddr("hot-executor");
    address stranger = makeAddr("stranger");

    uint256 constant CAP = 0.03 ether;

    function setUp() public {
        usdc = new MockToken("USDC");
        coll = new MockToken("COLL");
        weth = new MockWETH();
        morpho = new MockMorpho();
        pool = new MockAavePool();
        router = new MockRouter();
        pool.setCollateral(address(coll));

        usdc.mint(address(morpho), 1e24);
        usdc.mint(address(pool), 1e24);
        coll.mint(address(pool), 1e24);
        coll.mint(address(morpho), 1e24);
        usdc.mint(address(router), 1e24);
        weth.mint(address(router), 1e24);
        vm.deal(address(weth), 1e24); // ETH backing for WETH.withdraw

        router.setRate(address(usdc), 10_000); // COLL -> USDC 1:1
        router.setRate(address(weth), 5);      // USDC -> WETH: 10 USDC = 0.005 WETH

        liq = new LiquidatorV2(cold, hot, address(pool), address(morpho), address(router), address(weth), CAP);
        vm.deal(hot, 0.01 ether);
    }

    function _p() internal view returns (LiquidatorV2.Liq memory p) {
        p = LiquidatorV2.Liq({
            source: LiquidatorV2.Source.MORPHO,
            route: LiquidatorV2.Route.UNI_SINGLE,
            collateral: address(coll),
            debt: address(usdc),
            user: address(0xBEEF),
            debtToCover: 1_000e18,
            uniFee: 500,
            aeroTickSpacing: 0,
            path: "",
            minSwapOut: 1_000e18,
            minProfit: 1e18,
            maxBlock: block.number + 2,
            refillIn: 0,
            refillFee: 500,
            refillMinWeth: 0
        });
    }

    function _assertEmpty() internal view {
        assertEq(usdc.balanceOf(address(liq)), 0, "usdc left in contract");
        assertEq(coll.balanceOf(address(liq)), 0, "coll left in contract");
        assertEq(weth.balanceOf(address(liq)), 0, "weth left in contract");
        assertEq(address(liq).balance, 0, "eth left in contract");
    }

    // ---------------------------------------------------------------- money goes to the right place
    function test_Morpho_WinGoesToOwner() public {
        vm.prank(hot);
        uint256 got = liq.liquidate(_p());
        assertEq(got, 50e18);
        assertEq(usdc.balanceOf(cold), 50e18, "owner gets the whole win");
        assertEq(hot.balance, 0.01 ether, "no refill asked, executor unchanged");
        _assertEmpty();
    }

    function test_Aave_PaysPremium() public {
        LiquidatorV2.Liq memory p = _p();
        p.source = LiquidatorV2.Source.AAVE;
        vm.prank(hot);
        liq.liquidate(p);
        assertEq(usdc.balanceOf(cold), 49.5e18, "50 win minus 0.5 Aave fee");
        _assertEmpty();
    }

    function test_UniPath_Works() public {
        LiquidatorV2.Liq memory p = _p();
        p.route = LiquidatorV2.Route.UNI_PATH;
        p.path = abi.encodePacked(address(coll), uint24(500), address(weth), uint24(500), address(usdc));
        vm.prank(hot);
        liq.liquidate(p);
        assertEq(usdc.balanceOf(cold), 50e18);
        _assertEmpty();
    }

    function test_UniPath_WrongEnds_Reverts() public {
        LiquidatorV2.Liq memory p = _p();
        p.route = LiquidatorV2.Route.UNI_PATH;
        p.path = abi.encodePacked(address(weth), uint24(500), address(usdc)); // does not start at the collateral
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.BadParams.selector);
        liq.liquidate(p);
    }

    function test_Aero_OffUntilOwnerSetsRouter() public {
        LiquidatorV2.Liq memory p = _p();
        p.route = LiquidatorV2.Route.AERO_SINGLE;
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.BadParams.selector);
        liq.liquidate(p);
    }

    // ---------------------------------------------------------------- gas refill rules
    function test_Refill_SendsEthToExecutor() public {
        LiquidatorV2.Liq memory p = _p();
        p.refillIn = 10e18; // exactly 20% of the 50 win
        vm.prank(hot);
        uint256 got = liq.liquidate(p);
        assertEq(hot.balance, 0.015 ether, "executor topped up by 0.005 ETH");
        assertEq(got, 40e18);
        assertEq(usdc.balanceOf(cold), 40e18, "owner gets the other 80%");
        _assertEmpty();
    }

    function test_Refill_Above20Percent_Reverts() public {
        LiquidatorV2.Liq memory p = _p();
        p.refillIn = 10e18 + 1;
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.RefillTooBig.selector);
        liq.liquidate(p);
    }

    function test_Refill_SkippedWhenExecutorFull() public {
        vm.deal(hot, CAP);
        LiquidatorV2.Liq memory p = _p();
        p.refillIn = 10e18;
        vm.prank(hot);
        liq.liquidate(p);
        assertEq(hot.balance, CAP, "no top-up above the cap");
        assertEq(usdc.balanceOf(cold), 50e18, "whole win to owner");
        _assertEmpty();
    }

    function test_Refill_CappedToRoomLeft() public {
        vm.deal(hot, 0.028 ether); // only 0.002 ETH of room
        LiquidatorV2.Liq memory p = _p();
        p.refillIn = 10e18; // buys 0.005 WETH
        vm.prank(hot);
        liq.liquidate(p);
        assertEq(hot.balance, CAP, "filled exactly to the cap");
        assertEq(weth.balanceOf(cold), 0.003 ether, "extra WETH goes to owner");
        assertEq(usdc.balanceOf(cold), 40e18);
        _assertEmpty();
    }

    // ---------------------------------------------------------------- who may do what
    function test_OnlyExecutorCanLiquidate() public {
        vm.prank(cold);
        vm.expectRevert(LiquidatorV2.NotExecutor.selector);
        liq.liquidate(_p());
        vm.prank(stranger);
        vm.expectRevert(LiquidatorV2.NotExecutor.selector);
        liq.liquidate(_p());
    }

    function test_ExecutorCannotTouchSettingsOrFunds() public {
        vm.startPrank(hot);
        vm.expectRevert(LiquidatorV2.NotOwner.selector);
        liq.setExecutor(stranger);
        vm.expectRevert(LiquidatorV2.NotOwner.selector);
        liq.setPaused(false);
        vm.expectRevert(LiquidatorV2.NotOwner.selector);
        liq.setMaxExecutorBalance(100 ether);
        vm.expectRevert(LiquidatorV2.NotOwner.selector);
        liq.rescue(address(usdc));
        vm.expectRevert(LiquidatorV2.NotOwner.selector);
        liq.proposeOwner(hot);
        vm.stopPrank();
    }

    function test_RescueOnlyPaysOwner() public {
        usdc.mint(address(liq), 7e18);
        vm.prank(cold);
        liq.rescue(address(usdc));
        assertEq(usdc.balanceOf(cold), 7e18);
    }

    function test_OwnerCanRotateExecutor() public {
        vm.prank(cold);
        liq.setExecutor(stranger);
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.NotExecutor.selector);
        liq.liquidate(_p());
    }

    function test_TwoStepOwnerChange() public {
        vm.prank(cold);
        liq.proposeOwner(stranger);
        assertEq(liq.owner(), cold, "not changed until accepted");
        vm.prank(stranger);
        liq.acceptOwner();
        assertEq(liq.owner(), stranger);
    }

    function test_Constructor_RejectsSameKeyForBoth() public {
        vm.expectRevert(LiquidatorV2.BadParams.selector);
        new LiquidatorV2(cold, cold, address(pool), address(morpho), address(router), address(weth), CAP);
    }

    // ---------------------------------------------------------------- safety checks
    function test_Paused_Blocks() public {
        vm.prank(cold);
        liq.setPaused(true);
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.IsPaused.selector);
        liq.liquidate(_p());
    }

    function test_Stale_Reverts() public {
        LiquidatorV2.Liq memory p = _p();
        vm.roll(block.number + 10);
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.Stale.selector);
        liq.liquidate(p);
    }

    function test_NotEnoughProfit_Reverts() public {
        LiquidatorV2.Liq memory p = _p();
        p.minProfit = 51e18;
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.NoProfit.selector);
        liq.liquidate(p);
    }

    function test_SlippageFloor_Reverts() public {
        LiquidatorV2.Liq memory p = _p();
        p.minSwapOut = 1_051e18;
        vm.prank(hot);
        vm.expectRevert(bytes("slippage"));
        liq.liquidate(p);
    }

    function test_FakeCallback_Reverts() public {
        vm.prank(stranger);
        vm.expectRevert(LiquidatorV2.BadCaller.selector);
        liq.onMorphoFlashLoan(1, abi.encode(_p()));
        vm.prank(address(pool));
        vm.expectRevert(LiquidatorV2.BadCaller.selector);
        liq.executeOperation(address(usdc), 1, 0, address(liq), abi.encode(_p()));
    }

    function test_RandomEthRejected() public {
        vm.deal(stranger, 1 ether);
        vm.prank(stranger);
        (bool ok,) = address(liq).call{value: 1 ether}("");
        assertFalse(ok, "contract must refuse ETH from anyone but WETH");
    }

    // ---------------------------------------------------------------- Morpho Blue liquidations (v2.1)
    function _mp() internal view returns (LiquidatorV2.MLiq memory p) {
        p = LiquidatorV2.MLiq({
            market: MarketParams({
                loanToken: address(usdc),
                collateralToken: address(coll),
                oracle: address(0x0A),
                irm: address(0x0B),
                lltv: 0.86e18
            }),
            user: address(0xBEEF),
            seizedAssets: 0,
            repaidShares: 1_000e18,
            route: LiquidatorV2.Route.UNI_SINGLE,
            uniFee: 500,
            aeroTickSpacing: 0,
            path: "",
            minSwapOut: 1_000e18,
            minProfit: 1e18,
            maxBlock: block.number + 2,
            refillIn: 0,
            refillFee: 500,
            refillMinWeth: 0
        });
    }

    function test_MorphoLiq_WinGoesToOwner() public {
        vm.prank(hot);
        uint256 got = liq.liquidateMorpho(_mp());
        assertEq(got, 50e18, "1,050 seized, sold 1:1, 1,000 repaid");
        assertEq(usdc.balanceOf(cold), 50e18);
        _assertEmpty();
    }

    function test_MorphoLiq_BySeizedAssets() public {
        LiquidatorV2.MLiq memory p = _mp();
        p.repaidShares = 0;
        p.seizedAssets = 1_050e18;
        vm.prank(hot);
        liq.liquidateMorpho(p);
        assertEq(usdc.balanceOf(cold), 50e18);
        _assertEmpty();
    }

    function test_MorphoLiq_BothOrNeitherAmount_Reverts() public {
        LiquidatorV2.MLiq memory p = _mp();
        p.seizedAssets = 1e18; // both set
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.BadParams.selector);
        liq.liquidateMorpho(p);
        p.seizedAssets = 0;
        p.repaidShares = 0; // neither set
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.BadParams.selector);
        liq.liquidateMorpho(p);
    }

    function test_MorphoLiq_UniPath() public {
        LiquidatorV2.MLiq memory p = _mp();
        p.route = LiquidatorV2.Route.UNI_PATH;
        p.path = abi.encodePacked(address(coll), uint24(500), address(weth), uint24(500), address(usdc));
        vm.prank(hot);
        liq.liquidateMorpho(p);
        assertEq(usdc.balanceOf(cold), 50e18);
        _assertEmpty();
    }

    function test_MorphoLiq_Refill() public {
        LiquidatorV2.MLiq memory p = _mp();
        p.refillIn = 10e18;
        vm.prank(hot);
        uint256 got = liq.liquidateMorpho(p);
        assertEq(hot.balance, 0.015 ether, "executor topped up");
        assertEq(got, 40e18);
        _assertEmpty();
    }

    function test_MorphoLiq_RefillAbove20Percent_Reverts() public {
        LiquidatorV2.MLiq memory p = _mp();
        p.refillIn = 10e18 + 1;
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.RefillTooBig.selector);
        liq.liquidateMorpho(p);
    }

    function test_MorphoLiq_NotEnoughProfit_Reverts() public {
        LiquidatorV2.MLiq memory p = _mp();
        p.minProfit = 51e18;
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.NoProfit.selector);
        liq.liquidateMorpho(p);
    }

    function test_MorphoLiq_OnlyExecutor() public {
        vm.prank(stranger);
        vm.expectRevert(LiquidatorV2.NotExecutor.selector);
        liq.liquidateMorpho(_mp());
        vm.prank(cold);
        vm.expectRevert(LiquidatorV2.NotExecutor.selector);
        liq.liquidateMorpho(_mp());
    }

    function test_MorphoLiq_PausedAndStale() public {
        vm.prank(cold);
        liq.setPaused(true);
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.IsPaused.selector);
        liq.liquidateMorpho(_mp());
        vm.prank(cold);
        liq.setPaused(false);
        LiquidatorV2.MLiq memory p = _mp();
        vm.roll(block.number + 10);
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.Stale.selector);
        liq.liquidateMorpho(p);
    }

    function test_MorphoLiq_FakeCallback_Reverts() public {
        vm.prank(stranger);
        vm.expectRevert(LiquidatorV2.BadCaller.selector);
        liq.onMorphoLiquidate(1, abi.encode(_mp()));
        vm.prank(address(morpho)); // even Morpho itself, outside our own liquidation
        vm.expectRevert(LiquidatorV2.BadCaller.selector);
        liq.onMorphoLiquidate(1, abi.encode(_mp()));
    }

    function test_MorphoLiq_MorphoOff_Reverts() public {
        vm.prank(cold);
        liq.setMorpho(address(0));
        vm.prank(hot);
        vm.expectRevert(LiquidatorV2.BadParams.selector);
        liq.liquidateMorpho(_mp());
    }
}
