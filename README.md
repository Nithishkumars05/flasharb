# FlashArb: DeFi liquidation bot and Chainlink SVR auction research on Base

A flash-loan liquidation bot for **Aave V3** and **Morpho Blue** on Base, followed by a read-only **shadow bidder** for the
**Chainlink SVR / FastLane Atlas** liquidation auctions and an **archive-node backtester** that values every auctioned
liquidation exactly as my contract would have.

**What worked**

- **Accurate pricing.** On liquid markets my simulated bids landed within 5–11% of the professional searchers who won. On one auction the model bid **$68** and the winning bid was **$67**.
- **Positive in backtest.** Over 10 days, seven simulated bids beat the real winner, worth about **$16** in simulated profit. The model was checked against **$65,738** of real winning bids.
- **Fast.** About 3,300 auctions a day, with the median time to price one cut from about 5 s to **0.32 s**.
- **Free, exact testing.** The real contract runs against each auctioned price as a read-only call, so nothing is signed or spent.
- **Tested.** 32 contract tests cover profit checks, access control and fake callbacks.

It ran on a live server for about two weeks in December 2026. The data also answered the business question: winners bid away nearly all of the profit, so I chose not to commit capital. The full numbers are in [Results](#results).

![tests](https://github.com/Nithishkumars05/flasharb/actions/workflows/tests.yml/badge.svg)

> Research and portfolio project. Not financial advice, no warranty. No private keys or credentials are in this repository.

---

## Contents
- [What it does](#what-it-does)
- [Architecture](#architecture)
- [Results](#results)
- [Engineering highlights](#engineering-highlights)
- [What the economics showed](#what-the-economics-showed)
- [Repository map](#repository-map)
- [Running it (read-only)](#running-it-read-only)
- [Timeline](#timeline)
- [How this was built](#how-this-was-built)

---

## What it does

| Part | What it does |
|---|---|
| **LiquidatorV2** (Solidity) | Flash-loans the debt asset (Morpho Blue 0-fee flash loans or Aave V3), liquidates an unhealthy Aave V3 or Morpho Blue position, sells the seized collateral on Uniswap V3 (single pool or multi-hop) or Aerodrome, repays the loan and returns the profit to a cold wallet. Executor and owner are separate. |
| **Live bot** (`bot/liquidator_v2.py`) | Tracks about 20k Aave accounts and about 200k Morpho positions. Re-prices on every oracle update (websocket push plus polling), pre-builds transactions for loans near the line, and races to liquidate. It has daily budgets, a loss-streak stop, a wallet floor and a **crash mode** that loosens limits only during a sudden ETH drop. |
| **Shadow bidder** (`svr_shadow.py`, `svr_live.py`) | Subscribes to the Chainlink SVR auction feed. For every Base auction (about 3,300 per day) it works out within about 0.3 s which loans the new price would push under water. It prices them with exact protocol maths and live DEX quotes, **runs the real contract as a free test call** at the auctioned price, and logs the break-even bid it would have placed. It never bids. |
| **Scorecard and backtest** (`svr_score.py`, `auction_backtest.py`) | Finds every Atlas auction liquidation on-chain, reads the winner's bid, and compares it with our break-even bid. The backtest rebuilds each liquidation from the blockchain itself (repaid and seized amounts) and values the collateral with Uniswap quotes at the exact block. |
| **Diagnostics** (`why_missed.py`, `svr_diag.py`) | For each liquidation we didn't win: was it auction-only or an open race, were we listening in time, was the borrower tracked, and which step of the chain broke. |
| **Crash simulator** (`stress_test.py`) | A what-if for ETH and BTC crashes of different sizes and speeds across all tracked loans. It uses a Monte Carlo competition model with slice sizes and price impact. |

## Architecture

```mermaid
flowchart LR
  subgraph Chain[Base chain]
    AAVE[Aave V3 Pool]
    MORPHO[Morpho Blue]
    CL[Chainlink SVR feeds]
    ATLAS[FastLane Atlas auctions]
    DEX[Uniswap V3 / Aerodrome]
  end
  WS[SVR auction websocket] --> SH[Shadow bidder<br/>svr_shadow.py]
  SH --> LIVE[Exact valuation<br/>svr_live.py]
  LIVE -->|multicall reads| AAVE & MORPHO
  LIVE -->|quotes| DEX
  LIVE -->|eth_call + state override:<br/>contract code + fake price feed| SIM[Full simulation of<br/>LiquidatorV2]
  SH --> LOG[(svr_shadow.jsonl)]
  LOG --> SCORE[svr_score.py<br/>auction_backtest.py]
  ATLAS -->|winning bids, on-chain| SCORE
  BOT[Live race bot<br/>bot/liquidator_v2.py] -->|signed tx| C2[LiquidatorV2.sol]
  C2 --> AAVE & MORPHO & DEX
```

Everything runs as `systemd` services on one small VPS (1 vCPU, 1 GB RAM). Reads go to a mix of free public Base nodes
and capped paid tiers, with a measured compute-unit budget.

## Results

### 1. The public race (live bot, 9–16 Dec)
- **0 liquidations won.** During a −4.2% ETH drop on 15 Dec, **75 loans were liquidated, all through the Atlas
  auction**. In the 16 Dec evening drop, the auction took 36 of the 40 largest liquidations. What's left for an open
  race is mostly dust, bad debt and tokens with no market to sell into.
- Diagnosis: on Base, Chainlink SVR auctions the right to act right after each price update. That makes
  open-race liquidation bots structurally obsolete there.

### 2. The auction (shadow bidder and backtest, 14–23 Dec)

| Window | Auction liquidations | Winners paid | Could we have won? |
|---|---|---|---|
| 14–17 Dec (two crashes) | 73 | **$64,767** | 6 of 70, about **$15** in total |
| 18–23 Dec (quiet) | 8 | $971 | 1 of 4, about **$1** |

On liquid markets (cbBTC, WETH), where on-chain pricing is reliable:

| Liquidation | Repaid | Our max bid | Winner's bid | Gap |
|---|---|---|---|---|
| 15 Dec 04:17 cbBTC | $119,075 | $5,804 | $6,398 | −9% |
| 16 Dec 20:33 cbBTC | $98,260 | $4,033 | $4,547 | −11% |
| 16 Dec 19:52 cbBTC | $40,666 | $1,749 | $1,904 | −8% |
| 19 Dec 06:04 cbBTC→WETH | $14,188 | $816 | $862 | −5% |
| **22 Dec 01:58 cbBTC** | $1,607 | **$68–69** | **$67** | **+$1–2** |

On 22 Dec the shadow bidder saw the auction **in time**. Its **full on-chain simulation** of my contract valued the
deal at $69, and the backtest at $68. The professional winner bid $67.

**Decision:** the model is accurate, but winners bid away 93–100%+ of the liquidation bonus. A refundable 0.1 ETH bond
plus a solver contract would never pay back, so I didn't deploy capital.

## Engineering highlights

- **Exact liquidation maths for both protocols.**
  - Morpho Blue: liquidation incentive factor `min(1.15, 1/(1 − 0.3·(1 − LLTV)))`, seize maths, interest accrual with
    the protocol's Taylor expansion, bad-debt handling.
  - Aave V3: close factor 50% or 100%, eMode bitmaps, collateral flags, the liquidation protocol fee read from the
    reserve configuration bits.
- **Zero-cost simulation with state overrides.** `eth_call` runs the real `LiquidatorV2` bytecode at a dummy address,
  with its storage slots set to a dummy executor. The full flash loan → liquidate → swap → repay path runs, and the
  return value is the exact profit. Nothing is signed.
- **A hand-assembled fake Chainlink feed.** To simulate "what if this auctioned price had landed", the shadow bidder
  swaps every affected price feed's code for a few dozen bytes of EVM code. The code answers `latestAnswer`,
  `decimals` and `latestRoundData` with the auction price. I checked it with a small EVM interpreter, and the service
  tests it on-chain at every start-up (does Aave's oracle now return the fake price?). If the test fails, simulation
  turns itself off.
- **Found Chainlink SVR's two-layer price behaviour.** The SVR aggregator already shows the new price while the proxy
  that lending protocols read still returns the old one. Comparing against the aggregator made every auction look like
  a 0% move. Measuring against the protocols' own price contracts fixed it (0% → non-zero in 98% of auctions).
- **Latency engineering, measured at every step.**
  1. The shadow bidder was analysing one auction before reading the next message. In a crash, a queue built up and
     auctions were seen 5–40 s late. Moving analysis into background tasks fixed it.
  2. Reading about 3,800 storage values per auction still took 3–5 s. A background job now re-measures the health of
     every tracked loan (warm loans every minute, all every 10 minutes), so each auction reads only the loans within
     6% of the line. **Median time went from about 5 s to 0.32 s.**
- **Honest measurement.** The first scorecard let records logged *after* a liquidation count as "foreseen", which
  produced a false +$313 "win". I found it with `svr_diag.py`, corrected it, and re-scored.
- **Operations on a budget.**
  - Spending caps and crash mode for the live bot.
  - Email alerts and daily reports.
  - A node-credit budget for the paid tiers (Alchemy and QuickNode), with the shadow bidder moved to free nodes after
    it hit QuickNode's rate limits.
  - Hot-key hygiene: shadow mode runs with no key at all; the live key is a capped hot wallet; profits go to a separate
    owner wallet.

## What the economics showed

1. **Auctions capture the value by design.** SVR sends most liquidation profit back to the protocols.
2. **Execution cost.** Winners sell collateral 0.5–1% more cheaply than an on-chain swap: they hedge on centralised
   exchanges, hold inventory, and bundle other profits into the same transaction. On 4–5% bonuses, that difference is
   the whole margin.
3. **Capital and market access** for that hedging.
4. **Tax** (in my case, India): a flat 30% on gains with no loss offset, plus 1% TDS. That makes thin-margin,
   high-volume strategies lose money after tax even when they break even before it.

## Repository map

| Path | Purpose |
|---|---|
| `contracts/LiquidatorV2.sol` | Base liquidation contract (Aave V3 and Morpho Blue; Uniswap V3 and Aerodrome routes) |
| `contracts/LiquidatorL2.sol`, `contracts/FlashArbBSC.sol` | Earlier versions: L2 prototype and the original BSC flash-swap arbitrage contract |
| `test/`, `script/` | Foundry fork tests and deploy scripts |
| `bot/liquidator_v2.py`, `bot/morpho_side.py`, `bot/fast_gate.py`, `bot/crash_mode.py` | Live race bot: Aave and Morpho tracking, the fast decision gate, crash mode |
| `bot/chain.py`, `bot/risk.py`, `bot/ledger.py` | Shared node helpers, risk limits, trade ledger |
| `svr_shadow.py`, `svr_live.py` | Phase 0 auction shadow bidder: feed, loan book, exact valuation, full simulation |
| `svr_score.py`, `auction_backtest.py`, `svr_diag.py` | Scorecard, archive-node backtest, step-by-step miss diagnosis |
| `stress_test.py` | Crash what-if simulator; also builds the loan snapshot the shadow bidder uses |
| `why_missed.py`, `missed_liqs.py`, `race_judge.py`, `replay_*.py` | Public-race diagnostics and replays |
| `alert_mailer.py`, `withdraw_fuel.py` | Email alerts; safe return of the hot wallet's gas money to the owner |
| `deploy/` | `systemd` units and VPS hardening script |
| `tools/` | Laptop scripts that check the server over SSH (daily check, simulation check, CPU check) |
| `docs/` | Upgrade notes written during the project |

## Running it (read-only)

Shadow mode needs **no private key**. Nothing in these steps signs or sends a transaction.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # leave every private key blank

# Backtest the last 3 days of Atlas auctions (needs an archive-capable node in BASE_ARCHIVE_RPC)
python auction_backtest.py --hours 72

# Contracts: 32 tests, no node needed
forge install foundry-rs/forge-std
forge test --match-contract LiquidatorV2Test

# Offline checks of the crash-mode and fast-gate logic
python crash_mode_test.py
python gate_selftest.py
```

The older `FlashArbBSC` tests run on a BSC fork, so they also need `BSC_RPC_URL`.

The shadow bidder (`svr_shadow.py`) also needs a borrower index and a loan snapshot
(`stress_test.py --snapshot`). See `docs/PHASE0_README.txt` and `setup_svr_shadow.sh`.

## Timeline

| Date (Dec 2026) | Step |
|---|---|
| 1–7 | BSC flash-swap arbitrage, tested in shadow mode for 24 h. Verdict: pivot. |
| 8–9 | Base liquidation contract and bot built, fork-tested, deployed live with a small gas budget |
| 9–14 | Morpho Blue support, the fast decision gate, crash what-if simulator, crash mode |
| 15 | Showed that all 75 liquidations in a crash went through the SVR/Atlas auction |
| 15–17 | Phase 0 shadow bidder v1 → v8: exact valuation, full simulation, the SVR price fix, latency fixes |
| 17–23 | Scorecard and archive backtest over 10 days, then the no-go decision |

## How this was built

I designed the experiments, ran everything on a live server, debugged it against real chain data, and made the
decisions. Most of the code was written with an AI pair-programmer (Claude), with me reviewing, testing and iterating
on every change. The project taught me EVM internals, DeFi lending mechanics, MEV and order-flow auctions, and how to
measure a strategy honestly before putting money behind it.

## License

MIT. See [LICENSE](LICENSE).
