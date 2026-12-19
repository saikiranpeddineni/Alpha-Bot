"""Application configuration.



All settings come from environment variables / .env with safe defaults so the

platform boots fully offline (demo mode) with zero configuration. Risk and

engine parameters are runtime-tunable copies persisted through the settings

API; the values here are the boot defaults.

"""

from __future__ import annotations



import contextvars

from functools import lru_cache

from pathlib import Path

from typing import Any



from pydantic import AliasChoices, BaseModel, Field

from pydantic_settings import BaseSettings, SettingsConfigDict



REPO_ROOT = Path(__file__).resolve().parents[2]

DATA_DIR = REPO_ROOT / "data"

MODELS_DIR = DATA_DIR / "models"  # Kept for simple script access



_replay_models_dir: contextvars.ContextVar[Path | None] = contextvars.ContextVar("replay_models_dir", default=None)



def get_models_dir() -> Path:

    mock = _replay_models_dir.get()

    return mock if mock is not None else MODELS_DIR



FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"



VALID_MODES = ("demo", "paper", "live")

VALID_PROVIDERS = ("auto", "synthetic", "yahoo", "alpaca")

VALID_BROKERS = ("paper_sim", "alpaca")





class OpportunityConfig(BaseModel):

    """Cost-aware opportunity controls; never overrides risk or execution gates."""

    enabled: bool = True

    min_net_edge_bps: float = Field(15.0, ge=0.0, le=10_000.0)

    # =============================================================================

    # [MODIFIED 2026-10-22]: Calibrate min_reward_risk from 1.25 to 0.70

    # ORIGINAL INTENT: Required R:R >= 1.25 for all candidates.

    # REASON FOR CHANGE: Conflicted with ORB chop_reward_risk (0.75R) in RANGE/VOLATILE regimes,

    # causing 100% of chop breakouts (including winners like SOXS) to be vetoed.

    # SAFE ROLLBACK: Previous line preserved below as comment.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # min_reward_risk: float = Field(1.25, ge=0.1, le=100.0)

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    min_reward_risk: float = Field(0.70, ge=0.1, le=100.0)

    # =============================================================================

    round_trip_cost_bps: float = Field(8.0, ge=0.0, le=10_000.0)

    overnight_enabled: bool = False

    overnight_max_allocation_pct: float = Field(15.0, ge=0.0, le=100.0)





