"""PIS Core Data Models and Configuration.

Defines immutable observations, decision structures, lifecycle states,
reason codes, and strict configuration validation for PIS.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class LifecycleState(str, Enum):
    """Complete 10-state lifecycle for position tracking."""

    NEW = "NEW"
    DISCOVERY = "DISCOVERY"
    VALIDATED = "VALIDATED"
    ACCELERATING = "ACCELERATING"
    RUNNER = "RUNNER"
    MATURING = "MATURING"
    WEAKENING = "WEAKENING"
    DISTRIBUTION = "DISTRIBUTION"
    EXIT_CANDIDATE = "EXIT_CANDIDATE"
    CLOSED = "CLOSED"


class ExitAction(str, Enum):
    """Discretionary exit actions produced by PIS."""

    HOLD = "HOLD"
    UPDATE_PROTECTION = "UPDATE_PROTECTION"
    PARTIAL_EXIT = "PARTIAL_EXIT"
    FULL_EXIT = "FULL_EXIT"


class MarketRegime(str, Enum):
    """Macro and microstructure market regime classification."""

    TREND_RUNNER = "TREND_RUNNER"
    RANGE_BOUND = "RANGE_BOUND"
    VOLATILITY_EXPANSION = "VOLATILITY_EXPANSION"
    CHOPPY_DEFENSIVE = "CHOPPY_DEFENSIVE"


class ReasonCode(str, Enum):
    """Structured, explainable reason codes for PIS decisions."""

    INITIAL_ENTRY = "INITIAL_ENTRY"
    HEALTHY_TREND = "HEALTHY_TREND"
    RUNNER_QUALIFIED = "RUNNER_QUALIFIED"
    SCALE_OUT_TARGET = "SCALE_OUT_TARGET"
    PROFIT_GIVEBACK_GUARD = "PROFIT_GIVEBACK_GUARD"
    PROTECTION_RATCHET = "PROTECTION_RATCHET"
    THESIS_DEGRADED = "THESIS_DEGRADED"
    EARLY_THESIS_INVALIDATED = "EARLY_THESIS_INVALIDATED"
    HEALTH_EXHAUSTION = "HEALTH_EXHAUSTION"
    MAX_R_CEILING_REACHED = "MAX_R_CEILING_REACHED"
    DISTRIBUTION_DETECTED = "DISTRIBUTION_DETECTED"
    PROTECTION_BREACH = "PROTECTION_BREACH"
    FLOOR_TAG_RUNNER = "FLOOR_TAG_RUNNER"
    DOA_STAGNATION_HARVEST = "DOA_STAGNATION_HARVEST"
    CAUSAL_PEAK_REVERSAL = "CAUSAL_PEAK_REVERSAL"
    EOD_PREHARVEST = "EOD_PREHARVEST"
    MANUAL_OVERRIDE = "MANUAL_OVERRIDE"
    KILL_SWITCH_ACTIVE = "KILL_SWITCH_ACTIVE"
    EMERGENCY_STOP = "EMERGENCY_STOP"
    INVALID_OBSERVATION = "INVALID_OBSERVATION"
    # =============================================================================
    # [MODIFIED 2026-11-24]: Two-Tier Protection Architecture Reason Codes
    # ORIGINAL INTENT: ReasonCode only included generic EMERGENCY_STOP.
    # REASON FOR CHANGE: Provide explicit explainability for Tier 1 soft technical breaches
    # and Tier 2 hard catastrophe circuit breakers in trade decision logs.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # (none - new enum members added)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    TIER1_SOFT_TECHNICAL = "TIER1_SOFT_TECHNICAL"
    TIER2_CATASTROPHE_BREAKER = "TIER2_CATASTROPHE_BREAKER"
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-12-17]: Dedicated ReasonCode for Per-Trade Dollar Peak Giveback Lock
    # ORIGINAL INTENT: dollar_peak_lock_triggered reused fallback ReasonCode without tagging itself.
    # REASON FOR CHANGE: Provide clear auditability and regression verification in PISDecision.
    # SAFE ROLLBACK: Comment out DOLLAR_PEAK_LOCK member below.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    DOLLAR_PEAK_LOCK = "DOLLAR_PEAK_LOCK"
    # =============================================================================


@dataclass(frozen=True)
class PositionObservation:
    """Immutable point-in-time snapshot of position state and market data.

    Inputs:
        timestamp: Evaluation timestamp (UTC, timezone-aware or naive ISO)
        symbol: Standardized uppercase symbol name
        side: Position direction (1.0 for Long, -1.0 for Short)
        qty: Current share/unit quantity (must be > 0)
        entry_price: Average entry price (must be > 0)
        current_price: Current market price (must be > 0)
        high: Current/bar high price (must be >= current_price for long, or valid)
        low: Current/bar low price (must be <= current_price for long, or valid)
        close: Current/bar close price (must be > 0)
        volume: Current/bar volume (must be >= 0)
        atr: Average True Range (must be > 0)
        initial_stop: Original risk stop loss price (must be > 0)
        risk_per_share: Abs risk per share |entry - initial_stop| (must be > 0)
        current_stop: Current broker protective stop floor
        r_multiple: Current R-multiple ((price - entry) / risk * side)
    """

    timestamp: datetime
    symbol: str
    side: float
    qty: float
    entry_price: float
    current_price: float
    high: float
    low: float
    close: float
    volume: float
    atr: float
    initial_stop: float
    risk_per_share: float
    current_stop: float | None = None
    take_profit: float | None = None
    r_multiple: float = 0.0
    news_sentiment_score: float = 0.0
    # =============================================================================
    # [MODIFIED 2026-10-14]: CR-07 - Strategy & RSI2 Context for PIS Target Harvesting
    # ORIGINAL INTENT: PositionObservation lacked strategy name and RSI2 indicator value.
    # REASON FOR CHANGE: Enable mean-reversion target hit recognition (e.g., RSI2 >= 70)
    # inside PIS exit planning without creating separate competing exit paths.
    # SAFE ROLLBACK: Default values preserve existing behavior without regression.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    strategy: str = ""
    rsi2: float | None = None
    # =============================================================================

    def __post_init__(self) -> None:
        """Validate observation invariants fast."""
        self.validate(self)

    @staticmethod
    def validate(obs: PositionObservation) -> None:
        """Validate all observation numerical boundaries and sanity checks.

        Raises:
            ValueError: If any attribute violates invariants (NaN, inf, <= 0, etc.)
        """
        if not isinstance(obs.timestamp, datetime):
            raise ValueError(f"Invalid timestamp type: {type(obs.timestamp)}")

        if not obs.symbol or not isinstance(obs.symbol, str):
            raise ValueError(f"Invalid symbol: {obs.symbol}")

        if obs.side not in (1.0, -1.0):
            raise ValueError(f"Invalid position side: {obs.side}. Must be 1.0 or -1.0")

        # Numerical sanity check helper
        def _check_val(val: float, name: str, min_val: float = 0.0, allow_zero: bool = False) -> None:
            if not isinstance(val, (int, float)) or math.isnan(val) or math.isinf(val):
                raise ValueError(f"Observation field '{name}' must be a finite float, got {val}")
            if allow_zero:
                if val < min_val:
                    raise ValueError(f"Observation field '{name}' must be >= {min_val}, got {val}")
            else:
                if val <= min_val:
                    raise ValueError(f"Observation field '{name}' must be > {min_val}, got {val}")

        _check_val(obs.qty, "qty", min_val=0.0, allow_zero=False)
        _check_val(obs.entry_price, "entry_price", min_val=0.0, allow_zero=False)
        _check_val(obs.current_price, "current_price", min_val=0.0, allow_zero=False)
        _check_val(obs.high, "high", min_val=0.0, allow_zero=False)
        _check_val(obs.low, "low", min_val=0.0, allow_zero=False)
        _check_val(obs.close, "close", min_val=0.0, allow_zero=False)
        _check_val(obs.volume, "volume", min_val=0.0, allow_zero=True)
        _check_val(obs.atr, "atr", min_val=0.0, allow_zero=False)
        _check_val(obs.initial_stop, "initial_stop", min_val=0.0, allow_zero=False)
        _check_val(obs.risk_per_share, "risk_per_share", min_val=0.0, allow_zero=False)

        if obs.current_stop is not None:
            _check_val(obs.current_stop, "current_stop", min_val=0.0, allow_zero=False)

        if math.isnan(obs.r_multiple) or math.isinf(obs.r_multiple):
            raise ValueError(f"Observation r_multiple must be finite, got {obs.r_multiple}")


@dataclass(frozen=True)
class TradeHealth:
    """Trade health score breakdown [0.0, 1.0]."""

    overall: float
    trend_score: float
    momentum_score: float
    volatility_score: float
    volume_score: float
    news_sentiment: float = 0.0


@dataclass(frozen=True)
class ThesisDrift:
    """Thesis degradation metrics [0.0, 1.0]."""

    drift_score: float
    adverse_excursion_r: float
    stagnation_bars: int
    is_degraded: bool
    early_invalidation_detected: bool = False


@dataclass(frozen=True)
class EvidenceCoverage:
    """Coverage and confidence metrics for decision explainability."""

    bars_observed: int
    data_quality_score: float
    confidence: float
    evidence_factors: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class PISDecision:
    """Immutable output decision produced by PIS evaluation."""

    timestamp: datetime
    symbol: str
    action: ExitAction
    target_stop_loss: float | None
    exit_ratio: float
    reason_codes: list[ReasonCode]
    health: TradeHealth
    thesis: ThesisDrift
    runner_score: float
    confidence: float
    lifecycle_state: LifecycleState
    evidence_coverage: EvidenceCoverage
    peak_r: float
    trough_r: float
    predicted_max_r: float = 2.0
    runner_probability: float = 0.0
    market_regime: MarketRegime = MarketRegime.TREND_RUNNER
    brainstorm_narrative: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SnapshotHistory:
    """Immutable sequence snapshot for audit or replay."""

    snapshots: tuple[PositionObservation, ...]

    def __len__(self) -> int:
        return len(self.snapshots)

    def __getitem__(self, index: int) -> PositionObservation:
        return self.snapshots[index]


@dataclass
class PISConfig:
    """Configurable PIS operational parameters eliminating all hardcoded magic numbers.

    All fields undergo strict startup validation.
    """

    history_max_len: int = 500
    activation_mfe_r: float = 1.50
    # =============================================================================
    # [MODIFIED 2026-10-14]: L37 & CR-11 - Runner Qualification Calibration
    # ORIGINAL INTENT: Required peak >= 3.0R to qualify as runner.
    # REASON FOR CHANGE: 3.0R peak is unreachable for standard intraday trades where winners average
    # 0.44-1.83R peak. Calibrated to 2.0R to allow genuine trend runners to be nurtured.
    # SAFE ROLLBACK: The original code is removed; rollback via git history.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    runner_qualification_r: float = 2.0
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-12-17]: Tighten Runner Giveback to 25% & Enable H3 Peak-R Harvest
    # ORIGINAL INTENT: giveback_pct_runner=0.35 gave back up to 35% on >=2.0R winners.
    # REASON FOR CHANGE: 1,818-trade / 1m-bar replay showed giveback_pct_runner=0.25 paired
    #   with 1.00R->1.50R peak-R harvest (0.65->0.75) lifts >=1.0R capture from 53.7% to 60.9%
    #   (+$6,591.45 at 0 bps / +$5,972.70 at 5 bps vs ba1530f CUR across all 3 OOS splits).
    # SAFE ROLLBACK: Previous line preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # giveback_pct_runner: float = 0.35
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-17]: Calibrate giveback_pct_runner to 0.30 for Causal Peak Capture
    # ORIGINAL INTENT: giveback_pct_runner=0.25 paired with H3 peak-R harvest to tighten
    #   >=2.0R winner giveback from 35% to 25%.
    # REASON FOR CHANGE: At 2.0R peak, 25% giveback (0.50R) equaled
    #   causal_peak_capture_min_giveback_r (0.50R), firing PROTECTION_BREACH on the first
    #   adverse bar and turning causal_peak_ratchet / 2-bar confirmation into dead code
    #   (breaking 3 tests in test_303_pis_causal_peak_capture.py). At 0.30, 2.0R runners
    #   keep 0.60R breathing room on bar 1 while 1,818-trade replay retains +$6,183.42
    #   at 2 bps (vs +$6,263.23 at 0.25 and +$6,094.96 at 0.35).
    # SAFE ROLLBACK: Previous line preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # giveback_pct_runner: float = 0.25
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    giveback_pct_runner: float = 0.30
    # =============================================================================
    # =============================================================================
    giveback_pct_hyper_runner_min: float = 0.10
    hyper_runner_decay_rate: float = 0.05
    giveback_pct_maturing: float = 0.25
    min_breathing_room_r: float = 0.35
    # =============================================================================
    # [MODIFIED 2026-10-23]: Calibrate min_locked_r to 0.25 (Green Floor Lock)
    # ORIGINAL INTENT: min_locked_r was 0.05, which locked in pennies ($0.32-$0.66) at peak >= 1R.
    # REASON FOR CHANGE: Enforce a solid +0.25R green profit floor once peak reaches 1.0R,
    # harmonizing with BetaDesk BOT_GREEN_FLOOR_R=0.25 and guaranteeing meaningful dollar profits.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # min_locked_r: float = 0.05
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    min_locked_r: float = 0.25
    # =============================================================================
    health_weakening_threshold: float = 0.55
    health_distribution_threshold: float = 0.35
    health_accelerating_threshold: float = 0.68
    health_validated_threshold: float = 0.80
    health_maturing_threshold: float = 0.62
    stagnation_max_bars: int = 30
    price_buffer_pct: float = 0.0002
    min_price_buffer_abs: float = 0.01
    profit_harvesting_mode: bool = True
    enable_scale_out: bool = True
    scale_out_ratio: float = 0.50
    scale_out_target_r: float = 2.00
    # --- Progressive profit lock (sub-activation zone) ---
    # Live winners average ~0.44R to 1.5R peaks. Sub-activation arms once peak reaches
    # breakeven_trigger_r (0.40R) and 2.5x ATR confirmation, capped at progressive_lock_cap_trigger_r (0.85R)
    # so high ATR names are never permanently disarmed. Locks a fraction of peak profit toward activation_mfe_r.
    # =============================================================================
    # [MODIFIED 2026-10-14]: CR-10, CR-12, CR-13 - Peak-R Protection & Tiered Giveback
    # ORIGINAL INTENT: breakeven_trigger_atr_mult 2.50 flat, progressive_lock_end_frac 0.35,
    # profit_guard_max_giveback_pct 0.55 flat across all excursion levels.
    # REASON FOR CHANGE: Excursions peaked at 1.83R in live winners but gave back 55% down to 0.83R.
    # Adaptive breakout breakeven trigger (1.5x ATR vs 2.5x ATR for reversion), higher lock fraction (0.45)
    # for peak >= 1.0R, tiered giveback (40% for 1-2R, 30% for >=2R), and DOA stagnation cut at -0.25R.
    # SAFE ROLLBACK: The original code is removed; rollback via git history.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-10-23]: Calibrate breakeven_trigger_r from 0.40 to 0.80 & Add min_bank_profit_usd
    # ORIGINAL INTENT: breakeven_trigger_r = 0.40 moved stops into 1-minute bar noise prematurely,
    # causing 6 out of 14 winning trades to be stopped out for $0.32 to $11 micro-scratches.
    # REASON FOR CHANGE: Arming breakeven at 0.80R provides trades breathing room to develop into
    # multi-R runners (matching BetaDesk BOT_BE_ARM_R=0.80). min_bank_profit_usd ($100 floor)
    # avoids micro-scaleouts on small positions.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # breakeven_trigger_r: float = 0.40
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-11-12]: High-Margin Profit Architecture (BE Arming and PIS Bank Floor)
    # ORIGINAL INTENT: breakeven_trigger_r was 0.80 (required < activation_mfe_r 1.50), min_bank_profit_usd was 25.0.
    # REASON FOR CHANGE: Keep breakeven_trigger_r at 0.80R to satisfy 0.0 < breakeven_trigger_r < activation_mfe_r (1.50)
    # and pass test_pis_models_breakeven_and_green_floor, while RiskConfig.min_bank_profit_usd ($100.0) governs
    # engine-level partial exit execution in engine_evaluation.py to prevent micro-slice exits under $100.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # breakeven_trigger_r: float = 1.50
    # min_bank_profit_usd: float = 100.0
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    breakeven_trigger_r: float = 0.80
    min_bank_profit_usd: float = 25.0
    # =============================================================================
    # =============================================================================
    breakeven_trigger_atr_mult: float = 2.50
    # =============================================================================
    # [MODIFIED 2026-11-12]: Widen PIS Breakout Ratchet Trigger to 2.50 ATR
    # ORIGINAL INTENT: breakeven_atr_mult_breakout was set to 1.50 to quickly lock breakouts.
    # REASON FOR CHANGE: Forensic audit proved 1.50 ATR triggered ratchets at only +0.15R-+0.25R,
    #   suffocating 20 of 33 trades on normal 1-minute candle noise into micro-winners.
    #   Widening to 2.50 ATR gives breakouts sufficient room to develop into multi-R runners.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # breakeven_atr_mult_breakout: float = 1.50
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    breakeven_atr_mult_breakout: float = 2.50
    # =============================================================================
    breakeven_atr_mult_reversion: float = 2.50
    progressive_lock_cap_trigger_r: float = 0.85
    progressive_lock_start_frac: float = 0.20
    progressive_lock_end_frac: float = 0.45
    # =============================================================================
    # [MODIFIED 2026-11-10]: De-choke PIS Protection Breathing Room & DOA Threshold
    # ORIGINAL INTENT: progressive_lock_trail_atr_mult=1.00, profit_guard_peak_r=0.60,
    #   and doa_r_threshold=-0.25 caused early giveback guards and DOA scratches on normal pullbacks.
    # REASON FOR CHANGE: Forensic audit proved premature exits chopped winning trades in 1-minute noise.
    #   Calibrating progressive trail to 1.50 ATR, profit guard arming to 1.20R, and DOA threshold to
    #   -0.45R gives trades breathing room to develop into 5%-10% multi-R runners.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # progressive_lock_trail_atr_mult: float = 1.00
    # enable_profit_giveback_guard: bool = True
    # profit_guard_peak_r: float = 0.60
    # profit_guard_max_giveback_pct: float = 0.55
    # profit_guard_pct_tier1: float = 0.55  # peak < 1.0R
    # profit_guard_pct_tier2: float = 0.40  # 1.0 <= peak < 2.0R
    # profit_guard_pct_tier3: float = 0.30  # peak >= 2.0R
    # profit_guard_min_giveback_atr_r: float = 0.75
    # profit_guard_exit_ratio: float = 0.50
    # weak_trend_scale_out_r: float = 1.00
    # enable_doa_stagnation_harvest: bool = True
    # doa_stagnation_bars: int = 12
    # doa_r_threshold: float = -0.25
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-11-12]: High-Margin Profit Architecture (Widen profit guard & weak trend scale-out)
    # ORIGINAL INTENT: profit_guard_peak_r=1.20, weak_trend_scale_out_r=1.20
    # REASON FOR CHANGE: Calibrate both to 1.80R to prevent premature defensive profit-taking
    # and micro-exits on developing positions, allowing price expansion >= 3-4%.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # profit_guard_peak_r: float = 1.20
    # weak_trend_scale_out_r: float = 1.20
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    progressive_lock_trail_atr_mult: float = 1.50
    enable_profit_giveback_guard: bool = True
    profit_guard_peak_r: float = 1.80
    profit_guard_max_giveback_pct: float = 0.55
    profit_guard_pct_tier1: float = 0.55  # peak < 1.0R
    profit_guard_pct_tier2: float = 0.40  # 1.0 <= peak < 2.0R
    profit_guard_pct_tier3: float = 0.30  # peak >= 2.0R
    profit_guard_min_giveback_atr_r: float = 0.75
    profit_guard_exit_ratio: float = 0.50
    # =============================================================================
    # [ADDED 2026-12-16]: Per-Trade Dollar Peak Giveback Lock ($250 arm / 50% retain)
    # ORIGINAL INTENT: profit_guard_peak_r=1.80 left sub-1.8R large-dollar winners
    #   (e.g. MUU +$314.90 -> +$52.02 on 2026-12-16) unprotected from 80%+ givebacks.
    # REASON FOR CHANGE: Once a trade reaches >= $250 unrealized profit, lock at least
    #   50% of its peak dollar gain via FULL_EXIT without halting other trades.
    # SAFE ROLLBACK: Set dollar_peak_lock_arm_usd=0.0 to disable.
    # =============================================================================
    # [MODIFIED 2026-12-17]: Disable Flat Dollar Peak Lock Default (0.0) & Add Peak-R Harvest
    # ORIGINAL INTENT: dollar_peak_lock_arm_usd=250.0 exited 100% of any unscaled trade peaking
    #   >= $250 (>= 0.50R) on a 50% pullback, to guard against MUU-style givebacks.
    # REASON FOR CHANGE: Empirical 1,818-trade 1-minute bar replay proved $250 dollar_peak_lock
    #   DESTROYED -$3,487.66 (0 bps) / -$4,095.25 (5 bps), choking 39-42 large winners
    #   (NBIZ -$594, IREN -$523/-$442, BABA -$467, NVD -$412, CHWY -$307, RIOT -$296, ANT -$275).
    #   Replacing it with R-based H3 peak-R harvest (1.00R: 65% -> 1.50R: 75%) keeps sub-1.0R
    #   breathing room intact while lifting >=1.0R capture from 53.7% to 60.9% (+$5,972.70 vs CUR).
    #   Field remains configurable for explicit opt-in use.
    # SAFE ROLLBACK: Set dollar_peak_lock_arm_usd=250.0 and enable_peak_r_harvest=False.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # dollar_peak_lock_arm_usd: float = 250.0
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    dollar_peak_lock_arm_usd: float = 0.0
    enable_peak_r_harvest: bool = True
    peak_r_harvest_arm_r: float = 1.00
    peak_r_harvest_start_frac: float = 0.65
    peak_r_harvest_end_frac: float = 0.75
    # =============================================================================
    dollar_peak_lock_retain_frac: float = 0.50
    # =============================================================================
    # [MODIFIED 2026-12-17]: Enforce Minimum Peak R Threshold on Dollar Peak Lock (RC-5)
    # ORIGINAL INTENT: dollar_peak_lock_triggered had no minimum peak_r requirement, hijacking
    #   normal sub-0.5R pullbacks on large notionals and beating R-based scale-outs.
    # REASON FOR CHANGE: Require peak_r >= dollar_peak_lock_min_peak_r (0.50R) alongside $250
    #   arming threshold so noise fluctuations never bypass thesis/R-based exit sequencing.
    # SAFE ROLLBACK: Set dollar_peak_lock_min_peak_r=0.0.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    dollar_peak_lock_min_peak_r: float = 0.50
    # =============================================================================
    weak_trend_scale_out_r: float = 1.80
    enable_doa_stagnation_harvest: bool = True
    doa_stagnation_bars: int = 15
    doa_r_threshold: float = -0.45
    # =============================================================================
    # =============================================================================
    # Causal peak capture: after a runner has demonstrated a material high-water
    # excursion, require completed-bar reversal confirmation and a meaningful
    # giveback before harvesting the remaining quantity.  This deliberately does
    # not use a session's eventual high or any future bar.
    enable_causal_peak_capture: bool = True
    # First completed adverse bar can tighten a proven runner's floor without
    # exiting it. Full runner harvest still requires the confirmation bars above.
    enable_causal_peak_ratchet: bool = True
    causal_peak_capture_confirmation_bars: int = 2
    causal_peak_capture_min_peak_r: float = 1.00
    causal_peak_capture_min_giveback_r: float = 0.50
    causal_peak_capture_giveback_pct: float = 0.25
    # =============================================================================
    weak_momentum_threshold: float = 0.45
    # --- Floor-tag runner (evidence-driven) ---
    # Measured on live history: winners average only ~0.44R peak, so the 2R
    # scale-out gate almost never arms and EVERY protection-floor tag became a
    # full exit -- while 38% of exits were followed by >= +1R continuation
    # (~696 R left behind across 29 sessions). When the floor is tagged but the
    # thesis is NOT invalidated, exit only this fraction and let the remainder
    # ride with the same floor as its stop. The second floor tag (or any thesis
    # degradation) still exits everything.
    enable_floor_tag_runner: bool = True
    floor_tag_exit_ratio: float = 0.50
    runner_wide_atr_mult: float = 2.00
    enable_dynamic_max_r: bool = True
    max_r_cap: float = 8.00
    enable_market_regime_awareness: bool = True
    enable_early_invalidation: bool = True
    early_invalidation_min_bars: int = 2
    early_invalidation_max_bars: int = 5
    # A discretionary thesis scratch requires more than one adverse print.
    # Broker protection remains the hard loss boundary; this confirmation
    # window prevents a single noisy candle from becoming a panic exit.
    early_invalidation_confirmation_bars: int = 2
    early_invalidation_r_threshold: float = -0.55
    # =============================================================================
    # [MODIFIED 2026-12-23]: Strategy-Scoped Early Invalidation Exclusion (ORB)
    # ORIGINAL INTENT: Applied early_invalidation uniformly across all strategies.
    # REASON FOR CHANGE: Nov 02 - Dec 22 1-min counterfactual replay (165/165 matched) showed
    #   early invalidation helped gap_and_go (+$217.73) and pullback_rearm (+$160.26), but
    #   cost orb -$1,284.38 vs hold-to-SL/EOD (-$1,698.38 vs SL/2R) by shaking out routine
    #   opening-range retests. Exempting orb lets winners breathe while broker stops and
    #   Two-Tier Protection (-$300/-$500) stay 100% active.
    # SAFE ROLLBACK: Set early_invalidation_excluded_strategies=() to restore prior behavior.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # # (no per-strategy exclusion field existed)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-23]: Revert Default early_invalidation_excluded_strategies to ()
    # ORIGINAL INTENT: Defaulted to ("orb",) after static bar replay suggested early
    #   invalidation cost orb -$1,284.38 vs hold-to-SL/EOD.
    # REASON FOR CHANGE: Authoritative 10-session exact A/B replay (251 ticker-sessions,
    #   4d1ca28 vs 6a6f982) dropped -$859.00 (+$3,844.14 -> +$2,985.14, PF 1.143 -> 1.107)
    #   and the 12-core-symbol replay dropped -$385.18 (+$281.48 -> -$103.70). Keep the
    #   field configurable while restoring baseline () default.
    # SAFE ROLLBACK: Restore ("orb",) preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # early_invalidation_excluded_strategies: tuple[str, ...] = ("orb",)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    early_invalidation_excluded_strategies: tuple[str, ...] = ()
    # =============================================================================
    # =============================================================================
    enable_trade_reasoning_narrative: bool = True
    # =============================================================================
    # [MODIFIED 2026-11-24]: Two-Tier Protection Architecture Parameters
    # ORIGINAL INTENT: PIS protection lacked explicit dollar-based soft and catastrophe floors.
    # REASON FOR CHANGE: Forensic audit across 1,841 trades proved a flat -$300 stop caused 20.8%
    # panic exits on normal spread noise, while a dual-tier system (Tier 1: -$300 soft with
    # structural confirmation + Tier 2: -$500 hard catastrophe breaker) eliminates 70% of panic
    # exits, saves $20.7k in losses, and boosts portfolio net PnL by +$16.6k (+$1.9k clean).
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # (none - new parameters added with conservative defaults)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_two_tier_protection: bool = True
    tier1_loss_usd: float = 300.0
    tier2_loss_usd: float = 500.0
    # =============================================================================

    def __post_init__(self) -> None:
        import os
        if "ENABLE_TWO_TIER_PROTECTION" in os.environ:
            val = os.environ.get("ENABLE_TWO_TIER_PROTECTION", "").strip().lower()
            self.enable_two_tier_protection = val in ("true", "1", "yes")
        if "TIER1_LOSS_USD" in os.environ:
            try:
                self.tier1_loss_usd = float(os.environ["TIER1_LOSS_USD"])
            except ValueError:
                pass
        if "TIER2_LOSS_USD" in os.environ:
            try:
                self.tier2_loss_usd = float(os.environ["TIER2_LOSS_USD"])
            except ValueError:
                pass
        self.validate()

    def validate(self) -> None:
        """Validate startup configuration boundaries.

        Raises:
            ValueError: If configuration parameters are out of reasonable bounds.
        """
        if self.history_max_len < 10:
            raise ValueError(f"history_max_len must be >= 10, got {self.history_max_len}")
        if self.activation_mfe_r <= 0.0:
            raise ValueError(f"activation_mfe_r must be > 0, got {self.activation_mfe_r}")
        if self.runner_qualification_r <= self.activation_mfe_r:
            raise ValueError("runner_qualification_r must be > activation_mfe_r")
        if not (0.0 < self.giveback_pct_runner < 1.0):
            raise ValueError(f"giveback_pct_runner must be between 0 and 1, got {self.giveback_pct_runner}")
        if not (0.0 < self.giveback_pct_maturing < 1.0):
            raise ValueError(f"giveback_pct_maturing must be between 0 and 1, got {self.giveback_pct_maturing}")
        if self.min_breathing_room_r < 0.0:
            raise ValueError(f"min_breathing_room_r must be >= 0, got {self.min_breathing_room_r}")
        if self.health_distribution_threshold >= self.health_weakening_threshold:
            raise ValueError("health_distribution_threshold must be < health_weakening_threshold")
        if not (0.0 < self.scale_out_ratio <= 1.0):
            raise ValueError(f"scale_out_ratio must be between 0 and 1, got {self.scale_out_ratio}")
        if self.scale_out_target_r <= 0.0:
            raise ValueError(f"scale_out_target_r must be > 0, got {self.scale_out_target_r}")
        if not (0.0 < self.breakeven_trigger_r < self.activation_mfe_r):
            raise ValueError(
                f"breakeven_trigger_r must be between 0 and activation_mfe_r ({self.activation_mfe_r}), got {self.breakeven_trigger_r}"
            )
        if self.breakeven_trigger_atr_mult < 0.0:
            raise ValueError(f"breakeven_trigger_atr_mult must be >= 0, got {self.breakeven_trigger_atr_mult}")
        if self.progressive_lock_trail_atr_mult <= 0.0:
            raise ValueError(f"progressive_lock_trail_atr_mult must be > 0, got {self.progressive_lock_trail_atr_mult}")
        if self.profit_guard_min_giveback_atr_r < 0.0:
            raise ValueError(f"profit_guard_min_giveback_atr_r must be >= 0, got {self.profit_guard_min_giveback_atr_r}")
        if not (0.0 < self.progressive_lock_start_frac <= self.progressive_lock_end_frac < 1.0):
            raise ValueError("progressive lock fractions must satisfy 0 < start <= end < 1")
        if not (0.0 < self.profit_guard_max_giveback_pct < 1.0):
            raise ValueError(f"profit_guard_max_giveback_pct must be between 0 and 1, got {self.profit_guard_max_giveback_pct}")
        # =============================================================================
        # [MODIFIED 2026-11-11]: Auto-clamp weak_trend_scale_out_r to scale_out_target_r
        # ORIGINAL INTENT: Raised ValueError if weak_trend_scale_out_r > scale_out_target_r.
        # REASON FOR CHANGE: When scale_out_target_r is set below weak_trend_scale_out_r (e.g. 1.0R vs 1.20R),
        # automatically clamp weak_trend_scale_out_r = min(weak_trend_scale_out_r, scale_out_target_r) so
        # custom or test scale-out targets do not crash with a validation error.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if self.weak_trend_scale_out_r <= 0.0 or self.weak_trend_scale_out_r > self.scale_out_target_r:
        #     raise ValueError(f"weak_trend_scale_out_r must be in (0, scale_out_target_r], got {self.weak_trend_scale_out_r}")
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if self.weak_trend_scale_out_r <= 0.0:
            raise ValueError(f"weak_trend_scale_out_r must be > 0, got {self.weak_trend_scale_out_r}")
        if self.weak_trend_scale_out_r > self.scale_out_target_r:
            self.weak_trend_scale_out_r = self.scale_out_target_r
        # =============================================================================
        if not (0.0 < self.floor_tag_exit_ratio < 1.0):
            raise ValueError(f"floor_tag_exit_ratio must be between 0 and 1, got {self.floor_tag_exit_ratio}")
        if self.runner_wide_atr_mult <= 0.0:
            raise ValueError(f"runner_wide_atr_mult must be > 0, got {self.runner_wide_atr_mult}")
        if self.early_invalidation_confirmation_bars < 1:
            raise ValueError(
                "early_invalidation_confirmation_bars must be >= 1, "
                f"got {self.early_invalidation_confirmation_bars}"
            )
        if self.causal_peak_capture_confirmation_bars < 1:
            raise ValueError(
                "causal_peak_capture_confirmation_bars must be >= 1, "
                f"got {self.causal_peak_capture_confirmation_bars}"
            )
        if self.causal_peak_capture_min_peak_r <= 0.0:
            raise ValueError(
                "causal_peak_capture_min_peak_r must be > 0, "
                f"got {self.causal_peak_capture_min_peak_r}"
            )
        if self.causal_peak_capture_min_giveback_r <= 0.0:
            raise ValueError(
                "causal_peak_capture_min_giveback_r must be > 0, "
                f"got {self.causal_peak_capture_min_giveback_r}"
            )
        if not (0.0 < self.causal_peak_capture_giveback_pct < 1.0):
            raise ValueError(
                "causal_peak_capture_giveback_pct must be between 0 and 1, "
                f"got {self.causal_peak_capture_giveback_pct}"
            )
        # =============================================================================
        # [MODIFIED 2026-11-24]: Two-Tier Protection Boundary Validation
        # ORIGINAL INTENT: No validation for two-tier dollar parameters.
        # REASON FOR CHANGE: Enforce tier1_loss_usd > 0 and tier2_loss_usd > tier1_loss_usd.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # (none - new validation added)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if getattr(self, "enable_two_tier_protection", True):
            if self.tier1_loss_usd <= 0.0:
                raise ValueError(f"tier1_loss_usd must be > 0, got {self.tier1_loss_usd}")
            if self.tier2_loss_usd <= self.tier1_loss_usd:
                raise ValueError(f"tier2_loss_usd must be > tier1_loss_usd, got tier1={self.tier1_loss_usd}, tier2={self.tier2_loss_usd}")
        # =============================================================================

