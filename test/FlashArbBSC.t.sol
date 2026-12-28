// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test, console2} from "forge-std/Test.sol";
import {FlashArbBSC} from "../contracts/FlashArbBSC.sol";

/*
 * Runs against a fork of live BSC mainnet. Two ways (README, Deliverable 3):
 *   A) forge test --fork-url $BSC_RPC_URL -vvv
 *   B) anvil --fork-url $BSC_RPC_URL   (terminal 1)
 *      forge test --fork-url http://127.0.0.1:8545 -vvv   (terminal 2)
 *
 * The tests create fresh mock tokens and PancakeSwap V2 pairs on the fork, so they do not
 * depend on today's prices of AKE/UAI/Q/BULLA. Flash liquidity comes from the real
 * PancakeSwap WBNB/USDT pools.
 */

interface IPancakeFactory {
    function getPair(address, address) external view returns (address);
    function createPair(address, address) external returns (address);
}

interface IPancakeV3Factory {
    function getPool(address, address, uint24) external view returns (address);
}

interface IPair {
    function mint(address to) external returns (uint256);
}

interface IERC20T {
    function balanceOf(address) external view returns (uint256);
    function transfer(address, uint256) external returns (bool);
}

/// Plain 18-decimal token for building test pools.
contract MockToken {
    string public name;
    string public symbol;
    uint8 public constant decimals = 18;
    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    constructor(string memory n, uint256 supply) {
        name = n;
        symbol = n;
        totalSupply = supply;
        balanceOf[msg.sender] = supply;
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
        allowance[f][msg.sender] -= a;
        _move(f, to, a);
        return true;
    }

    function _move(address f, address to, uint256 a) internal virtual {
        balanceOf[f] -= a;
        balanceOf[to] += a;
    }
}

/// Token that burns 10% of every transfer that is not from the deployer (honeypot-style).
contract TaxToken is MockToken {
    address public immutable deployer;

    constructor(uint256 supply) MockToken("TAX10", supply) {
        deployer = msg.sender;
    }

    function _move(address f, address to, uint256 a) internal override {
        balanceOf[f] -= a;
        uint256 tax = f == deployer ? 0 : a / 10;
        balanceOf[to] += a - tax;
        totalSupply -= tax;
    }
}

