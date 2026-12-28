// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {FlashArbBSC} from "../contracts/FlashArbBSC.sol";
import {LiquidatorL2} from "../contracts/LiquidatorL2.sol";

/*
 * Usage (see README):
 *   Local anvil fork (free):  DEPLOY_TARGET=bsc forge script script/Deploy.s.sol --rpc-url http://127.0.0.1:8545 --broadcast
 *   BSC mainnet (costs gas):  DEPLOY_TARGET=bsc forge script script/Deploy.s.sol --rpc-url $BSC_RPC_URL --broadcast
 *   Arbitrum / Base pivot:    DEPLOY_TARGET=arbitrum|base forge script script/Deploy.s.sol --rpc-url $L2_RPC_URL --broadcast
 *
 * Reads DEPLOYER_PRIVATE_KEY (hot wallet) and PROFIT_WALLET (separate cold wallet) from .env.
 */
contract Deploy is Script {
    // Aave V3 Pool, Morpho, Uniswap V3 SwapRouter02. Confirm on the chain explorer before mainnet use.
    address constant AAVE_POOL_ARBITRUM = 0x794a61358D6845594F94dc1DB02A252b5b4814aD;
    address constant SWAP_ROUTER02_ARBITRUM = 0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45;
    address constant AAVE_POOL_BASE = 0xA238Dd80C259a72e81d7e4664a9801593F98d1c5;
    address constant MORPHO_BASE = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant SWAP_ROUTER02_BASE = 0x2626664c2603336E57B271c5C0b26F421741e481;

    function run() external {
        uint256 pk = vm.envUint("DEPLOYER_PRIVATE_KEY");
        address profit = vm.envAddress("PROFIT_WALLET");
        bytes32 target = keccak256(bytes(vm.envOr("DEPLOY_TARGET", string("bsc"))));

        vm.startBroadcast(pk);
        if (target == keccak256("bsc")) {
            FlashArbBSC arb = new FlashArbBSC(profit);
            console2.log("FlashArbBSC deployed at", address(arb));
        } else if (target == keccak256("arbitrum")) {
            // Morpho on Arbitrum: set MORPHO_ARBITRUM in .env after verifying the address; 0 disables Morpho there.
            address morpho = vm.envOr("MORPHO_ARBITRUM", address(0));
            LiquidatorL2 liq = new LiquidatorL2(profit, AAVE_POOL_ARBITRUM, morpho, SWAP_ROUTER02_ARBITRUM);
            console2.log("LiquidatorL2 (Arbitrum) deployed at", address(liq));
        } else if (target == keccak256("base")) {
            LiquidatorL2 liq = new LiquidatorL2(profit, AAVE_POOL_BASE, MORPHO_BASE, SWAP_ROUTER02_BASE);
            console2.log("LiquidatorL2 (Base) deployed at", address(liq));
        } else {
            revert("DEPLOY_TARGET must be bsc, arbitrum or base");
        }
        vm.stopBroadcast();
    }
}
