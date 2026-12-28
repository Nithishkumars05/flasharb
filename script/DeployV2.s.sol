// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {LiquidatorV2} from "../contracts/LiquidatorV2.sol";

/*
 * Deploys LiquidatorV2 on Base. NOT to be run until the fork replay test has passed (Tue) and you said go (Wed).
 *
 *   Dry run, free (simulates only):  forge script script/DeployV2.s.sol --rpc-url $BASE_RPC_URL
 *   Real deploy (~0.00001 ETH):      forge script script/DeployV2.s.sol --rpc-url $BASE_RPC_URL --broadcast
 *
 * .env needs:
 *   EXECUTOR_PRIVATE_KEY  the server's hot key (it deploys AND becomes the executor; holds only the capped gas money)
 *   OWNER_WALLET          your cold wallet address (public address only)
 *   MAX_EXECUTOR_WEI      optional, default 30000000000000000 (0.03 ETH)
 */
contract DeployV2 is Script {
    address constant AAVE_POOL_BASE = 0xA238Dd80C259a72e81d7e4664a9801593F98d1c5;
    address constant MORPHO_BASE = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant SWAP_ROUTER02_BASE = 0x2626664c2603336E57B271c5C0b26F421741e481;
    address constant WETH_BASE = 0x4200000000000000000000000000000000000006;

    function run() external {
        uint256 pk = vm.envUint("EXECUTOR_PRIVATE_KEY");
        address owner = vm.envAddress("OWNER_WALLET");
        uint256 cap = vm.envOr("MAX_EXECUTOR_WEI", uint256(0.03 ether));
        address executor = vm.addr(pk);
        require(block.chainid == 8453, "not Base mainnet");
        require(owner != executor, "owner must be your cold wallet, not the server key");

        vm.startBroadcast(pk);
        LiquidatorV2 liq = new LiquidatorV2(owner, executor, AAVE_POOL_BASE, MORPHO_BASE, SWAP_ROUTER02_BASE, WETH_BASE, cap);
        vm.stopBroadcast();

        console2.log("LiquidatorV2 deployed at", address(liq));
        console2.log("owner (cold)   ", owner);
        console2.log("executor (hot) ", executor);
        console2.log("gas wallet cap (wei)", cap);
    }
}
