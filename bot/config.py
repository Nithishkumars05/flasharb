"""Central configuration. Every address here was checked on 6 Dec 2026 (see README "Verification log").

Token whitelist = exact contract addresses. A token with the same ticker at any other address
(e.g. the Q look-alike in KNOWN_CLONES) is never traded.
"""
import os
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)


def env(name, default=None, cast=str):
    v = os.getenv(name)
    if v is None or v == "":
        return default
    return cast(v)


# ---------------------------------------------------------------- BSC tokens (EIP-55 checksummed)
WHITELIST = {
    # symbol: (address, role)
    "WBNB": ("0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c", "base"),
    "USDT": ("0x55d398326f99059fF775485246999027B3197955", "base"),
    "USDC": ("0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d", "base"),
    "AKE": ("0x2c3a8Ee94dDD97244a93Bc48298f97d2C412F7Db", "target"),   # AKEDO
    "UAI": ("0x3E5d4f8aee0D9B3082d5f6DA5D6e225D17ba9ea0", "target"),   # UnifAI Network
    "Q": ("0xc07e1300dc138601FA6B0b59f8D0FA477e690589", "target"),     # Quack AI
    "BULLA": ("0x595E21b20E78674F8a64C1566A20b2b316Bc3511", "target"), # BULLA (Hasbulla)
}
ADDR = {k: v[0] for k, v in WHITELIST.items()}
BASES = [k for k, v in WHITELIST.items() if v[1] == "base"]
TARGETS = [k for k, v in WHITELIST.items() if v[1] == "target"]
STABLES = {"USDT", "USDC"}
ALLOWED = {v[0].lower() for v in WHITELIST.values()}

# Same ticker, different contract: logged and refused if ever encountered.
KNOWN_CLONES = {
    "0x8Ab6870F7E1941b7c55490Ca0FE49AeF5E274779": "Q look-alike (not Quack AI)",
}

# ---------------------------------------------------------------- BSC DEX infrastructure
PANCAKE_V2_FACTORY = "0xcA143Ce32Fe78f1f7019d7d551a6402fC5350c73"
PANCAKE_V3_FACTORY = "0x0BFbCF9fa4f9C56B0F40a671Ad40E0805A091865"
BISWAP_FACTORY = "0x858E3312ed3A876947EA49d572A7C42DE08af7EE"
# THENA V1 (Solidly) factory: confirm on BscScan before relying on it. The scanner verifies it
# at startup and simply skips THENA if the address does not behave like a Solidly factory.
THENA_V1_FACTORY = "0xAFD89d21BdB66d00817d4153E055830B1c2B3970"
THENA_VOLATILE_FEE_BPS = env("THENA_VOLATILE_FEE_BPS", 20, int)  # screening only; simulation is exact
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
V3_FEE_TIERS = [100, 500, 2500, 10000]

# Kind enum must match FlashArbBSC.Kind
KIND = {"PANCAKE_V2": 0, "BISWAP_V2": 1, "SOLIDLY_V2": 2, "PANCAKE_V3": 3}

# Contract addresses of known builder / searcher arbitrage bots. Start empty: after a shadow run,
# look up the top capturing contracts on BscScan and label them here (e.g. "0x...": "48Club arb").
KNOWN_BUILDER_CONTRACTS: dict[str, str] = {}

# ---------------------------------------------------------------- runtime settings (.env)
BSC_RPC_URL = env("BSC_RPC_URL", "https://bsc-dataseed.bnbchain.org")
SEND_RPC_URL = env("SEND_RPC_URL")
BUNDLE_RPC_URL = env("BUNDLE_RPC_URL")
PRIVATE_KEY = env("DEPLOYER_PRIVATE_KEY")
PROFIT_WALLET = env("PROFIT_WALLET")
FLASHARB_ADDRESS = env("FLASHARB_ADDRESS")

POLL_MS = env("POLL_MS", 200, int)
MIN_EDGE_BPS = env("MIN_EDGE_BPS", 20, int)
MIN_POOL_USD = env("MIN_POOL_USD", 20000, float)
MIN_PROFIT_USD = env("MIN_PROFIT_USD", 1.0, float)
GAS_PRICE_GWEI = env("GAS_PRICE_GWEI", 0.05, float)
MAX_GAS_LIMIT = env("MAX_GAS_LIMIT", 900000, int)
GAS_BUFFER = env("GAS_BUFFER", 1.15, float)
EST_GAS_PER_ROUTE = 380_000  # used only for shadow-mode cost estimates

KILL_SWITCH_REVERTS = env("KILL_SWITCH_REVERTS", 15, int)
GAS_BANK_BURN_LIMIT = env("GAS_BANK_BURN_LIMIT", 0.50, float)
GAS_BANK_HARD_LIMIT = env("GAS_BANK_HARD_LIMIT", 0.80, float)
DEPEG_THRESHOLD = env("DEPEG_THRESHOLD", 0.005, float)
SPREAD_SANITY_MULT = env("SPREAD_SANITY_MULT", 5, float)
ABS_MAX_GAP = 0.25  # any gap above 25% is treated as a broken/malicious pool
MAX_TAX_BPS = 50    # mirrors FlashArbBSC.MAX_TAX_BPS

USD_INR = env("USD_INR", 92.98, float)
ETHERSCAN_API_KEY = env("ETHERSCAN_API_KEY")

# Shadow-mode state override: a fake address that gets FlashArbBSC's code inside eth_call only.
SHADOW_CONTRACT = "0x00000000000000000000000000000000F1A5A4B0"
SHADOW_OWNER = "0x000000000000000000000000000000000000dEaD"

# ---------------------------------------------------------------- decision thresholds (shadow report)
DECISION = {
    "min_hours": 20,               # need at least ~a day of data
    "min_persisted_per_day": 5,    # gaps still open one block later (a fair race exists)
    "assumed_win_share": 0.25,     # you win 1 in 4 of those races (optimistic for a first bot)
    "outlay_usd": 114.0,           # competitive Month-1 outlay from the blueprint
    "days_in_window": 8,           # 13-20 Dec
}

# ---------------------------------------------------------------- Income-tax Act 2025 tags
TAX_ACT = "Income-tax Act 2025"
TAX_SECTION_RATE = "s.194(1) Table Sl.4 (30% on VDA transfer income)"
TAX_SECTION_TDS = "s.393(1) Table Sl.8(vi) (1% TDS on VDA transfer consideration)"
TAX_YEAR = "2026-27"
LEDGER_PATH = LOGS / "schedule_vda_ledger_2026_27.csv"

# ---------------------------------------------------------------- Phase 2 (Arbitrum / Base)
L2 = {
    "arbitrum": {
        "rpc": env("ARBITRUM_RPC_URL", "https://arb1.arbitrum.io/rpc"),
        "chain_id": 42161,
        "aave_pool": "0x794a61358D6845594F94dc1DB02A252b5b4814aD",
        "swap_router02": "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45",
        "morpho": env("MORPHO_ARBITRUM"),  # set after verifying; None = use Aave flash loans
        "explorer_chain_id": 42161,
    },
    "base": {
        "rpc": env("BASE_RPC_URL", "https://mainnet.base.org"),
        "chain_id": 8453,
        "aave_pool": "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5",
        "swap_router02": "0x2626664c2603336E57B271c5C0b26F421741e481",
        "morpho": "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb",
        "explorer_chain_id": 8453,
    },
}
LIQUIDATOR_L2_ADDRESS = env("LIQUIDATOR_L2_ADDRESS")