contract FlashArbBSCTest is Test {
    address constant WBNB = 0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c;
    address constant USDT = 0x55d398326f99059fF775485246999027B3197955;
    IPancakeFactory constant V2_FACTORY = IPancakeFactory(0xcA143Ce32Fe78f1f7019d7d551a6402fC5350c73);
    IPancakeV3Factory constant V3_FACTORY = IPancakeV3Factory(0x0BFbCF9fa4f9C56B0F40a671Ad40E0805A091865);

    FlashArbBSC arb;
    address profitWallet = makeAddr("profitWallet");
    address attacker = makeAddr("attacker");
    address flashPairV2; // real PancakeSwap V2 WBNB/USDT pair

    function setUp() public {
        // forge test --fork-url ... already forks; this fallback lets `forge test` use BSC_RPC_URL directly.
        if (block.chainid != 56) vm.createSelectFork(vm.envString("BSC_RPC_URL"));
        arb = new FlashArbBSC(profitWallet);
        flashPairV2 = V2_FACTORY.getPair(WBNB, USDT);
        require(flashPairV2 != address(0), "WBNB/USDT pair not found on fork");
    }

    // ------------------------------------------------------------ helpers
    function _pool(address a, address b, uint256 amtA, uint256 amtB) internal returns (address pair) {
        pair = V2_FACTORY.createPair(a, b);
        IERC20T(a).transfer(pair, amtA);
        IERC20T(b).transfer(pair, amtB);
        IPair(pair).mint(address(this));
    }

    /// Triangle WBNB -> A -> B -> WBNB on three fresh PancakeSwap V2 pairs.
    /// bPerWbnbInLastPool sets B's price in the last pool: 500 B per WBNB (0.002 WBNB each) is
    /// mispriced 2x versus the first two pools; 1000 B per WBNB is the fair price.
    function _triangle(address a, address b, uint256 bPerWbnbInLastPool)
        internal
        returns (FlashArbBSC.Leg[] memory legs)
    {
        deal(WBNB, address(this), 1_000 ether);
        address p1 = _pool(WBNB, a, 100 ether, 100_000 ether); // 1 A = 0.001 WBNB
        address p2 = _pool(a, b, 100_000 ether, 100_000 ether); // 1 A = 1 B
        address p3 = _pool(b, WBNB, 100 ether * bPerWbnbInLastPool, 100 ether);
        legs = new FlashArbBSC.Leg[](3);
        legs[0] = FlashArbBSC.Leg(FlashArbBSC.Kind.PANCAKE_V2, p1, WBNB, a);
        legs[1] = FlashArbBSC.Leg(FlashArbBSC.Kind.PANCAKE_V2, p2, a, b);
        legs[2] = FlashArbBSC.Leg(FlashArbBSC.Kind.PANCAKE_V2, p3, b, WBNB);
    }

    function _route(FlashArbBSC.Leg[] memory legs, uint256 amount, uint256 minProfit)
        internal
        view
        returns (FlashArbBSC.Route memory)
    {
        return FlashArbBSC.Route({
            flashFromV3: false,
            flashPool: flashPairV2,
            borrowToken: WBNB,
            amount: amount,
            minProfit: minProfit,
            maxBlock: block.number + 2,
            legs: legs
        });
    }

    function _assertNoIdleFunds(address[] memory tokens) internal view {
        for (uint256 i; i < tokens.length; ++i) {
            assertEq(IERC20T(tokens[i]).balanceOf(address(arb)), 0, "contract holds idle tokens");
        }
    }

    // ------------------------------------------------------------ 1. profitable trade sweeps profit
    function test_1_ProfitableArbitrageSweepsToProfitWallet() public {
        MockToken a = new MockToken("AAA", 1e30);
        MockToken b = new MockToken("BBB", 1e30);
        arb.setTokenAllowed(address(a), true);
        arb.setTokenAllowed(address(b), true);
        FlashArbBSC.Leg[] memory legs = _triangle(address(a), address(b), 500); // B mispriced 2x

        uint256 before = IERC20T(WBNB).balanceOf(profitWallet);
        uint256 profit = arb.execute(_route(legs, 1 ether, 0.1 ether));
        uint256 gained = IERC20T(WBNB).balanceOf(profitWallet) - before;

        console2.log("profit (wei WBNB):", profit);
        assertGt(profit, 0.1 ether, "profit below minProfit");
        assertEq(gained, profit, "profit not swept to profit wallet");
        address[] memory t = new address[](3);
        (t[0], t[1], t[2]) = (WBNB, address(a), address(b));
        _assertNoIdleFunds(t);
    }

    // ------------------------------------------------------------ 2. unprofitable trade reverts, nothing lost
    function test_2_UnprofitableTradeRevertsAtomically() public {
        MockToken a = new MockToken("AAA", 1e30);
        MockToken b = new MockToken("BBB", 1e30);
        arb.setTokenAllowed(address(a), true);
        arb.setTokenAllowed(address(b), true);
        FlashArbBSC.Leg[] memory legs = _triangle(address(a), address(b), 1000); // fair prices: fees make it a loss

        uint256 pairBalBefore = IERC20T(WBNB).balanceOf(flashPairV2);
        vm.expectRevert(FlashArbBSC.NoProfit.selector);
        arb.execute(_route(legs, 1 ether, 0));

        assertEq(IERC20T(WBNB).balanceOf(flashPairV2), pairBalBefore, "lender balance changed");
        assertEq(IERC20T(WBNB).balanceOf(profitWallet), 0, "profit wallet changed");
        assertEq(IERC20T(WBNB).balanceOf(address(arb)), 0, "contract holds WBNB");
    }

    // ------------------------------------------------------------ 3. 10% transfer-tax token is rejected
    function test_3_RejectsTransferTaxToken() public {
        TaxToken tax = new TaxToken(1e30);
        MockToken b = new MockToken("BBB", 1e30);
        arb.setTokenAllowed(address(tax), true); // even if whitelisted by mistake, the tax check catches it
        arb.setTokenAllowed(address(b), true);
        FlashArbBSC.Leg[] memory legs = _triangle(address(tax), address(b), 500); // looks very profitable

        vm.expectRevert(FlashArbBSC.TransferTax.selector);
        arb.execute(_route(legs, 1 ether, 0));
    }

    // ------------------------------------------------------------ 3b. ticker clone (not whitelisted) is rejected
    function test_3b_RejectsNonWhitelistedClone() public {
        MockToken clone = new MockToken("Q", 1e30); // same ticker as Quack AI, different address
        MockToken b = new MockToken("BBB", 1e30);
        arb.setTokenAllowed(address(b), true);
        FlashArbBSC.Leg[] memory legs = _triangle(address(clone), address(b), 500);

        vm.expectRevert(abi.encodeWithSelector(FlashArbBSC.NotWhitelisted.selector, address(clone)));
        arb.execute(_route(legs, 1 ether, 0));
    }

    // ------------------------------------------------------------ 4. callbacks reject outside callers
    function test_4_UnauthorizedCallbacksRevert() public {
        vm.startPrank(attacker);
        vm.expectRevert(FlashArbBSC.BadCaller.selector);
        arb.pancakeCall(address(arb), 1 ether, 0, "");

        vm.expectRevert(FlashArbBSC.BadCaller.selector);
        arb.pancakeV3FlashCallback(0, 0, "");

        vm.expectRevert(FlashArbBSC.BadCaller.selector);
        arb.pancakeV3SwapCallback(1 ether, 0, abi.encode(WBNB));

        FlashArbBSC.Leg[] memory legs = new FlashArbBSC.Leg[](0);
        vm.expectRevert(FlashArbBSC.NotOwner.selector);
        arb.execute(_route(legs, 1 ether, 0));
        vm.stopPrank();

        // Even the real lending pair cannot call in when no trade is in progress.
        vm.prank(flashPairV2);
        vm.expectRevert(FlashArbBSC.BadCaller.selector);
        arb.pancakeCall(address(arb), 1 ether, 0, "");
    }

    // ------------------------------------------------------------ 5. V3 flash source works (extra)
    function test_5_ProfitableArbitrageWithV3FlashSource() public {
        address v3 = _findV3Pool(WBNB, USDT);
        if (v3 == address(0)) {
            console2.log("no PancakeSwap V3 WBNB/USDT pool found; skipping");
            return;
        }
        MockToken a = new MockToken("AAA", 1e30);
        MockToken b = new MockToken("BBB", 1e30);
        arb.setTokenAllowed(address(a), true);
        arb.setTokenAllowed(address(b), true);
        FlashArbBSC.Route memory r = _route(_triangle(address(a), address(b), 500), 1 ether, 0.1 ether);
        r.flashFromV3 = true;
        r.flashPool = v3;
        uint256 profit = arb.execute(r);
        assertGt(profit, 0.1 ether);
        assertEq(IERC20T(WBNB).balanceOf(address(arb)), 0);
    }

    // ------------------------------------------------------------ 6. V3 swap legs execute, then revert on NoProfit (extra)
    function test_6_V3SwapLegsRunAndRevertWhenUnprofitable() public {
        uint24[4] memory tiers = [uint24(100), 500, 2500, 10000];
        uint256 found;
        address[2] memory pools;
        for (uint256 i; i < 4 && found < 2; ++i) {
            address p = V3_FACTORY.getPool(WBNB, USDT, tiers[i]);
            if (p != address(0)) pools[found++] = p;
        }
        if (found < 2) {
            console2.log("need two V3 WBNB/USDT pools; skipping");
            return;
        }
        FlashArbBSC.Leg[] memory legs = new FlashArbBSC.Leg[](2);
        legs[0] = FlashArbBSC.Leg(FlashArbBSC.Kind.PANCAKE_V3, pools[0], WBNB, USDT);
        legs[1] = FlashArbBSC.Leg(FlashArbBSC.Kind.PANCAKE_V3, pools[1], USDT, WBNB);
        // Reaching NoProfit (not BadCaller / BadRoute) proves both V3 swap callbacks paid correctly.
        vm.expectRevert(FlashArbBSC.NoProfit.selector);
        arb.execute(_route(legs, 0.1 ether, 0));
    }

    function _findV3Pool(address x, address y) internal view returns (address) {
        uint24[4] memory tiers = [uint24(100), 500, 2500, 10000];
        for (uint256 i; i < 4; ++i) {
            address p = V3_FACTORY.getPool(x, y, tiers[i]);
            if (p != address(0)) return p;
        }
        return address(0);
    }
}