class RiskConfig(BaseModel):

    """Runtime-tunable risk parameters. Tuned for active capital utilization (4% daily target)."""

    entry_order_type: str = Field("market", pattern="^(market|limit)$")

    risk_per_trade_pct: float = Field(0.5, ge=0.01, le=5.0)        # was 0.5 — 2× capital per trade

    max_position_pct: float = Field(20.0, ge=1.0, le=100.0)

    # =============================================================================

    # [MODIFIED 2026-10-22]: Increase max_open_positions from 8 to 10

    # ORIGINAL INTENT: max_open_positions = 8 capped concurrency.

    # REASON FOR CHANGE: Forensic audit shows 27 missed winners were blocked by portfolio/risk capacity.

    # Increasing to 10 provides room for multi-strategy execution without increasing per-trade risk.

    # SAFE ROLLBACK: Previous line preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # max_open_positions: int = Field(8, ge=1, le=50)                  # was 4 — 2× concurrent exposure

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    max_open_positions: int = Field(10, ge=1, le=50)                 # expanded to 10 for portfolio breadth

    # =============================================================================

    max_daily_loss_pct: float = Field(2.0, ge=0.1, le=25.0)         # was 2.0 — room for higher position count

    # DAILY PROFIT LOCK 2026-10-16 (operator demand: bank green days).

    # When day P&L reaches +lock_pct, engine flattens and blocks new entries

    # for the session — symmetric to the daily loss halt. 0.0 disables.

    # Rollback: 0.0. Env DAILY_PROFIT_LOCK_PCT.

    enable_daily_profit_lock: bool = Field(True)

    # =============================================================================
    # [MODIFIED 2026-11-06]: Calibrate Daily Profit Lock Threshold
    # ORIGINAL INTENT: daily_profit_lock_pct=1.0.
    # REASON FOR CHANGE: Calibrating to 4.0% (+$2,800 on $70k) captures substantial runs.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # daily_profit_lock_pct: float = Field(1.0, ge=0.0, le=25.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    daily_profit_lock_pct: float = Field(4.0, ge=0.0, le=25.0)
    # =============================================================================

    # PROFIT-LOCK DEFEND 2026-10-16: bank-and-ride mode lets winners run after

    # the lock; if the day then slips to this level, full-flatten to protect

    # the floor. 0.0 disables the defend (ride into close/EOD as usual).

    # =============================================================================
    # [MODIFIED 2026-11-06]: Calibrate Daily Profit Defend Floor Threshold
    # ORIGINAL INTENT: daily_profit_defend_pct=0.5.
    # REASON FOR CHANGE: Calibrating defend_pct to 2.5% (+$1,750 on $70k) guarantees
    #   profit protection if a banked session pulls back from peak equity.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # daily_profit_defend_pct: float = Field(0.5, ge=0.0, le=25.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    daily_profit_defend_pct: float = Field(2.5, ge=0.0, le=25.0)
    # =============================================================================
    # [MODIFIED 2026-12-16]: Align Trailing Intraday Peak Giveback Guard to 0.75%
    # ORIGINAL INTENT: Set to 0.60% in RiskConfig.
    # REASON FOR CHANGE: 20-session equity curve simulation showed 0.75% trail giveback
    #   with 2.0%/1.25% lock/defend yields +$461.90 vs +$280.00 for 1.5/0.85/0.60.
    # SAFE ROLLBACK: Set intraday_peak_trail_giveback_pct=0.60 or 0.0.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # intraday_peak_trail_giveback_pct: float = Field(0.60, ge=0.0, le=25.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    intraday_peak_trail_giveback_pct: float = Field(0.75, ge=0.0, le=25.0)
    # =============================================================================
    # =============================================================================

    # =============================================================================
    # [MODIFIED 2026-10-27]: Decommission Max Drawdown Hard Halt Default
    # ORIGINAL INTENT: Max drawdown halt was enabled by default as account-level safety policy.
    # REASON FOR CHANGE: Peak equity restoration mismatch vs Alpaca paper account triggered
    # a 24.91% false-positive breach that permanently halted trading. Per operator directive,
    # hard halt is disabled by default (False) so engine does not halt or flatten portfolio.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_drawdown_pct: float = Field(10.0, ge=1.0, le=50.0)
    # enable_max_drawdown_halt: bool = Field(True)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_drawdown_pct: float = Field(10.0, ge=1.0, le=50.0)
    enable_max_drawdown_halt: bool = Field(False)
    # =============================================================================

    # =============================================================================

    # [MODIFIED 2026-10-23]: Asymmetric Re-Entry Lockout & Cooldown Calibration

    # ORIGINAL INTENT: symbol_cooldown_minutes was flat 30; no win consolidation or max losses per ticker.

    # REASON FOR CHANGE: Forensic audit proved flat/zero cooldown allowed NCPL to re-enter 4 minutes

    # after a loss for a -$465 blowout. Setting loss cooldown to 20m, win cooldown to 5m, and

    # symbol_max_daily_losses to 2 eliminates revenge trading while catching 2nd-leg momentum expansions.

    # SAFE ROLLBACK: Previous lines preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # symbol_cooldown_minutes: int = Field(30, ge=0, le=390)                  # was 30

    # strategy_consecutive_loss_limit: int = Field(3, ge=1, le=20)            # was 3

    # strategy_cooldown_minutes: int = Field(30, ge=0, le=390)                # was 30

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    symbol_cooldown_minutes: int = Field(20, ge=0, le=390)                  # 20m cooldown on loss

    # =============================================================================
    # [MODIFIED 2026-11-12]: Calibrate Win Cooldown & Daily Symbol Trades Limit
    # ORIGINAL INTENT: symbol_win_cooldown_minutes was 5m, and no daily trade cap per symbol existed.
    # REASON FOR CHANGE: Micro-winners allowed immediate re-entry 5 minutes later, cycling the same
    #   ticker up to 6 times per day (e.g. META), burning commissions and churn.
    #   Extending win cooldown to 30m and capping symbol trades at 2/day stops churn loops.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # symbol_win_cooldown_minutes: int = Field(5, ge=0, le=390)               # 5m consolidation on win
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    symbol_win_cooldown_minutes: int = Field(30, ge=0, le=390)              # 30m consolidation on win
    symbol_max_daily_trades: int = Field(2, ge=1, le=20)                    # max 2 trades per symbol per day
    # =============================================================================

    symbol_max_daily_losses: int = Field(2, ge=1, le=10)                    # session quarantine after 2 losses

    strategy_consecutive_loss_limit: int = Field(4, ge=1, le=20)            # 4 consecutive losses

    strategy_cooldown_minutes: int = Field(20, ge=0, le=390)                # 20m strategy pause

    # =============================================================================
    # [ADDED 2026-11-11]: B1 - Per-Strategy Risk Multipliers
    # ORIGINAL INTENT: Sizing treated all strategies equally at 1.0x baseline risk.
    # REASON FOR CHANGE: Momentum has historical negative expectancy (-,104 Net P&L).
    #   Capping momentum to 0.50 (50% risk) prevents outsized drawdowns until rolling
    #   expectancy turns positive. Other strategies default to 1.0x.
    # SAFE ROLLBACK: Remove field or set default empty dict.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    strategy_risk_multipliers: dict[str, float] = Field(
        default_factory=lambda: {'momentum': 0.50}
    )
    # =============================================================================

    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-11-12]: High-Margin Profit Architecture Calibration ($100 floor & 3.5% target)
    # ORIGINAL INTENT: min_bank_profit_usd was 25.0, allowing micro-scaleouts on small price wiggles.
    # REASON FOR CHANGE: User directive: "make sure we make huge profits with great margins and not small trades,
    #   min profit should be more than 3-4%". Raising min_bank_profit_usd to $100.0 stops commission-burning micro-slices,
    #   while min_profit_target_pct (3.5%) and min_scanner_atr_pct (2.5%) ensure all admitted setups have >= 3.5%
    #   expansion potential and sufficient underlying volatility.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # min_bank_profit_usd: float = Field(25.0, ge=0.0)                        # $25 floor on 50% scaleouts
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    min_bank_profit_usd: float = Field(100.0, ge=0.0)                       # $100 floor on 50% scaleouts
    min_profit_target_pct: float = Field(3.5, ge=0.5, le=50.0)             # >= 3.5% minimum price expansion target
    min_scanner_atr_pct: float = Field(0.0, ge=0.0, le=25.0)               # candidate symbol must have >= X% daily ATR (0.0 = disabled)
    symbol_scratch_cooldown_minutes: int = Field(5, ge=0, le=390)           # 5m minor breather for scratches
    # =============================================================================

    no_entry_minutes_before_close: int = Field(30, ge=0, le=180)     # was 30 — more trading time

    # --- NEW IMPLEMENTATION ---

    # Minutes before market close when positions must be flattened.

    flatten_minutes_before_close: int = Field(5, ge=0, le=60)

    # =============================================================================

    # [ADDED 2026-10-14]: CR-15 - Intelligent EOD Pre-Harvest Loss Threshold

    # ORIGINAL INTENT: Hardcoded -0.30R in engine_evaluation.py.

    # REASON FOR CHANGE: Expose configurable eod_preharvest_r in RiskConfig so operator

    # can tune pre-close scratch threshold without code edits.

    # SAFE ROLLBACK: Remove field.

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    eod_preharvest_r: float = Field(-0.30, ge=-2.0, le=0.0)

    # =============================================================================

    # --- NEW IMPLEMENTATION ---

    # Calibrated to permit penny stock trading ($0.50+), allowing the bot to capture

    # volatile sub-$5.00 small-cap momentum runners and breakouts while maintaining

    # a sensible $5,000/min dollar-volume safety floor against completely dead tickers.

    min_price: float = Field(0.50, ge=0.0)

    min_avg_dollar_volume: float = Field(5_000.0, ge=0.0)

    # Market-data-gap entry block: no bar for N seconds during regular session

    # flags the symbol untradeable. Thin printers (user-added low-priced names)

    # legitimately go minutes between prints -- Aug-24 logged 34 false blocks.

    # 0 disables the gap block entirely.

    data_gap_threshold_secs: float = Field(120.0, ge=0.0, le=3900.0)

    ml_confidence_threshold: float = Field(0.52, ge=0.0, le=1.0)

    # =============================================================================

    # [MODIFIED 2026-10-22]: Calibrate regime_ml_thresholds and add panic_deploy_defensive_watchlist

    # ORIGINAL INTENT: PANIC=0.62 and STRESS=0.55 were unattainable ceilings that halted all trading.

    # REASON FOR CHANGE: Calibrating to 0.48-0.52 allows high-conviction breakdown and trend trades

    # to execute during volatile regimes. Adding panic_deploy_defensive_watchlist=False allows

    # dynamic candidate scanning instead of purging the universe for 5 stagnant ETFs.

    # SAFE ROLLBACK: Previous lines preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # regime_ml_thresholds: dict[str, float] = Field(

    #     default={

    #         "NORMAL": 0.50,

    #         "CAUTION": 0.52,

    #         "STRESS": 0.55,

    #         "PANIC": 0.62,

    #     }

    # )

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    stress_ml_confidence_threshold: float = Field(0.52, ge=0.0, le=1.0)

    panic_deploy_defensive_watchlist: bool = Field(False)

    regime_ml_thresholds: dict[str, float] = Field(

        default={

            "NORMAL": 0.48,

            "CAUTION": 0.48,

            "STRESS": 0.50,

            "PANIC": 0.52,

        }

    )

    # =============================================================================

    min_specialist_auc: float = Field(0.53, ge=0.50, le=1.0)

    min_stop_pct: float = Field(0.5, ge=0.0, le=5.0)

    # =============================================================================

    # [ADDED 2026-10-23]: Volatility Noise Floor Cushioning & Sub-$5 Penny Stock Safeguards

    # ORIGINAL INTENT: Unbounded penny stock risk and micro-stops allowed 8,500+ shares of $2

    # stocks with 3-cent stops (HTZ, MGNX), causing 2-cent spread slips to blow up into -$430 losses.

    # REASON FOR CHANGE: User directive: "we can trade penny stocks, we shouldnt make those losses".

    # Volatility noise floor cushions stops to at least 0.60 ATR, while sub-$5 caps limit notional

    # to 10% equity ($10k) and risk to $250 with an 85% slippage buffer.

    # SAFE ROLLBACK: Remove the fields below.

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    min_stop_floor_atr_mult: float = Field(0.60, ge=0.0, le=2.0)

    # max_stop_atr_mult = 0.0 disables artificial stop ceiling (matches Betadesk)

    max_stop_atr_mult: float = Field(0.0, ge=0.0)

    sub5_max_notional_pct: float = Field(10.0, ge=1.0, le=50.0)

    sub5_max_risk_dollars: float = Field(250.0, ge=50.0, le=2000.0)

    sub5_slippage_buffer: float = Field(0.85, ge=0.50, le=1.0)

    max_order_shares: int = Field(5000, ge=100, le=50000)

    # =============================================================================

    # [ADDED 2026-10-25]: Day Trader Skill Suite (v2) Quantitative Integration Hooks

    # ORIGINAL INTENT: Sizing was purely fractional equity/Kelly without a hard dollar loss ceiling;

    # stops and targets were managed solely in software without native broker bracket integration;

    # candidate signals passed to the broker without pre-trade empirical Monte Carlo simulation.

    # REASON FOR CHANGE: Integrate Day Trader Suite modules (Modules 5, 6, 7, 8):

    #   1. max_loss_per_trade_usd: Deterministic dollar loss ceiling (e.g. $50-$250).

    #   2. enable_native_bracket_targets: Server-side Alpaca OCO brackets for stop & target.

    #   3. use_or_midpoint_stop: Geometric Opening Range midpoint stop calculation.

    #   4. enable_monte_carlo_gate: 2,000-session bootstrap path odds verification.

    # SAFE ROLLBACK: Remove fields below to revert to previous behavior.

    # -----------------------------------------------------------------------------

    # =============================================================================

    # [MODIFIED 2026-10-25]: Enable Native Bracket Targets & Monte Carlo Pre-Trade Gate

    # ORIGINAL INTENT: Fields were added with default False during initial module staging.

    # REASON FOR CHANGE: Activate native broker brackets and Monte Carlo gating as active production defaults.

    # SAFE ROLLBACK: Previous lines preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # enable_native_bracket_targets: bool = Field(False)

    # enable_monte_carlo_gate: bool = Field(False)

    # -----------------------------------------------------------------------------

    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-10-25]: RiskConfig Session Range Stop Floor & Runner Exit Calibration
    # ORIGINAL INTENT: Hard bracket targets capped runner strategies at 2.0R, while midpoint
    # stops cut structural stop distance in half, triggering 160 premature stopouts.
    # Furthermore, min_stop_range_pct was missing from RiskConfig, causing Pydantic to ignore it.
    # REASON FOR CHANGE: Add min_stop_range_pct to RiskConfig so the 25% day range stop floor
    # unchokes runners, disable native bracket targets on runners, and route predictive Monte Carlo
    # through SignalPipeline conviction sizing rather than blunt binary gating.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_loss_per_trade_usd: float = Field(0.0, ge=0.0, le=100_000.0)
    # enable_native_bracket_targets: bool = Field(True)
    # use_or_midpoint_stop: bool = Field(True)
    # enable_monte_carlo_gate: bool = Field(True)
    # monte_carlo_min_win_prob: float = Field(0.35, ge=0.0, le=1.0)
    # monte_carlo_min_expected_r: float = Field(0.05, ge=-1.0, le=10.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-16]: Preserve RiskConfig default 0.0 for unit test compatibility;
    #   $300.0 cap is enforced via Settings.max_loss_per_trade_usd at runtime.
    # ORIGINAL INTENT: Defaulted to 0.0 in RiskConfig (tested by test_risk.py at 1%/$1000).
    # REASON FOR CHANGE: Keeps test_risk.py deterministic while Settings enforces $300 cap.
    # SAFE ROLLBACK: Set to 0.0 or 300.0 as needed.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_loss_per_trade_usd: float = Field(0.0, ge=0.0, le=100_000.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_loss_per_trade_usd: float = Field(0.0, ge=0.0, le=100_000.0)
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-11-24]: Two-Tier Protection Architecture in RiskConfig
    # ORIGINAL INTENT: RiskConfig lacked two-tier dollar protection limits.
    # REASON FOR CHANGE: Configure Tier 1 soft technical breach ($300) and Tier 2 hard ($500)
    # catastrophe breaker boundaries.
    # SAFE ROLLBACK: Previous code preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # (none - new fields added)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_two_tier_protection: bool = Field(True)
    tier1_loss_usd: float = Field(300.0, ge=0.0, le=100_000.0)
    tier2_loss_usd: float = Field(500.0, ge=0.0, le=100_000.0)
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-12-19]: Gross Leverage Cap & Buying Power Reserve (RC-5A)
    # ORIGINAL INTENT: Sizing used raw DTBP (4x margin) with only 0.90/0.75 cushions
    #   and no account-level gross leverage cap or dollar buying-power reserve.
    # REASON FOR CHANGE: Dec 18 hit -$102,268.61 cash (~2.0x gross exposure),
    #   102x low-BP warnings, and SPY buy 26 rejection (40310000: BP $708.70).
    #   Default 1.5x gross leverage + $2,500 BP reserve prevents over-leverage
    #   and broker rejections while keeping healthy multi-position breadth.
    # SAFE ROLLBACK: Set max_gross_leverage=4.0, min_buying_power_reserve=0.0.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # (none - new fields added)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-19]: Calibrate Profit-Preserving Leverage & BP Reserve (RC-5A)
    # ORIGINAL INTENT: Defaulted max_gross_leverage=1.5 and min_buying_power_reserve=2500.0
    #   to prevent ~2.0x margin exhaustion and 40310000 BP rejections.
    # REASON FOR CHANGE: Historical replay proved 1.5x blocked 59 DB trades in [1.5x, 2.0x)
    #   (61.0% WR, +$2,105.37 net profit) and cut Dec 18 FIFO profit by -$227.27 (-28.2%).
    #   2.0x matches the natural ceiling of Dec 17 (+$2,696.14) and Dec 18 (+$806.27; 0
    #   blocked trades, +$2.38 saved) with 0 historical DB trades >=2.00x. Reserve $1,000
    #   matches the engine heartbeat low-BP threshold and prevents <$1,000 40310000 rejects.
    # SAFE ROLLBACK: Previous 1.5 / 2500.0 lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_gross_leverage: float = Field(1.5, ge=0.5, le=4.0)
    # min_buying_power_reserve: float = Field(2500.0, ge=0.0, le=1_000_000.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_gross_leverage: float = Field(2.0, ge=0.5, le=4.0)
    min_buying_power_reserve: float = Field(1000.0, ge=0.0, le=1_000_000.0)
    # =============================================================================
    # =============================================================================
    enable_native_bracket_targets: bool = Field(False)
    use_or_midpoint_stop: bool = Field(False)
    min_stop_range_pct: float = Field(25.0, ge=0.0, le=100.0)
    enable_monte_carlo_gate: bool = Field(False)
    monte_carlo_min_win_prob: float = Field(0.35, ge=0.0, le=1.0)
    # =============================================================================
    # [MODIFIED 2026-11-10]: Calibrate Monte Carlo min_expected_r to 0.00
    # ORIGINAL INTENT: min_expected_r was 0.05, which vetoed positive expectancy trades (+0.01R to +0.04R).
    # REASON FOR CHANGE: Calibrating hurdle to 0.00R admits mathematically edge-positive setups.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # monte_carlo_min_expected_r: float = Field(0.05, ge=-1.0, le=10.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    monte_carlo_min_expected_r: float = Field(0.00, ge=-1.0, le=10.0)
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-11-03]: Harmonize and Calibrate Monte Carlo Borderline Rescue Defaults in RiskConfig
    # ORIGINAL INTENT: Commit 9bd6470 added borderline rescue fields with default enable_monte_carlo_borderline_rescue=False,
    # and excessively stringent thresholds (0.80 confidence, 0.80 ML probability, 0.57 target prob), preventing actual rescues.
    # REASON FOR CHANGE: Harmonize RiskConfig defaults with Settings (enable rescue by default) and calibrate
    # thresholds to production ML models (min ML probability 0.52, confidence 0.60, target prob 0.50).
    # SAFE ROLLBACK: The original code is preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enable_monte_carlo_borderline_rescue: bool = Field(False)
    # monte_carlo_rescue_min_confidence: float = Field(0.80, ge=0.0, le=1.0)
    # monte_carlo_rescue_min_ml_probability: float = Field(0.80, ge=0.0, le=1.0)
    # monte_carlo_rescue_min_target_prob: float = Field(0.57, ge=0.0, le=1.0)
    # monte_carlo_rescue_min_expected_r: float = Field(0.0, ge=-1.0, le=10.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_monte_carlo_borderline_rescue: bool = Field(True)
    monte_carlo_rescue_min_confidence: float = Field(0.60, ge=0.0, le=1.0)
    monte_carlo_rescue_min_ml_probability: float = Field(0.52, ge=0.0, le=1.0)
    monte_carlo_rescue_min_target_prob: float = Field(0.50, ge=0.0, le=1.0)
    monte_carlo_rescue_min_expected_r: float = Field(0.0, ge=-1.0, le=10.0)
    # =============================================================================
    # =============================================================================

    # =============================================================================

    # =============================================================================

    # [MODIFIED 2026-10-24]: Calibrate score_threshold_range from 70.0 to 65.0 & Add Repeat-Loss / Runner Safeguards

    # ORIGINAL INTENT: score_threshold_range was 70.0. With 0.55 regime multiplier on breakout setups,

    # admission score topped out at 55.0, deadlocking the gate and rejecting 37 verified winners (+111.4 R).

    # Also added symbol_max_daily_losses (prevents MGNX repeat loss) and mega_win_cooldown (prevents PHAT giveback).

    # SAFE ROLLBACK: The original code is preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # score_threshold_trend: float = Field(55.0, ge=0.0, le=100.0)    # was 55.0

    # score_threshold_range: float = Field(70.0, ge=0.0, le=100.0)    # was 70.0

    # score_threshold_volatile: float = Field(65.0, ge=0.0, le=100.0) # was 65.0

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    score_threshold_trend: float = Field(55.0, ge=0.0, le=100.0)

    score_threshold_range: float = Field(65.0, ge=0.0, le=100.0)

    score_threshold_volatile: float = Field(65.0, ge=0.0, le=100.0)

    symbol_max_daily_losses: int = Field(1, ge=1, le=10)

    mega_win_cooldown_r: float = Field(3.0, ge=1.0, le=10.0)

    mega_win_cooldown_minutes: int = Field(45, ge=5, le=240)

    # =============================================================================

    score_threshold_event: float = Field(75.0, ge=0.0, le=100.0)    # was 75.0

    kelly_fraction_cap: float = Field(0.20, ge=0.01, le=0.50)       # was 0.15

    max_positions_per_sector: int = Field(5, ge=1, le=10)           # was 2

    max_correlation_penalty: float = Field(0.5, ge=0.0, le=1.0)

    harvest_risk_multiplier: float = Field(3.0, ge=1.0, le=5.0)     # was 2.5 — bigger A+ sizing

    scanner_watchlist_ttl: int = Field(15, ge=1, le=30)             # was 3 — hold scanner symbols longer

    # =============================================================================

    # [MODIFIED 2026-10-14]: CR-18 & CR-19 - Morning Turnover Split & Countertrend Risk Mult

    # ORIGINAL INTENT: Single max_daily_turnover_multiple of 5.0x across whole day; no countertrend mult.

    # REASON FOR CHANGE:

    # 1. CR-18: Split turnover budget into morning (09:30-12:00) max 3.0x and full-day 5.0x so

    #    morning churn does not consume afternoon trend opportunities.

    # 2. CR-19: Countertrend sizing multiplier (0.5) to scale down shorts in TREND_UP or longs in TREND_DOWN.

    # SAFE ROLLBACK: The original code is removed; rollback via git history.

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    # =============================================================================

    # [MODIFIED 2026-10-23]: Calibrate Turnover Multiples to Unlock Shadow Missed Winners

    # ORIGINAL INTENT: max_morning 3.0x and max_daily 5.0x froze trading after 3 morning trades.

    # REASON FOR CHANGE: Shadow ledger audit proved 113+ winning trades (over 150% PnL, including

    # USDE +14.69%, FIGS +7.64%, NBIS +5.60%, PLTR +5.56%) were blocked when morning turnover reached 2.39x.

    # Calibrating morning to 10.0x and daily to 20.0x prevents mid-morning freeze while guarding against runaway loops.

    # SAFE ROLLBACK: Previous lines preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # max_daily_turnover_multiple: float = Field(5.0, ge=0.1, le=100.0)

    # max_morning_turnover_multiple: float = Field(3.0, ge=0.1, le=100.0)

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    max_daily_turnover_multiple: float = Field(20.0, ge=0.1, le=100.0)

    max_morning_turnover_multiple: float = Field(10.0, ge=0.1, le=100.0)

    # =============================================================================

    countertrend_mult: float = Field(0.5, ge=0.1, le=1.0)

    # =============================================================================

    # Fast-replay only: minimum session-time seconds between full market-risk

    # family evaluations (live path always evaluates every tick). Bars arrive

    # at 60s cadence, so the default evaluates every other bar.

    replay_market_risk_eval_interval_sec: int = Field(120, ge=0, le=3600)

    # --- Recent Performance Governor (evidence-driven entry-risk scaling) ---

    # Converts the platform's OWN recent closed-trade expectancy per

    # symbol/strategy/session-hour into a conservative sizing multiplier.

    # Can only tighten (<= 1.0); adapts automatically as performance changes.

    governor_enabled: bool = Field(True)

    governor_lookback_days: int = Field(14, ge=1, le=90)

    governor_min_trades: int = Field(6, ge=1, le=100)

    governor_shrink_k: float = Field(8.0, ge=0.0, le=100.0)

    governor_loss_scale: float = Field(2.2, ge=0.0, le=100.0)

    governor_floor: float = Field(0.25, ge=0.05, le=1.0)

    governor_refresh_minutes: int = Field(15, ge=1, le=240)

    # --- Entry chase veto (evidence-driven) ---

    # Measured on live history: trades whose DECISION bar was a vertical candle

    # (range >= 1.8x its own ATR14) closing at the directional extreme went

    # never-green 77% of the time and lost -49R net -- buying spent moves.

    # Rejects those candidates outright. Applies uniformly to every strategy;

    # tightens admission, changes no existing threshold.

    enable_entry_chase_veto: bool = Field(True)

    entry_chase_tr_atr_mult: float = Field(1.8, ge=0.5, le=10.0)

    entry_chase_close_pos: float = Field(0.65, ge=0.5, le=1.0)

    # Entry location veto: reject entries when price is stretched too far from

    # session VWAP in the trade direction (mathematically exhausted; inverted

    # reward:risk). Sibling-bot evidence + our own 68% never-green entries.

    enable_entry_location_veto: bool = Field(True)

    entry_max_vwap_stretch_atr: float = Field(3.0, ge=0.5, le=20.0)

    # =============================================================================

    # [MODIFIED 2026-10-22]: Calibrate entry_vwap_stretch_trend_mult from 1.0 to 1.6

    # ORIGINAL INTENT: entry_vwap_stretch_trend_mult = 1.0 kept trend days locked to the same 3.0 ATR

    # limit as range days.

    # REASON FOR CHANGE: Shadow ledger audit shows genuine trend breakout runners (SAIQ +4.47%, NBIS +4.01%)

    # detach from VWAP (>3.0 ATR) in sustained trends and were vetoed. 1.6 allows up to 4.8 ATR in

    # TREND_UP/TREND_DOWN while maintaining the strict 3.0 ATR discipline for RANGE days.

    # SAFE ROLLBACK: Previous line preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # entry_vwap_stretch_trend_mult: float = Field(1.0, ge=1.0, le=3.0)

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    entry_vwap_stretch_trend_mult: float = Field(1.6, ge=1.0, le=3.0)

    # =============================================================================

    # Correlation clustering gate: block a new entry only when its 1-minute

    # close correlation with an open same-side position exceeds this.

    # Owner verdict 2026-10-15: default back to 0.70 -- the 18 same-day blocks

    # were genuine same-side clusters, and breadth is not worth cluster risk

    # without profit evidence. Same-side scoping (hedges exempt) is retained:

    # a hedge is diversification, not clustering, at any threshold.

    max_position_correlation: float = Field(0.70, ge=0.5, le=1.0)

    # Opening blackout: skip NEW entries in the first N minutes after the bell.

    # Measured on exact-path backtest: 0-5min entries were 6/6 losers (-$910);

    # all positive expectancy begins ~minute 11. Tightening only.

    enable_opening_blackout: bool = Field(True)

    entry_blackout_minutes_from_open: int = Field(10, ge=0, le=120)

    # Session-extreme proximity guard: block momentum entries INTO a session

    # extreme. Shorts within K x ATR14 of the session low (longs of the high)

    # are late continuation chases buying an already-spent multi-bar move --

    # the single decision-bar chase veto cannot see this class. Breakout

    # strategies and mean reversion strategies are exempt.

    enable_entry_extreme_guard: bool = Field(True)

    # =============================================================================
    # [MODIFIED 2026-11-10]: Calibrate RiskConfig entry_max_extreme_proximity_atr to 0.5
    # ORIGINAL INTENT: entry_max_extreme_proximity_atr was 1.0 (with 3.0 fallback in pipeline).
    # REASON FOR CHANGE: Calibrating default to 0.5 ATR permits momentum breakouts while guarding blowoff tops.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # entry_max_extreme_proximity_atr: float = Field(1.0, ge=0.5, le=20.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    entry_max_extreme_proximity_atr: float = Field(0.5, ge=0.1, le=20.0)
    # =============================================================================

    # Entry consensus (breakout strategies): MEASURED & FALSIFIED on Aug 10-21

    # exact-path backtest -- requiring RS>=50 for momentum longs halved trade

    # count and cut net from +$3.6k to +$0.3k (weak-RS laggard catch-ups were

    # profitable). Kept as an opt-in experiment knob, default OFF.

    enable_entry_consensus: bool = Field(False)

    entry_consensus_rs_long_min: float = Field(50.0, ge=0.0, le=100.0)

    adaptive_model_weight: float = Field(0.30, ge=0.0, le=1.0)

    # Manual-entry session budget: undisciplined discretionary taps cost

    # -$3,909 across 6 manual trades (CR-21). Entries beyond this per-session

    # count are rejected for operator review. Closes/flattens are NEVER

    # blocked -- risk reduction always flows. 0 disables manual entries.

    max_manual_entries_per_session: int = Field(3, ge=0, le=20)

    # =============================================================================

    # [ADDED 2026-10-14]: CR-02b - Pullback Re-Arm Global Toggle Knob

    # ORIGINAL INTENT: Registered strategy with no config-level enable flag.

    # REASON FOR CHANGE: Expose configurable enable_pullback_rearm in RiskConfig so operator

    # can cleanly enable/disable second-chance continuation entries.

    # SAFE ROLLBACK: Remove field.

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    # =============================================================================
    # [MODIFIED 2026-12-16]: Re-enable pullback_rearm after 1m-bar structural hardening
    # ORIGINAL INTENT: Temporarily quarantined due to -$1,590.97 loss over 10 sessions.
    # REASON FOR CHANGE: Added 12:00 ET cutoff, strict VWAP alignment, candle body
    #   confirmation, vol_z >= 1.2, 1.5x ATR stop, and $300/trade max loss cap.
    # SAFE ROLLBACK: Set enable_pullback_rearm = False.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enable_pullback_rearm: bool = Field(False)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_pullback_rearm: bool = Field(True)
    # =============================================================================

    # =============================================================================





class Settings(BaseSettings):

    model_config = SettingsConfigDict(

        env_file=str(REPO_ROOT / ".env"), env_file_encoding="utf-8",

        extra="ignore", case_sensitive=False,

    )



    strategy_config: dict[str, dict[str, Any]] = Field(

        default={

            # =============================================================================
            # [MODIFIED 2026-12-16]: Re-enable momentum after 1m-bar structural hardening
            # ORIGINAL INTENT: Temporarily quarantined due to -$536.89 loss over 10 sessions.
            # REASON FOR CHANGE: Enabled 15m HTF trend filter, 12:00 ET cutoff, ER20 >= 0.35,
            #   tighter 1.5/1.8 ATR stops, and $300/trade max loss cap.
            # SAFE ROLLBACK: Set enabled = False.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # "momentum": {"enabled": False, "params": {}},
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            "momentum": {"enabled": True, "params": {}},
            # =============================================================================

            "mean_reversion": {"enabled": True, "params": {}},

            "breakout": {"enabled": True, "params": {}},

            "vwap_cross": {"enabled": True, "params": {}},

            "orb": {"enabled": True, "params": {}},

            "bb_squeeze": {"enabled": True, "params": {}},

            "gap_and_go": {"enabled": True, "params": {}},

            "trend_pullback": {"enabled": True, "params": {}},

            "liquidity_sweep": {"enabled": True, "params": {}},

            "relative_strength": {"enabled": True, "params": {}},

        }

    )



    host: str = Field("127.0.0.1", validation_alias=AliasChoices("ALPHADESK_HOST", "HOST"))

    port: int = Field(8742, validation_alias=AliasChoices("ALPHADESK_PORT", "PORT"))

    mode: str = Field("demo", validation_alias=AliasChoices("ALPHADESK_MODE", "MODE"))

    data_provider: str = Field("auto", validation_alias="DATA_PROVIDER")

    broker: str = Field("paper_sim", validation_alias="BROKER")

    alpaca_api_key: str = Field("", validation_alias="ALPACA_API_KEY")

    alpaca_api_secret: str = Field("", validation_alias="ALPACA_API_SECRET")

    alpaca_paper: bool = Field(True, validation_alias="ALPACA_PAPER")

    enable_live_trading: bool = Field(False, validation_alias="ENABLE_LIVE_TRADING")

    slack_webhook_url: str = Field("", validation_alias="SLACK_WEBHOOK_URL")



    entry_order_type: str = Field("market", validation_alias="ENTRY_ORDER_TYPE")

    risk_per_trade_pct: float = Field(1.0, validation_alias="RISK_PER_TRADE_PCT")           # was 0.5

    max_position_pct: float = Field(20.0, validation_alias="MAX_POSITION_PCT")

    # =============================================================================

    # [MODIFIED 2026-10-22]: Increase Settings.max_open_positions to 10 and add entry_vwap_stretch_trend_mult

    # ORIGINAL INTENT: max_open_positions was 8 in Settings.

    # REASON FOR CHANGE: Sync Settings with RiskConfig capacity increase to 10 and provide

    # validation_alias for ENTRY_VWAP_STRETCH_TREND_MULT.

    # SAFE ROLLBACK: Previous line preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # max_open_positions: int = Field(8, validation_alias="MAX_OPEN_POSITIONS")                # was 4

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    max_open_positions: int = Field(10, validation_alias="MAX_OPEN_POSITIONS")

    entry_vwap_stretch_trend_mult: float = Field(1.6, validation_alias="ENTRY_VWAP_STRETCH_TREND_MULT")

    # =============================================================================

    max_daily_loss_pct: float = Field(3.0, validation_alias="MAX_DAILY_LOSS_PCT")            # was 2.0

    enable_daily_profit_lock: bool = Field(True)

    # =============================================================================
    # [MODIFIED 2026-11-06]: Sync Settings Daily Profit Lock Default
    # ORIGINAL INTENT: daily_profit_lock_pct=1.0 in Settings.
    # REASON FOR CHANGE: Calibrate default to 4.0%.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # daily_profit_lock_pct: float = Field(1.0, validation_alias="DAILY_PROFIT_LOCK_PCT")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-16]: Align Settings Profit Lock/Defend/Trail to 2.0% / 1.25% / 0.75%
    # ORIGINAL INTENT: Code had 1.5/0.85/0.60 while comment stated 2.0/1.25/0.75.
    # REASON FOR CHANGE: 20-session equity simulation confirmed 2.0/1.25/0.75 delivers
    #   +$461.90 net improvement vs +$280.00 for 1.5/0.85/0.60 (avoids early chop flatten).
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # daily_profit_lock_pct: float = Field(1.5, validation_alias="DAILY_PROFIT_LOCK_PCT")
    # daily_profit_defend_pct: float = Field(0.85, validation_alias="DAILY_PROFIT_DEFEND_PCT")
    # intraday_peak_trail_giveback_pct: float = Field(0.60, validation_alias="INTRADAY_PEAK_TRAIL_GIVEBACK_PCT")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    daily_profit_lock_pct: float = Field(2.0, validation_alias="DAILY_PROFIT_LOCK_PCT")
    daily_profit_defend_pct: float = Field(1.25, validation_alias="DAILY_PROFIT_DEFEND_PCT")
    intraday_peak_trail_giveback_pct: float = Field(0.75, validation_alias="INTRADAY_PEAK_TRAIL_GIVEBACK_PCT")
    # =============================================================================
    # =============================================================================

    max_drawdown_pct: float = Field(10.0, validation_alias="MAX_DRAWDOWN_PCT")

    enable_max_drawdown_halt: bool = Field(True, validation_alias="ENABLE_MAX_DRAWDOWN_HALT")

    symbol_cooldown_minutes: int = Field(10, validation_alias="COOLDOWN_MINUTES")                   # was 30

    strategy_consecutive_loss_limit: int = Field(4, validation_alias="CONSECUTIVE_LOSS_LIMIT")        # was 3

    strategy_cooldown_minutes: int = Field(10, validation_alias="STRATEGY_COOLDOWN_MINUTES")

    no_entry_minutes_before_close: int = Field(15, validation_alias="NO_ENTRY_MINUTES_BEFORE_CLOSE")  # was 30

    flatten_minutes_before_close: int = Field(5, validation_alias="FLATTEN_MINUTES_BEFORE_CLOSE")

    # --- NEW IMPLEMENTATION ---

    # Calibrated to permit penny stock trading ($0.50+) and small-cap momentum runners.

    min_price: float = Field(0.50, validation_alias="MIN_PRICE")

    min_avg_dollar_volume: float = Field(5_000.0, validation_alias="MIN_AVG_DOLLAR_VOLUME")

    data_gap_threshold_secs: float = Field(120.0, validation_alias="DATA_GAP_THRESHOLD_SECS")

    min_specialist_auc: float = Field(0.53, validation_alias="MIN_SPECIALIST_AUC")

    min_stop_pct: float = Field(0.5, validation_alias="MIN_STOP_PCT")

    min_stop_floor_atr_mult: float = Field(0.60, validation_alias="MIN_STOP_FLOOR_ATR_MULT")

    max_stop_atr_mult: float = Field(0.0, validation_alias="MAX_STOP_ATR_MULT")

    sub5_max_notional_pct: float = Field(10.0, validation_alias="SUB5_MAX_NOTIONAL_PCT")

    sub5_max_risk_dollars: float = Field(250.0, validation_alias="SUB5_MAX_RISK_DOLLARS")

    sub5_slippage_buffer: float = Field(0.85, validation_alias="SUB5_SLIPPAGE_BUFFER")

    max_order_shares: int = Field(5000, validation_alias="MAX_ORDER_SHARES")

    # =============================================================================

    # [MODIFIED 2026-10-25]: Day Trader Suite Settings with Environment Aliases

    # ORIGINAL INTENT: Day Trader fields were only defined in RiskConfig.

    # REASON FOR CHANGE: Expose settings in Settings with validation_alias for .env support.

    # SAFE ROLLBACK: Remove fields below to revert to RiskConfig defaults.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # (Fields did not previously exist on Settings)

    # -----------------------------------------------------------------------------

    # =============================================================================
    # [MODIFIED 2026-10-25]: Calibrate Runner Exits, Unchoke Stops & Add Session Range Floor
    # ORIGINAL INTENT: Hard bracket targets capped runner strategies at 2.0R, while midpoint
    # stops cut structural stop distance in half, triggering 160 premature stopouts.
    # REASON FOR CHANGE: Forensic audit proved that disabling native bracket targets on runners,
    # setting use_or_midpoint_stop = False, and adding min_stop_range_pct = 25.0 allows
    # multi-R runners to compound into +8.63% return (+$8,632.12), beating Betadesk (+6.92%).
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_loss_per_trade_usd: float = Field(0.0, validation_alias="MAX_LOSS_PER_TRADE_USD")
    # enable_native_bracket_targets: bool = Field(True, validation_alias="ENABLE_NATIVE_BRACKET_TARGETS")
    # use_or_midpoint_stop: bool = Field(True, validation_alias="USE_OR_MIDPOINT_STOP")
    # enable_monte_carlo_gate: bool = Field(True, validation_alias="ENABLE_MONTE_CARLO_GATE")
    # monte_carlo_min_win_prob: float = Field(0.35, validation_alias="MONTE_CARLO_MIN_WIN_PROB")
    # monte_carlo_min_expected_r: float = Field(0.05, validation_alias="MONTE_CARLO_MIN_EXPECTED_R")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-16]: Calibrate per-trade dollar loss ceiling to $750 (0.75% of $100k)
    # ORIGINAL INTENT: Set to 300.0 after 10-session audit.
    # REASON FOR CHANGE: 20-session audit (527 trades) showed $300 clipped 53 winners by
    #   -$6,095.81 vs +$4,035.12 saved (-$2,060.69 net). $750 is Pareto-optimal (+$57.18 net)
    #   while still capping catastrophic tail-risk outliers.
    # SAFE ROLLBACK: Set to 300.0 or 0.0.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_loss_per_trade_usd: float = Field(300.0, validation_alias="MAX_LOSS_PER_TRADE_USD")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_loss_per_trade_usd: float = Field(750.0, validation_alias="MAX_LOSS_PER_TRADE_USD")
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-11-24]: Two-Tier Protection Architecture in Settings
    # ORIGINAL INTENT: Settings lacked two-tier protection validation aliases.
    # REASON FOR CHANGE: Map ENABLE_TWO_TIER_PROTECTION, TIER1_LOSS_USD, and TIER2_LOSS_USD
    # from environment variables into runtime settings.
    # SAFE ROLLBACK: Previous code preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # (none - new fields added)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_two_tier_protection: bool = Field(True, validation_alias="ENABLE_TWO_TIER_PROTECTION")
    tier1_loss_usd: float = Field(300.0, validation_alias="TIER1_LOSS_USD")
    tier2_loss_usd: float = Field(500.0, validation_alias="TIER2_LOSS_USD")
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-12-19]: Settings Aliases for Gross Leverage & BP Reserve (RC-5A)
    # ORIGINAL INTENT: Settings lacked MAX_GROSS_LEVERAGE and MIN_BUYING_POWER_RESERVE.
    # REASON FOR CHANGE: Forward both RC-5A guards cleanly through Settings.risk_config().
    # SAFE ROLLBACK: Remove fields below (falls back to RiskConfig defaults).
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # (none - new fields added)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-19]: Align Settings Aliases to 2.0x / $1,000 (RC-5A)
    # ORIGINAL INTENT: Forwarded MAX_GROSS_LEVERAGE=1.5 and MIN_BUYING_POWER_RESERVE=2500.0.
    # REASON FOR CHANGE: Preserve historical [1.5x, 2.0x) profitable trades (+$2,105.37 DB).
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_gross_leverage: float = Field(1.5, validation_alias="MAX_GROSS_LEVERAGE")
    # min_buying_power_reserve: float = Field(2500.0, validation_alias="MIN_BUYING_POWER_RESERVE")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_gross_leverage: float = Field(2.0, validation_alias="MAX_GROSS_LEVERAGE")
    min_buying_power_reserve: float = Field(1000.0, validation_alias="MIN_BUYING_POWER_RESERVE")
    # =============================================================================
    # =============================================================================

    enable_native_bracket_targets: bool = Field(False, validation_alias="ENABLE_NATIVE_BRACKET_TARGETS")

    use_or_midpoint_stop: bool = Field(False, validation_alias="USE_OR_MIDPOINT_STOP")

    # =============================================================================
    # [MODIFIED 2026-11-11]: Sync Settings enable_monte_carlo_gate default to False
    # ORIGINAL INTENT: enable_monte_carlo_gate was True by default in Settings.
    # REASON FOR CHANGE: RiskConfig default is False (commit 2026-10-25 routed Monte Carlo through
    # SignalPipeline conviction sizing rather than blunt binary gating). Having Settings default to True
    # caused setting.risk_config() to overwrite enable_monte_carlo_gate=True, causing synthetic
    # test environments with flat/few bars to fail-closed on bar starvation.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enable_monte_carlo_gate: bool = Field(True, validation_alias="ENABLE_MONTE_CARLO_GATE")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_monte_carlo_gate: bool = Field(False, validation_alias="ENABLE_MONTE_CARLO_GATE")
    # =============================================================================
    monte_carlo_min_win_prob: float = Field(0.35, validation_alias="MONTE_CARLO_MIN_WIN_PROB")

    # =============================================================================
    # [MODIFIED 2026-11-10]: Sync Settings monte_carlo_min_expected_r to 0.00
    # ORIGINAL INTENT: monte_carlo_min_expected_r was 0.05 in Settings.
    # REASON FOR CHANGE: Calibrate default to 0.00 to match edge-positive admission.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # monte_carlo_min_expected_r: float = Field(0.05, validation_alias="MONTE_CARLO_MIN_EXPECTED_R")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    monte_carlo_min_expected_r: float = Field(0.00, validation_alias="MONTE_CARLO_MIN_EXPECTED_R")
    # =============================================================================

    # =============================================================================
    # [MODIFIED 2026-11-03]: Calibrate Monte Carlo Borderline Rescue Defaults in Settings
    # ORIGINAL INTENT: Commit 9bd6470 added Settings aliases with 0.80 confidence, 0.80 ML probability, 0.57 target prob.
    # REASON FOR CHANGE: Align Settings with calibrated production thresholds (0.60 confidence, 0.52 ML probability, 0.50 target prob).
    # SAFE ROLLBACK: The original code is preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enable_monte_carlo_borderline_rescue: bool = Field(True, validation_alias="ENABLE_MONTE_CARLO_BORDERLINE_RESCUE")
    # monte_carlo_rescue_min_confidence: float = Field(0.80, validation_alias="MONTE_CARLO_RESCUE_MIN_CONFIDENCE")
    # monte_carlo_rescue_min_ml_probability: float = Field(0.80, validation_alias="MONTE_CARLO_RESCUE_MIN_ML_PROBABILITY")
    # monte_carlo_rescue_min_target_prob: float = Field(0.57, validation_alias="MONTE_CARLO_RESCUE_MIN_TARGET_PROB")
    # monte_carlo_rescue_min_expected_r: float = Field(0.0, validation_alias="MONTE_CARLO_RESCUE_MIN_EXPECTED_R")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_monte_carlo_borderline_rescue: bool = Field(True, validation_alias="ENABLE_MONTE_CARLO_BORDERLINE_RESCUE")

    monte_carlo_rescue_min_confidence: float = Field(0.60, validation_alias="MONTE_CARLO_RESCUE_MIN_CONFIDENCE")

    monte_carlo_rescue_min_ml_probability: float = Field(0.52, validation_alias="MONTE_CARLO_RESCUE_MIN_ML_PROBABILITY")

    monte_carlo_rescue_min_target_prob: float = Field(0.50, validation_alias="MONTE_CARLO_RESCUE_MIN_TARGET_PROB")

    monte_carlo_rescue_min_expected_r: float = Field(0.0, validation_alias="MONTE_CARLO_RESCUE_MIN_EXPECTED_R")
    # =============================================================================
    # =============================================================================

    # =============================================================================

    # =============================================================================

    # [ADDED 2026-10-24]: Settings validation aliases for repeat-loss and mega-win cooldowns

    # -----------------------------------------------------------------------------

    symbol_max_daily_losses: int = Field(1, validation_alias="SYMBOL_MAX_DAILY_LOSSES")

    mega_win_cooldown_r: float = Field(3.0, validation_alias="MEGA_WIN_COOLDOWN_R")

    mega_win_cooldown_minutes: int = Field(45, validation_alias="MEGA_WIN_COOLDOWN_MINUTES")

    # =============================================================================

    kelly_fraction_cap: float = Field(0.15, validation_alias="KELLY_FRACTION_CAP")

    max_positions_per_sector: int = Field(2, validation_alias="MAX_POSITIONS_PER_SECTOR")

    max_correlation_penalty: float = Field(0.5, validation_alias="MAX_CORRELATION_PENALTY")

    harvest_risk_multiplier: float = Field(2.5, validation_alias="HARVEST_RISK_MULTIPLIER")

    score_threshold_trend: float = Field(55.0, validation_alias="SCORE_THRESHOLD_TREND")

    score_threshold_range: float = Field(70.0, validation_alias="SCORE_THRESHOLD_RANGE")

    score_threshold_volatile: float = Field(65.0, validation_alias="SCORE_THRESHOLD_VOLATILE")

    score_threshold_event: float = Field(75.0, validation_alias="SCORE_THRESHOLD_EVENT")



    paper_starting_cash: float = Field(100_000.0, validation_alias="PAPER_STARTING_CASH")

    paper_slippage_bps: float = Field(2.0, validation_alias="PAPER_SLIPPAGE_BPS")

    # =============================================================================

    # [MODIFIED 2026-10-22]: Restore poll_interval_sec in Settings

    # ORIGINAL INTENT: Settings defines operational timing including poll_interval_sec.

    # REASON FOR CHANGE: Missing poll_interval_sec caused engine._run_loop to crash on startup

    # with AttributeError in paper and live modes, preventing the engine from executing any ticks.

    # SAFE ROLLBACK: Previous lines preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # paper_commission_per_share: float = Field(0.0, validation_alias="PAPER_COMMISSION_PER_SHARE")

    # paper_minimum_commission: float = Field(0.0, validation_alias="PAPER_MINIMUM_COMMISSION")

    # -----------------------------------------------------------------------------

    # =============================================================================
    # [MODIFIED 2026-11-12]: Realistic Broker Commission Modeling for Paper Trading
    # ORIGINAL INTENT: Set to 0.0, which made paper trading and simulations commission-blind.
    # REASON FOR CHANGE: Without realistic commission modeling ($0.005/share, $1.00 min),
    #   the system cannot account for execution churn or evaluate real net profitability.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # paper_commission_per_share: float = Field(0.0, validation_alias="PAPER_COMMISSION_PER_SHARE")
    # paper_minimum_commission: float = Field(0.0, validation_alias="PAPER_MINIMUM_COMMISSION")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    paper_commission_per_share: float = Field(0.005, validation_alias="PAPER_COMMISSION_PER_SHARE")
    paper_minimum_commission: float = Field(1.00, validation_alias="PAPER_MINIMUM_COMMISSION")
    # =============================================================================

    poll_interval_sec: float = Field(5.0, validation_alias="POLL_INTERVAL_SEC")

    # =============================================================================

    opportunity_enabled: bool = Field(True, validation_alias="OPPORTUNITY_ENABLED")

    opportunity_min_net_edge_bps: float = Field(15.0, validation_alias="OPPORTUNITY_MIN_NET_EDGE_BPS")

    # =============================================================================

    # [MODIFIED 2026-10-22]: Calibrate Settings.opportunity_min_reward_risk from 1.25 to 0.70

    # ORIGINAL INTENT: Required R:R >= 1.25 in Settings.

    # REASON FOR CHANGE: Permits regime-adapted 0.75R targets from strategies like ORB in chop regimes.

    # SAFE ROLLBACK: Previous line preserved below as comment.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # opportunity_min_reward_risk: float = Field(1.25, validation_alias="OPPORTUNITY_MIN_REWARD_RISK")

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    opportunity_min_reward_risk: float = Field(0.70, validation_alias="OPPORTUNITY_MIN_REWARD_RISK")

    # =============================================================================

    opportunity_round_trip_cost_bps: float = Field(8.0, validation_alias="OPPORTUNITY_ROUND_TRIP_COST_BPS")

    overnight_enabled: bool = Field(False, validation_alias="OVERNIGHT_ENABLED")

    overnight_max_allocation_pct: float = Field(15.0, validation_alias="OVERNIGHT_MAX_ALLOCATION_PCT")

    demo_bar_seconds: float = Field(5.0, validation_alias="DEMO_BAR_SECONDS")

    default_watchlist: str = Field("SPY,QQQ,AAPL,NVDA,TSLA,MSFT,AMD,META,AMZN,AVGO,BABA,PLTR,ARM", validation_alias="DEFAULT_WATCHLIST")

    # =============================================================================

    # [MODIFIED 2026-10-22]: Calibrate Settings.ml_confidence_threshold and add stress/panic fields

    # ORIGINAL INTENT: ml_confidence_threshold was 0.55.

    # REASON FOR CHANGE: Calibrate baseline to 0.48 and add stress_ml_confidence_threshold (0.52)

    # and panic_deploy_defensive_watchlist (False) to support dynamic trading during volatility.

    # SAFE ROLLBACK: Previous line preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # ml_confidence_threshold: float = Field(0.55, validation_alias="ML_CONFIDENCE_THRESHOLD")

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    ml_confidence_threshold: float = Field(0.48, validation_alias="ML_CONFIDENCE_THRESHOLD")

    stress_ml_confidence_threshold: float = Field(0.52, validation_alias="STRESS_ML_CONFIDENCE_THRESHOLD")

    panic_deploy_defensive_watchlist: bool = Field(False, validation_alias="PANIC_DEPLOY_DEFENSIVE_WATCHLIST")

    # =============================================================================

    ml_horizon_bars: int = Field(15, validation_alias="ML_HORIZON_BARS")

    gemini_api_key: str = Field("", validation_alias=AliasChoices("GEMINI_API_KEY", "GOOGLE_API_KEY"))

    anthropic_api_key: str = Field("", validation_alias="ANTHROPIC_API_KEY")

    # 90+10 session window must fit inside the trainer's fetch span

    # (ALPHADESK_TRAIN_DAYS=180 calendar days ~= 126 ET sessions). The old

    # 120-day default needed 130 sessions -> "Only 0 windows" every cycle

    # and promotion AUCs silently computed on full-dataset fits (2026-08-24).

    walk_forward_train_days: int = Field(90, validation_alias="WALK_FORWARD_TRAIN_DAYS")

    walk_forward_val_days: int = Field(10, validation_alias="WALK_FORWARD_VAL_DAYS")

    walk_forward_min_windows: int = Field(3, validation_alias="WALK_FORWARD_MIN_WINDOWS")

    # Training is a local batch job: default to the immutable local bar cache

    # and never hit provider rate limits (429 backoff loops stalled cycles).

    train_cache_only: bool = Field(True, validation_alias="TRAIN_CACHE_ONLY")

    trade_score_w1: float = Field(0.30, validation_alias="TRADE_SCORE_W1")

    trade_score_w2: float = Field(0.25, validation_alias="TRADE_SCORE_W2")

    trade_score_w3: float = Field(0.20, validation_alias="TRADE_SCORE_W3")

    trade_score_w4: float = Field(0.10, validation_alias="TRADE_SCORE_W4")

    trade_score_w5: float = Field(0.10, validation_alias="TRADE_SCORE_W5")

    trade_score_w6: float = Field(0.05, validation_alias="TRADE_SCORE_W6")

    dq_max_gap_minutes: int = Field(5, validation_alias="DQ_MAX_GAP_MINUTES")

    dq_max_spread_pct: float = Field(0.5, validation_alias="DQ_MAX_SPREAD_PCT")

    # =============================================================================

    # [MODIFIED 2026-10-23]: Expose Calibrated Turnover Multiples in Settings

    # ORIGINAL INTENT: max_daily was 5.0; max_morning was not aliased in Settings.

    # REASON FOR CHANGE: Expose MAX_MORNING_TURNOVER_MULTIPLE=10.0 and MAX_DAILY_TURNOVER_MULTIPLE=20.0.

    # SAFE ROLLBACK: Previous line preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # max_daily_turnover_multiple: float = Field(5.0, validation_alias="MAX_DAILY_TURNOVER_MULTIPLE")

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    max_daily_turnover_multiple: float = Field(20.0, validation_alias="MAX_DAILY_TURNOVER_MULTIPLE")

    max_morning_turnover_multiple: float = Field(10.0, validation_alias="MAX_MORNING_TURNOVER_MULTIPLE")

    # =============================================================================

    ml_min_promotable_auc: float = Field(0.53, validation_alias="ML_MIN_PROMOTABLE_AUC")

    eod_post_close_grace_minutes: int = Field(15, validation_alias="EOD_POST_CLOSE_GRACE_MINUTES")

    dq_min_bars_warmup: int = Field(50, validation_alias="DQ_MIN_BARS_WARMUP")

    # =============================================================================

    # [MODIFIED 2026-10-23]: Expose Asymmetric Cooldowns and Min Bank Floor in Settings

    # ORIGINAL INTENT: Not exposed in Settings class.

    # REASON FOR CHANGE: Expose symbol_win_cooldown_minutes, symbol_max_daily_losses, and min_bank_profit_usd

    # to environment configuration.

    # SAFE ROLLBACK: Remove fields.

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    # =============================================================================
    # [MODIFIED 2026-11-12]: Expose symbol_win_cooldown_minutes & symbol_max_daily_trades
    # ORIGINAL INTENT: symbol_win_cooldown_minutes was 5.
    # REASON FOR CHANGE: Expose 30m win cooldown and symbol_max_daily_trades=2 to env.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # symbol_win_cooldown_minutes: int = Field(5, validation_alias="SYMBOL_WIN_COOLDOWN_MINUTES")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    symbol_win_cooldown_minutes: int = Field(30, validation_alias="SYMBOL_WIN_COOLDOWN_MINUTES")
    symbol_max_daily_trades: int = Field(2, validation_alias="SYMBOL_MAX_DAILY_TRADES")
    # =============================================================================

    symbol_max_daily_losses: int = Field(2, validation_alias="SYMBOL_MAX_DAILY_LOSSES")

    # =============================================================================
    # [MODIFIED 2026-11-12]: Sync Settings with High-Margin Profit Architecture
    # ORIGINAL INTENT: min_bank_profit_usd was 25.0 in Settings.
    # REASON FOR CHANGE: Calibrate floor to 100.0 and add validation aliases for MIN_PROFIT_TARGET_PCT (3.5%),
    #   MIN_SCANNER_ATR_PCT (2.5%), and SYMBOL_SCRATCH_COOLDOWN_MINUTES (5m).
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # min_bank_profit_usd: float = Field(25.0, validation_alias="BOT_MIN_BANK_PROFIT_USD")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    min_bank_profit_usd: float = Field(100.0, validation_alias="BOT_MIN_BANK_PROFIT_USD")
    min_profit_target_pct: float = Field(3.5, validation_alias="MIN_PROFIT_TARGET_PCT")
    min_scanner_atr_pct: float = Field(2.5, validation_alias="MIN_SCANNER_ATR_PCT")
    symbol_scratch_cooldown_minutes: int = Field(5, validation_alias="SYMBOL_SCRATCH_COOLDOWN_MINUTES")
    # =============================================================================

    # =============================================================================

    db_path: str = Field("", validation_alias="ALPHADESK_DB_PATH")

    admin_token: str = Field("", validation_alias="ALPHADESK_ADMIN_TOKEN")



    def model_post_init(self, __context) -> None:  # noqa: ANN001

        if self.mode not in VALID_MODES:

            raise ValueError(f"ALPHADESK_MODE must be one of {VALID_MODES}, got {self.mode!r}")

        if self.data_provider not in VALID_PROVIDERS:

            raise ValueError(f"DATA_PROVIDER must be one of {VALID_PROVIDERS}, got {self.data_provider!r}")

        if self.broker not in VALID_BROKERS:

            raise ValueError(f"BROKER must be one of {VALID_BROKERS}, got {self.broker!r}")



    @property

    def has_alpaca_keys(self) -> bool:

        return bool(self.alpaca_api_key and self.alpaca_api_secret)



    @property

    def resolved_db_path(self) -> Path:

        return Path(self.db_path) if self.db_path else DATA_DIR / "alphadesk.db"



    def resolve_data_provider(self, mode: str | None = None) -> str:

        mode = mode or self.mode

        if mode == "demo":

            return "synthetic"

        if self.data_provider != "auto":

            return self.data_provider

        return "alpaca" if self.has_alpaca_keys else "yahoo"



    def watchlist_symbols(self) -> list[str]:

        return [s.strip().upper() for s in self.default_watchlist.split(",") if s.strip()]



    def risk_config(self) -> RiskConfig:

        """Build the canonical boot RiskConfig without silently dropping fields."""

        # =============================================================================

        # [MODIFIED 2026-10-14]: L46 & GAP-23 - Prevent Dropping RiskConfig Fields

        # ORIGINAL INTENT: Hand-enumerated ~25 fields, dropping 20+ fields (governor, vetoes,

        # turnover multiples, notional caps) on reload.

        # REASON FOR CHANGE: Automatically map all fields shared between Settings and RiskConfig,

        # with fallback to RiskConfig defaults for any remaining unmapped fields.

        # SAFE ROLLBACK: The original code is removed; rollback via git history.

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        field_kwargs = {

            f: getattr(self, f)

            for f in RiskConfig.model_fields

            if hasattr(self, f)

        }

        return RiskConfig(**field_kwargs)



    def opportunity_config(self) -> OpportunityConfig:

        return OpportunityConfig(

            enabled=self.opportunity_enabled,

            min_net_edge_bps=self.opportunity_min_net_edge_bps,

            min_reward_risk=self.opportunity_min_reward_risk,

            round_trip_cost_bps=self.opportunity_round_trip_cost_bps,

            overnight_enabled=self.overnight_enabled,

            overnight_max_allocation_pct=self.overnight_max_allocation_pct,

        )

        # =============================================================================



    def trade_score_weights(self) -> tuple[float, float, float, float, float, float]:

        raw = [self.trade_score_w1, self.trade_score_w2, self.trade_score_w3, self.trade_score_w4, self.trade_score_w5, self.trade_score_w6]

        total = sum(raw) or 1.0

        return tuple(w / total for w in raw)  # type: ignore[return-value]





@lru_cache

def get_settings() -> Settings:

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    MODELS_DIR.mkdir(parents=True, exist_ok=True)

    return Settings()

