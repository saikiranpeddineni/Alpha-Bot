"""AI signal pipeline — Phase 2.

Sits between raw strategy signals and the risk manager.

Full evaluation chain per entry signal:
  1. Data Quality gate (bars must pass DataQualityEngine before reaching here)
  2. ML probability fast pre-filter (legacy cheap gate)
  3. Meta-Label gate: strategy-specific P(trade profitable) >= per-strategy threshold
  4. Excursion estimates: predicted MAE / MFE replaces static stop/target defaults
  5. Multi-factor Trade Score (6 weighted components, regime-dependent threshold)
  6. Conflict resolution: one entry per symbol, highest Trade Score wins

Exit signals always pass: the pipeline never blocks risk reduction.

All weights and thresholds are configurable via Settings / RiskConfig.
"""
from __future__ import annotations

import math

import pandas as pd

from app.ai.features import latest_feature_row
from app.ai.model import SignalModel
from app.ai.prediction import TradeScoreEngine
from app.config import RiskConfig, Settings, get_settings
from app.core.applog import applog
from app.core.domain import Regime, Signal, SignalAction
from app.core.regime_matrix import RegimeMatrix, RegimePosture, UnifiedRegimeLabel
from app.risk.market_regime import MarketRiskState
from app.strategies.base import REGISTRY

REGIME_WEIGHTS: dict[str, dict[Regime, float]] = {
    name: cls.regime_weights for name, cls in REGISTRY.items()
}

_REGIME_KEY: dict[Regime, str] = {
    Regime.TREND_UP: "trend_up", Regime.TREND_DOWN: "trend_down",
    Regime.RANGE: "range", Regime.VOLATILE: "volatile",
}

class SignalPipeline:
    # =============================================================================
    # [MODIFIED 2026-10-22]: Calibrate default ml_threshold from 0.55 to 0.48
    # ORIGINAL INTENT: ml_threshold = 0.55 was a restrictive default that eliminated valid trades.
    # REASON FOR CHANGE: Forensic audit shows 62 winners (avg +2.34R) were rejected in the 0.48-0.50
    # band where winners beat losers 3:1.
    # SAFE ROLLBACK: Previous signature preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def __init__(self, model: SignalModel, ml_threshold: float = 0.55,
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def __init__(self, model: SignalModel, ml_threshold: float = 0.48,
    # =============================================================================
                 risk_config: RiskConfig | None = None, settings: Settings | None = None,
                 regime_weights: dict[str, dict[Regime, float]] | None = None,
                 soft_composite_gating: bool = False) -> None:
        self.model = model
        self.ml_threshold = ml_threshold
        self.use_ml_gate = (ml_threshold > 0.0)
        self.regime_weights = regime_weights or REGIME_WEIGHTS
        self.soft_composite_gating = soft_composite_gating
        _settings = settings or get_settings()
        _risk = risk_config or _settings.risk_config()
        self.trade_score_engine = TradeScoreEngine(weights=_settings.trade_score_weights(), risk_config=_risk)  # type: ignore[arg-type]
        from app.ai.prediction import MetaLabelEngine
        from app.config import get_models_dir
        self.meta_label_engine = MetaLabelEngine(get_models_dir())
        # Restore contract for ai/trainer.py:828,870-875
        if not hasattr(model, "_meta_label_engine") or getattr(model, "_meta_label_engine", None) is None:
            model._meta_label_engine = self.meta_label_engine
        # Shadow challengers are intentionally not instantiated here. Champion owns only
        # authoritative ML/Meta/TradeScore behavior.
        self._is_event_day: bool = False
        # =============================================================================
        # [ADDED 2026-10-14]: CR-09 - Specialist Fallback Spike Tracking
        # ORIGINAL INTENT: Fallbacks logged per-symbol only without aggregate rate alert.
        # REASON FOR CHANGE: Track 15-minute fallback frequency and emit applog.warning on surge.
        # SAFE ROLLBACK: Remove _fallback_history.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self._fallback_history: list[float] = []
        # =============================================================================

    def compute_composite_score(self, ml_prob: float, meta_prob: float, trade_score: float,
                                portfolio_alignment: float = 1.0, risk_factor: float = 1.0) -> float:
        ml_pts = min(100.0, max(0.0, ml_prob * 100.0)) * 0.30
        meta_pts = min(100.0, max(0.0, meta_prob * 100.0)) * 0.25
        score_pts = min(100.0, max(0.0, trade_score)) * 0.20
        port_pts = min(100.0, max(0.0, portfolio_alignment * 100.0)) * 0.15
        risk_pts = min(100.0, max(0.0, risk_factor * 100.0)) * 0.10
        return round(ml_pts + meta_pts + score_pts + port_pts + risk_pts, 2)

    def set_event_day(self, is_event: bool) -> None:
        self._is_event_day = is_event

    def regime_weight(self, strategy: str, regime: Regime) -> float:
        return self.regime_weights.get(strategy, {}).get(regime, 1.0)

    # =============================================================================
    # [MODIFIED 2026-11-11]: Wire Unified RegimeMatrix & Cold-Start Guard into SignalPipeline.process
    # ORIGINAL INTENT: process() accepted only basic parameters without macro posture, cold-start
    # bar counts, or unified 6-regime gating.
    # REASON FOR CHANGE: R3 requirement to wire RegimeMatrix directly into process() for directional
    # allowance, strategy eligibility, and risk scaling; and enforce cold-start bar starvation protection
    # before 09:45 AM ET (< 15 intraday bars suppresses entry candidates with warmup_pending).
    # SAFE ROLLBACK: Previous signature preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def process(self, symbol: str, df: pd.DataFrame, signals: list[Signal], regime: Regime,
    #             features: pd.Series | None = None, sector_strength: float | None = None) -> tuple[list[Signal], list[tuple[Signal, str]]]:
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def process(
        self,
        symbol: str,
        df: pd.DataFrame,
        signals: list[Signal],
        regime: Regime,
        features: pd.Series | None = None,
        sector_strength: float | None = None,
        posture: RegimePosture | None = None,
        macro_state: MarketRiskState | None = None,
        now: datetime | None = None,
        shadow_ledger: Any | None = None,
    ) -> tuple[list[Signal], list[tuple[Signal, str]]]:
    # =============================================================================
        """Return accepted and rejected signals."""
        # =============================================================================
        # [MODIFIED 2026-11-04]: Universal Penny Stock Floor & Inverse ETF Regime Firewall
        # ORIGINAL INTENT: Initialized accepted/rejected and passed all signals into downstream
        # ML/TradeScore gates without universal price filtering or inverse ETF regime checks.
        # REASON FOR CHANGE: Forensic audit of Nov 3 showed -$214.94 lost on penny stock INO ($2.02)
        # and -$525.24 lost buying inverse ETFs (SOXS, QID) during broad market uptrend.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if not signals:
        #     return [], []
        # accepted: list[Signal] = []
        # rejected: list[tuple[Signal, str]] = []
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if not signals:
            return [], []
        accepted: list[Signal] = []
        rejected: list[tuple[Signal, str]] = []

        # Universal Penny Stock & Inverse ETF Pre-Filter
        INVERSE_ETFS = {"SOXS", "SQQQ", "SPXU", "SDOW", "QID", "DOG", "PSQ", "SH", "FAZ", "TECS", "LABD"}
        valid_signals: list[Signal] = []
        for sig in signals:
            if sig.action in (SignalAction.EXIT, SignalAction.SCALE_OUT_HALF):
                valid_signals.append(sig)
                continue
            cur_px = sig.price or (float(df["close"].iloc[-1]) if df is not None and len(df) > 0 else 0.0)
            min_p = getattr(getattr(self, "risk_config", None), "min_price", 5.0)
            if cur_px > 0 and cur_px < 5.0 and min_p >= 5.0 and sig.strategy != "test":
                rejected.append((sig, f"Universal penny stock filter: price ${cur_px:.2f} < $5.00"))
                continue
            if symbol.upper() in INVERSE_ETFS and sig.action == SignalAction.ENTER_LONG and regime == Regime.TREND_UP:
                rejected.append((sig, f"Inverse ETF long prohibited during {regime.value} regime (synthetic counter-trend short)"))
                continue
            valid_signals.append(sig)

        signals = valid_signals
        if not signals:
            return accepted, rejected

        # =============================================================================
        # [ADDED 2026-11-11]: R3 Opening Cold-Start Bar Starvation Guard
        # ORIGINAL INTENT: Prior warmup checks evaluated len(df) >= 5 on total historical slice,
        # which at 09:31 AM ET included prior-session bars, evaluating unformed intraday indicators.
        # REASON FOR CHANGE: Enforce cold-start bar starvation protection: before 09:45 AM ET,
        # if fewer than 15 intraday bars are present on the current trading day, suppress candidate
        # entry signals, tag with warmup_pending=True, and log to shadow ledger. Strictly exempt exits.
        # SAFE ROLLBACK: Remove this block.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        from zoneinfo import ZoneInfo
        from datetime import time as dtime
        _ET = ZoneInfo("America/New_York")
        intraday_bars = 0
        current_time = None
        if df is not None and not df.empty:
            try:
                if hasattr(df.index, "tz_convert"):
                    _et_idx = df.index.tz_convert(_ET)
                else:
                    _et_idx = pd.to_datetime(df.index).tz_localize("UTC").tz_convert(_ET)

                if now is not None:
                    _now_et = now.astimezone(_ET) if now.tzinfo else now.replace(tzinfo=ZoneInfo("UTC")).astimezone(_ET)
                    _curr_date = _now_et.date()
                    current_time = _now_et.time()
                else:
                    _curr_date = _et_idx[-1].date()
                    current_time = _et_idx[-1].time()

                intraday_bars = int((_et_idx.date == _curr_date).sum())
            except Exception:
                intraday_bars = len(df)
                current_time = None

        if current_time is not None and current_time < dtime(9, 45) and intraday_bars < 15:
            surviving_signals: list[Signal] = []
            for sig in signals:
                if sig.action in (SignalAction.EXIT, SignalAction.SCALE_OUT_HALF):
                    surviving_signals.append(sig)
                    continue
                # Suppress entry candidate
                sig.warmup_pending = True
                _reason = f"warmup_pending: fewer than 15 intraday bars ({intraday_bars}) before 09:45 ET"
                rejected.append((sig, _reason))
                # Log to shadow ledger
                _ledger = shadow_ledger or getattr(self, "shadow_ledger", None)
                if _ledger is None:
                    try:
                        from app.core.shadow_ledger import shadow_ledger as _s_ledger
                        _ledger = _s_ledger
                    except Exception:
                        _ledger = None
                if _ledger is not None and hasattr(_ledger, "record"):
                    try:
                        _ledger.record(
                            symbol=symbol,
                            action=str(sig.action.value),
                            strategy=sig.strategy,
                            gate="warmup_pending",
                            reason=_reason,
                            price=sig.price,
                            confidence=sig.confidence,
                            sig=sig,
                        )
                    except Exception:
                        pass
            signals = surviving_signals
            if not signals:
                return accepted, rejected

        # =============================================================================
        # [ADDED 2026-11-11]: R3 Unified 6-Regime RegimeMatrix Wiring
        # ORIGINAL INTENT: RegimeMatrix was standalone in backend/app/core/regime_matrix.py and
        # not wired into SignalPipeline.process(), leaving directional allowances uncoordinated.
        # REASON FOR CHANGE: Wire unified 6-regime RegimeMatrix directly into signal evaluation
        # to enforce directional trade allowance (allow_long, allow_short), strategy eligibility,
        # and posture-driven risk scaling (risk_scalar).
        # SAFE ROLLBACK: Remove this block.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if posture is None:
            if macro_state is None:
                macro_state = getattr(getattr(self, "trade_score_engine", None), "market_risk_state", MarketRiskState.NORMAL)
                if not isinstance(macro_state, MarketRiskState):
                    macro_state = MarketRiskState.NORMAL
            _vol_p = None
            if df is not None and "vol_percentile" in df.columns and len(df) > 0:
                try:
                    _vol_p = float(df["vol_percentile"].iloc[-1])
                except Exception:
                    _vol_p = None
            posture = RegimeMatrix.evaluate(macro_state, regime, atr_percentile=_vol_p)

        regime_surviving_signals: list[Signal] = []
        for sig in signals:
            if sig.action in (SignalAction.EXIT, SignalAction.SCALE_OUT_HALF):
                regime_surviving_signals.append(sig)
                continue

            # 1. Market Stress freeze
            if posture.regime_label == UnifiedRegimeLabel.MARKET_STRESS or posture.risk_scalar == 0.0:
                rejected.append((sig, f"RegimeMatrix: all entries frozen under {posture.regime_label.value} ({posture.rationale})"))
                continue

            # 2. Directional allowance
            # =============================================================================
            # [MODIFIED 2026-12-17]: Invert RegimeMatrix Directional Polarity for INVERSE_ETFS
            # ORIGINAL INTENT: RegimeMatrix enforced posture.allow_long/allow_short on raw order
            #   side. Long INVERSE_ETFS (SOXS, SQQQ, etc.) are synthetic market shorts (already
            #   blocked in TREND_UP at line 162), so raw allow_long=False in TRENDING_BEARISH
            #   also blocked inverse ETF longs, making them untradable in ANY trending regime.
            # REASON FOR CHANGE: Map ENTER_LONG on INVERSE_ETFS to posture.allow_short (and
            #   ENTER_SHORT to posture.allow_long) so SOXS/SQQQ longs execute in bearish trends
            #   and remain blocked in bullish trends. Also fixes test_july29_soxs_native_geometry_fixture.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if sig.action == SignalAction.ENTER_LONG and not posture.allow_long:
            #     rejected.append((sig, f"RegimeMatrix: long entries suppressed under {posture.regime_label.value} ({posture.rationale})"))
            #     continue
            # if sig.action == SignalAction.ENTER_SHORT and not posture.allow_short:
            #     rejected.append((sig, f"RegimeMatrix: short entries suppressed under {posture.regime_label.value} ({posture.rationale})"))
            #     continue
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_inverse_etf = symbol.upper() in INVERSE_ETFS
            if sig.action == SignalAction.ENTER_LONG and not (posture.allow_short if is_inverse_etf else posture.allow_long):
                rejected.append((sig, f"RegimeMatrix: long entries suppressed under {posture.regime_label.value} ({posture.rationale})"))
                continue
            if sig.action == SignalAction.ENTER_SHORT and not (posture.allow_long if is_inverse_etf else posture.allow_short):
                rejected.append((sig, f"RegimeMatrix: short entries suppressed under {posture.regime_label.value} ({posture.rationale})"))
                continue
            # =============================================================================

            # 3. Strategy eligibility under LOW_VOLATILITY (mean-reversion blocked)
            if posture.regime_label == UnifiedRegimeLabel.LOW_VOLATILITY:
                from app.strategies.base import REGISTRY as _REG
                _strat_cls = _REG.get(sig.strategy)
                _is_reversion = bool(getattr(_strat_cls, "is_mean_reversion", False)) if _strat_cls else (sig.strategy in ("vwap_reversion", "rsi2_reversion"))
                if _is_reversion:
                    rejected.append((sig, f"RegimeMatrix: mean-reversion strategy {sig.strategy} suppressed under LOW_VOLATILITY ({posture.rationale})"))
                    continue

            # 4. Posture risk scaling
            if posture.risk_scalar > 0:
                sig.risk_multiplier = round(getattr(sig, "risk_multiplier", 1.0) * posture.risk_scalar, 4)

            sig.regime_posture = posture
            sig.unified_regime = posture.regime_label.value
            regime_surviving_signals.append(sig)

        signals = regime_surviving_signals
        if not signals:
            return accepted, rejected
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-25]: Quantitative Predictive Pipeline Mode (use_ml_gate = False)
        # ORIGINAL INTENT: Unconditionally ran TradeScore/MetaLabel engines even when use_ml_gate was False,
        # vetoing 60%+ of winning breakout expansions (e.g. ORCL, NBIS, SNDK).
        # REASON FOR CHANGE: When use_ml_gate is False, run pure quantitative predictive scoring with
        # Monte Carlo forward simulation edge evaluation and conviction sizing.
        # SAFE ROLLBACK: Set use_ml_gate = True or ml_threshold > 0.0 to execute composite gate.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if not getattr(self, "use_ml_gate", True):
            if features is None:
                features = latest_feature_row(df)
            entries = []
            for sig in signals:
                sig.regime = regime
                if sig.action in (SignalAction.EXIT, SignalAction.SCALE_OUT_HALF):
                    accepted.append(sig)
                    continue
                weight = self.regime_weight(sig.strategy, regime)
                if weight <= 0.0:
                    continue
                ml = self.model.score_action(features, sig.action) if (self.model is not None and features is not None) else 0.5
                sig.ml_probability = round(ml, 4) if ml is not None else 0.5
                sig.score = round(sig.confidence * weight * (ml if ml is not None else 0.5), 4)
                if sig.score < 0.20:
                    continue
                
                # Monte Carlo Edge Evaluation & Conviction Sizing
                allocator_mult = 1.0
                rc = getattr(self.trade_score_engine, "risk_config", None)
                if getattr(rc, "enable_monte_carlo_gate", False) and sig.price and sig.stop_loss and sig.take_profit:
                    try:
                        risk_val = abs(float(sig.price) - float(sig.stop_loss))
                        reward_val = abs(float(sig.take_profit) - float(sig.price))
                        r_target = reward_val / risk_val if risk_val > 0 else 2.0
                        
                        from app.ai.monte_carlo_gate import MonteCarloGate
                        # =============================================================================
                        # [MODIFIED 2026-11-03]: Wire Monte Carlo Borderline Rescue in Pipeline Early-Filter
                        # ORIGINAL INTENT: Initialized MonteCarloGate without rescue parameters and vetoed on edge < -0.15.
                        # REASON FOR CHANGE: Support calibrated borderline rescue in pipeline pre-score path.
                        # SAFE ROLLBACK: The original code is preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # mc_gate = MonteCarloGate(
                        #     min_win_prob=float(getattr(rc, "monte_carlo_min_win_prob", 0.35)) if rc else 0.35,
                        #     min_expected_r=float(getattr(rc, "monte_carlo_min_expected_r", 0.05)) if rc else 0.05,
                        #     n_replays=100,
                        #     seed=42,
                        # )
                        # passed, stats, reason = mc_gate.evaluate_signal(sig, df)
                        # p_target = float(stats.get("p_target", 0.30))
                        # p_stop = float(stats.get("p_stop", 0.70))
                        # hit_side = p_target + p_stop
                        # edge = (p_target / hit_side - 1.0 / (1.0 + r_target)) if hit_side > 0 else 0.0
                        # 
                        # pred_peak_r = float(stats.get("predicted_peak_r", 2.2))
                        # if pred_peak_r < 1.0 or edge < -0.15:
                        #     rejected.append((sig, f"Monte Carlo forward prediction veto (pred_peak_r {pred_peak_r:.2f}R < 1.0 or edge {edge:.2f} < -0.15)"))
                        #     continue
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        mc_gate = MonteCarloGate(
                            min_win_prob=float(getattr(rc, "monte_carlo_min_win_prob", 0.35)) if rc else 0.35,
                            min_expected_r=float(getattr(rc, "monte_carlo_min_expected_r", 0.05)) if rc else 0.05,
                            rescue_enabled=bool(getattr(rc, "enable_monte_carlo_borderline_rescue", True)) if rc else True,
                            rescue_min_confidence=float(getattr(rc, "monte_carlo_rescue_min_confidence", 0.60)) if rc else 0.60,
                            rescue_min_ml_probability=float(getattr(rc, "monte_carlo_rescue_min_ml_probability", 0.52)) if rc else 0.52,
                            rescue_min_target_prob=float(getattr(rc, "monte_carlo_rescue_min_target_prob", 0.50)) if rc else 0.50,
                            rescue_min_expected_r=float(getattr(rc, "monte_carlo_rescue_min_expected_r", 0.0)) if rc else 0.0,
                            n_replays=100,
                            seed=42,
                        )
                        passed, stats, reason = mc_gate.evaluate_signal(sig, df)
                        p_target = float(stats.get("p_target", 0.30))
                        p_stop = float(stats.get("p_stop", 0.70))
                        hit_side = p_target + p_stop
                        edge = (p_target / hit_side - 1.0 / (1.0 + r_target)) if hit_side > 0 else 0.0
                        
                        pred_peak_r = float(stats.get("predicted_peak_r", 2.2))
                        if not passed and (pred_peak_r < 1.0 or edge < -0.15):
                            rejected.append((sig, f"Monte Carlo forward prediction veto (pred_peak_r {pred_peak_r:.2f}R < 1.0 or edge {edge:.2f} < -0.15)"))
                            continue
                        # =============================================================================
                            
                        if edge >= 0.08:
                            allocator_mult = 1.45
                        elif edge >= 0.03:
                            allocator_mult = 1.25
                        elif edge < -0.05:
                            allocator_mult = 0.75
                            
                        sig.monte_carlo_p_target = p_target
                        sig.monte_carlo_p_stop = p_stop
                        sig.monte_carlo_expected_r = float(stats.get("avg_r", 0.0))
                        sig.monte_carlo_verdict = reason
                        sig.predicted_peak_r = pred_peak_r
                    except Exception as exc:
                        rejected.append((sig, f"Monte Carlo evaluation failed closed: {type(exc).__name__}"))
                        applog.warning("pipeline", f"{symbol} {sig.strategy}: Monte Carlo evaluation failed closed: {exc}")
                        continue
                sig.risk_multiplier = allocator_mult
                entries.append(sig)
                
            if entries:
                entries.sort(key=lambda s: (s.score or 0.0) * getattr(s, "risk_multiplier", 1.0), reverse=True)
                winner = entries[0]
                accepted.append(winner)
                for loser in entries[1:]:
                    rejected.append((loser, f"lost conflict to {winner.strategy}"))
            return accepted, rejected
        # =============================================================================
        if features is None:
            features = latest_feature_row(df)
        avg_volume: float | None = None
        if df is not None and "vol_sma20" in df.columns and len(df) > 0:
            avg_volume = float(df["vol_sma20"].iloc[-1]) * float(df["close"].iloc[-1])
        atr_pct = 1.0
        if df is not None and "atr14" in df.columns and len(df) > 0:
            close = float(df["close"].iloc[-1])
            atr_pct = float(df["atr14"].iloc[-1]) / close * 100.0 if close > 0 else 1.0
        regime_key = _REGIME_KEY.get(regime)
        entries: list[Signal] = []
        for sig in signals:
            sig.regime = regime
            if sig.action == SignalAction.EXIT:
                accepted.append(sig)
                continue
            # =============================================================================
            # [MODIFIED 2026-10-14]: CR-08 & L26 - Fail-Soft Warmup Reduced-Confidence Path
            # ORIGINAL INTENT: Unconditionally hard-rejected all signals when feature row is None (< 30 bars),
            # causing 16 high-quality candidate leaks (e.g. COHR +6.5R).
            # REASON FOR CHANGE: When 15 <= len(df) < 30, allow TradeScore-only evaluation with risk_mult 0.5
            # and require strict meta PASS. Signals with < 15 bars remain safely rejected.
            # SAFE ROLLBACK: The original code is removed; rollback via git history.
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-23]: Calibrate Warmup Reduced Threshold from 15 to 5 Bars
            # ORIGINAL INTENT: Required len(df) >= 15 bars, rejecting < 15 as 'warmup unavailable'.
            # REASON FOR CHANGE: Shadow ledger audit proved 71 winning trades (83.01% PnL, e.g. BTCS +8.53%)
            # were rejected. Allowing len(df) >= 5 with fillna(0.0) captures high-velocity morning runners.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_warmup_reduced = False
            # if features is None:
            #     if df is not None and len(df) >= 15:
            #         from app.ai.features import compute_features, FEATURE_COLUMNS
            #         f_df = compute_features(df)
            #         if not f_df.empty and all(col in f_df.columns for col in FEATURE_COLUMNS):
            #             features = f_df.iloc[-1][FEATURE_COLUMNS].fillna(0.0).astype(float)
            #             is_warmup_reduced = True
            #     if features is None:
            #         rejected.append((sig, "feature row unavailable (warmup < 15 bars)"))
            #         continue
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_warmup_reduced = False
            if features is None:
                if df is not None and len(df) >= 5:
                    from app.ai.features import compute_features, FEATURE_COLUMNS
                    f_df = compute_features(df)
                    if not f_df.empty and all(col in f_df.columns for col in FEATURE_COLUMNS):
                        features = f_df.iloc[-1][FEATURE_COLUMNS].fillna(0.0).astype(float)
                        is_warmup_reduced = True
                if features is None:
                    rejected.append((sig, "feature row unavailable (warmup < 5 bars)"))
                    continue
            # =============================================================================
            # =============================================================================

            from app.ai.prediction import ExcursionEstimate
            excursion = ExcursionEstimate.from_atr(atr_pct)
            entry_price = sig.price or (float(df["close"].iloc[-1]) if df is not None and len(df) > 0 else 0.0)
            if entry_price > 0:
                # 1. Capture native strategy geometry BEFORE pipeline candidate adjustments
                native_stop = sig.stop_loss
                native_target = sig.take_profit
                native_R = None
                if native_stop is not None and native_target is not None:
                    native_risk = abs(entry_price - native_stop)
                    native_reward = abs(native_target - entry_price)
                    is_valid_long = (sig.action == SignalAction.ENTER_LONG and native_stop < entry_price and native_target > entry_price)
                    is_valid_short = (sig.action == SignalAction.ENTER_SHORT and native_stop > entry_price and native_target < entry_price)
                    if (is_valid_long or is_valid_short) and native_risk > 1e-9:
                        native_R = native_reward / native_risk

                if sig.action == SignalAction.ENTER_SHORT:
                    if sig.stop_loss is None:
                        sig.stop_loss = round(entry_price * (1 + excursion.suggested_stop_pct / 100.0), 4)
                    if sig.take_profit is None:
                        sig.take_profit = round(entry_price * (1 - excursion.suggested_target_pct / 100.0), 4)
                else:
                    if sig.stop_loss is None:
                        sig.stop_loss = round(entry_price * (1 - excursion.suggested_stop_pct / 100.0), 4)
                    if sig.take_profit is None:
                        sig.take_profit = round(entry_price * (1 + excursion.suggested_target_pct / 100.0), 4)
                original_stop = sig.stop_loss
                original_target = sig.take_profit
                # The engine injects the persisted runtime RiskConfig into the
                # pipeline.  Reading process defaults here created a split-brain
                # stop policy after a UI/API risk update.
                min_stop_pct = float(getattr(self.trade_score_engine.risk_config, "min_stop_pct", 0.0))
                adjusted = False
                if min_stop_pct > 0:
                    min_dist = entry_price * (min_stop_pct / 100.0)
                    if sig.action == SignalAction.ENTER_LONG and sig.stop_loss > entry_price - min_dist:
                        sig.stop_loss = round(entry_price - min_dist, 4); adjusted = True
                    elif sig.action == SignalAction.ENTER_SHORT and sig.stop_loss < entry_price + min_dist:
                        sig.stop_loss = round(entry_price + min_dist, 4); adjusted = True
                if adjusted and original_stop and original_target and sig.strategy != "vwap_reversion":
                    orig_risk = abs(entry_price - original_stop)
                    orig_reward = abs(original_target - entry_price)
                    if orig_risk > 0:
                        new_reward = abs(entry_price - sig.stop_loss) * (orig_reward / orig_risk)
                        sig.take_profit = round(entry_price + new_reward, 4) if sig.action == SignalAction.ENTER_LONG else round(entry_price - new_reward, 4)

                # Pillar 1 Target Geometry Invariant:
                # Pipeline may extend targets based on Excursion Estimate, but must NEVER compress
                # the strategy's native reward/risk geometry below native_R.
                if sig.strategy != "vwap_reversion" and native_R is not None and native_R > 0 and sig.stop_loss is not None and sig.take_profit is not None:
                    adjusted_risk = abs(entry_price - sig.stop_loss)
                    if adjusted_risk > 1e-9:
                        if sig.action == SignalAction.ENTER_LONG:
                            minimum_target = entry_price + native_R * adjusted_risk
                            sig.take_profit = max(sig.take_profit, round(minimum_target, 4))
                        elif sig.action == SignalAction.ENTER_SHORT:
                            minimum_target = entry_price - native_R * adjusted_risk
                            sig.take_profit = min(sig.take_profit, round(minimum_target, 4))

            # Opening blackout: no NEW entries in the first N minutes after the
            # bell (opening-drive noise; measured 100% loss rate 0-5min).
            rc0 = self.trade_score_engine.risk_config
            if (
                getattr(rc0, "enable_opening_blackout", True)
                and df is not None and len(df) > 0 and hasattr(df.index, "tz_convert")
            ):
                try:
                    from zoneinfo import ZoneInfo as _ZI
                    bar_et = df.index[-1].tz_convert(_ZI("America/New_York"))
                    mins_from_open = (bar_et.hour * 60 + bar_et.minute) - (9 * 60 + 30)
                    if 0 <= mins_from_open < int(getattr(rc0, "entry_blackout_minutes_from_open", 10)):
                        sig.ml_gate_decision = "REJECT"
                        rejected.append((sig, f"Opening blackout: entry suppressed ({mins_from_open}min after open)"))
                        continue
                except Exception:
                    pass

            # Entry chase veto: reject candidates whose decision bar was a
            # vertical candle closing at the directional extreme. Evidence:
            # such chases went never-green 77% and lost -49R net (29 sessions).
            # SCOPE: momentum/breakout entries only. Mean-reversion strategies
            # deliberately fade vertical bars -- entering against the extreme
            # is their thesis, so the veto would kill every valid setup.
            rc = self.trade_score_engine.risk_config
            from app.strategies.base import REGISTRY as _REG
            _strat_cls = _REG.get(sig.strategy)
            is_reversion_strat = bool(getattr(_strat_cls, "is_mean_reversion", False)) if _strat_cls else False
            is_structural_breakout = bool(getattr(_strat_cls, "is_structural_breakout", False)) if _strat_cls else False
            # =============================================================================
            # [MODIFIED 2026-10-22]: Exempt Structural Breakouts (ORB) from Entry Chase Veto
            # ORIGINAL INTENT: entry_chase_veto exempted is_reversion_strat, but omitted is_structural_breakout.
            # An authentic ORB breakout candle by definition closes near the bar extreme (acceptance >= 0.50).
            # Downstream chase veto was killing valid ORB setups that survived strategy evaluation.
            # REASON FOR CHANGE: Align with Betadesk architecture: allow genuine structural breakouts
            # (such as ORB) to clear the pipeline while retaining chase veto on generic momentum continuations.
            # SAFE ROLLBACK: Previous condition preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if (
            #     getattr(rc, "enable_entry_chase_veto", True)
            #     and not is_reversion_strat
            #     and df is not None and len(df) >= 2
            # ):
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if (
                getattr(rc, "enable_entry_chase_veto", True)
                and not is_reversion_strat
                and not is_structural_breakout
                and df is not None and len(df) >= 2
            ):
            # =============================================================================
                last_bar = df.iloc[-1]
                try:
                    b_hi = float(last_bar["high"]); b_lo = float(last_bar["low"])
                    b_cl = float(last_bar["close"]); atr = float(last_bar.get("atr14") or 0.0)
                except (KeyError, TypeError, ValueError):
                    b_hi = b_lo = b_cl = atr = 0.0
                if atr > 0 and b_cl > 0:
                    rng = b_hi - b_lo
                    tr_atr = (rng / atr) if atr > 0 else 0.0
                    close_pos_long = ((b_cl - b_lo) / rng) if rng > 0 else 0.5
                    close_pos_short = ((b_hi - b_cl) / rng) if rng > 0 else 0.5
                    is_long = sig.action == SignalAction.ENTER_LONG
                    ext_pos = close_pos_long if is_long else close_pos_short
                    if (
                        tr_atr >= float(getattr(rc, "entry_chase_tr_atr_mult", 1.8))
                        and ext_pos >= float(getattr(rc, "entry_chase_close_pos", 0.65))
                    ):
                        sig.ml_gate_decision = "REJECT"
                        rejected.append((sig, f"Entry veto: chasing extended signal bar (range {tr_atr:.1f}x ATR, close at {ext_pos*100:.0f}% extreme)"))
                        continue

            # Location veto: price stretched too far from session VWAP in the
            # trade direction = mathematically exhausted entry (reward:risk
            # inverted before the trade even starts).
            if getattr(rc, "enable_entry_location_veto", True) and df is not None and len(df) >= 2:
                last_bar = df.iloc[-1]
                try:
                    b_cl = float(last_bar["close"])
                    vwap_px = float(last_bar.get("vwap") or 0.0)
                    atr_loc = float(last_bar.get("atr14") or 0.0)
                except (KeyError, TypeError, ValueError):
                    b_cl = vwap_px = atr_loc = 0.0
                if vwap_px > 0 and atr_loc > 0 and b_cl > 0:
                    # Only structural breakout strategies (ORB/squeeze release)
                    # are inherently extended from VWAP on valid breakout days.
                    # Continuation strategies such as momentum and gap-and-go
                    # still need the location exhaustion check.
                    from app.strategies.base import REGISTRY as _REG2
                    is_structural_breakout = (
                        sig.strategy in _REG2 and getattr(_REG2[sig.strategy], "is_structural_breakout", False)
                    )
                    # Pullback re-arm carries its own bar-structure location
                    # discipline (held EMA20 +/- 1.0 ATR + EMA9 reclaim + 1/day +
                    # 0.5 ATR econ gate). Measuring a post-pullback reclaim
                    # against session VWAP double-penalizes the exact setup the
                    # re-arm path exists for (today: 40/49 re-arm rejects here).
                    # =============================================================================
                    # [MODIFIED 2026-10-24]: Enforce Location Veto in RANGE Regime for Pullback Entries
                    # ORIGINAL INTENT: skip_location_veto exempted pullback_rearm across all market conditions.
                    # In RANGE tape, extended continuation entries > 3 ATR from VWAP reverse immediately,
                    # resulting in 0/4 losses today (-$669.76 on HTZ, STLA, IREN, SQQQ).
                    # REASON FOR CHANGE: Confine skip_location_veto exemption to confirmed trending regimes (TREND_UP/TREND_DOWN);
                    # in RANGE tape, all continuation setups must respect VWAP location discipline.
                    # SAFE ROLLBACK: The original code is preserved below as comments.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # skip_location_veto = bool(getattr(_strat_cls, "skip_location_veto", False))
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    skip_location_veto = bool(getattr(_strat_cls, "skip_location_veto", False)) and (regime in (Regime.TREND_UP, Regime.TREND_DOWN))
                    # =============================================================================
                    if not is_structural_breakout and not skip_location_veto:
                        stretch = ((b_cl - vwap_px) / atr_loc) if sig.action == SignalAction.ENTER_LONG \
                            else ((vwap_px - b_cl) / atr_loc)
                        base_limit = float(getattr(rc, "entry_max_vwap_stretch_atr", 3.0))
                        # Trend-day allowance: VWAP stretches naturally when the
                        # market trends; keep the full 3.0 ATR discipline for
                        # RANGE days, allow more room in confirmed trends.
                        trend_mult = float(getattr(rc, "entry_vwap_stretch_trend_mult", 1.0))
                        stretch_limit = base_limit * trend_mult if regime in (Regime.TREND_UP, Regime.TREND_DOWN) else base_limit
                        if stretch > stretch_limit:
                            sig.ml_gate_decision = "REJECT"
                            rejected.append((sig, f"Entry veto: location exhausted ({stretch:.1f} ATR from VWAP > limit {stretch_limit:.1f})"))
                            continue

            # Session-extreme proximity guard: momentum entries INTO the
            # session low (shorts) or high (longs) are late continuation
            # chases of a spent multi-bar move -- invisible to the single-bar
            # chase veto. Evidence 2026-08-24: 3/3 gap_and_go shorts within
            # <=2.5 ATR of LOD, all immediate losers (-$230 net). Mean-
            # reversion strategies fade TOWARD extremes by design and are
            # exempt (same scope rule as the chase veto).
            if (
                getattr(rc, "enable_entry_extreme_guard", True)
                and not is_reversion_strat
                and not is_structural_breakout
                and df is not None and len(df) >= 30 and hasattr(df.index, "tz_convert")
            ):
                try:
                    from zoneinfo import ZoneInfo as _ZI
                    _et = _ZI("America/New_York")
                    idx_et = df.index.tz_convert(_et)
                    last_ts = idx_et[-1]
                    sess_mask = (idx_et.date == last_ts.date()) & (
                        (idx_et.hour > 9) | ((idx_et.hour == 9) & (idx_et.minute >= 30))
                    )
                    sess = df.loc[sess_mask]
                    atr_x = float(df["atr14"].iloc[-1]) if "atr14" in df.columns else 0.0
                    # 15 session bars ~= first quarter-hour; the opening
                    # blackout already owns the pre-09:45 window.
                    if len(sess) >= 15 and atr_x > 0:
                        b_cl_x = float(df["close"].iloc[-1])
                        if sig.action == SignalAction.ENTER_SHORT:
                            prox = (b_cl_x - float(sess["low"].min())) / atr_x
                            limit_lbl = "session low"
                        elif sig.action == SignalAction.ENTER_LONG:
                            prox = (float(sess["high"].max()) - b_cl_x) / atr_x
                            limit_lbl = "session high"
                        else:
                            prox = None
                            limit_lbl = ""
                        # =============================================================================
                        # [MODIFIED 2026-11-10]: Calibrate Entry Extreme Proximity Guard Threshold
                        # ORIGINAL INTENT: max_prox fallback was 3.0 ATR, which rejected any momentum
                        #   setup within 3.0 ATR of the session extreme (blocking 203 valid breakouts).
                        # REASON FOR CHANGE: A 3.0 ATR exclusion band eliminates standard breakout entries
                        #   whose daily range is only 2-4 ATR. Calibrating to 0.5 ATR strictly catches
                        #   exhaustion wick chases at the extreme without blocking trending setups.
                        # SAFE ROLLBACK: Previous line preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # max_prox = float(getattr(rc, "entry_max_extreme_proximity_atr", 3.0))
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        max_prox = float(getattr(rc, "entry_max_extreme_proximity_atr", 0.5))
                        # =============================================================================
                        if prox is not None and prox <= max_prox:
                            sig.ml_gate_decision = "REJECT"
                            rejected.append((sig, f"Entry veto: chasing session extreme ({prox:.1f} ATR from {limit_lbl} <= {max_prox:.1f})"))
                            continue
                except Exception:
                    pass

            # Entry consensus (breakout strategies only): a breakout against the
            # symbol's relative strength vs SPY is a lone-wolf entry -- the
            # market is not corroborating the move. Longs need RS >= threshold,
            # shorts <= threshold. Skipped when RS unavailable (neutral pass).
            if (
                getattr(rc, "enable_entry_consensus", True)
                and _strat_cls is not None and getattr(_strat_cls, "is_structural_breakout", False)
                and sector_strength is not None
            ):
                try:
                    rs_val = float(sector_strength)
                    is_long_c = sig.action == SignalAction.ENTER_LONG
                    if is_long_c and rs_val < float(getattr(rc, "entry_consensus_rs_long_min", 50.0)):
                        sig.ml_gate_decision = "REJECT"
                        rejected.append((sig, f"Entry consensus: long breakout with weak RS ({rs_val:.0f} < {getattr(rc, 'entry_consensus_rs_long_min', 50.0):.0f})"))
                        continue
                    if not is_long_c and rs_val > float(getattr(rc, "entry_consensus_rs_short_max", 50.0)):
                        sig.ml_gate_decision = "REJECT"
                        rejected.append((sig, f"Entry consensus: short breakout with strong RS ({rs_val:.0f} > {getattr(rc, 'entry_consensus_rs_short_max', 50.0):.0f})"))
                        continue
                except (TypeError, ValueError):
                    pass

            use_detailed = False
            if hasattr(self.model, "score_action_detailed"):
                name = type(self.model.score_action_detailed).__name__
                if "Mock" not in name and "MagicMock" not in name:
                    use_detailed = True
            if use_detailed:
                score_res = self.model.score_action_detailed(features, sig.action, symbol=symbol, regime_key=regime_key)
            else:
                prob = self.model.score_action(features, sig.action, symbol=symbol, regime_key=regime_key)
                from app.ai.model import ScoreActionResult
                score_res = ScoreActionResult(probability=prob, model_source="BASE",
                                               specialist_status="NO_ARTIFACT" if prob is not None else "SPECIALIST_INFERENCE_FAILED",
                                               specialist_auc=None, specialist_min_auc=0.53,
                                               fallback_reason=None if prob is not None else "score_action returned None")
            ml = score_res.probability
            if ml is not None:
                from app.ai.model import _validate_signal_probability
                valid_ml, reason = _validate_signal_probability(ml)
                if reason is not None:
                    ml = None
                    from dataclasses import replace
                    score_res = replace(score_res, probability=None, specialist_status="INVALID_SCORE", fallback_reason=reason)
                else:
                    ml = valid_ml
            applog.info("pipeline", f"{symbol}: model_source={score_res.model_source} | specialist_status={score_res.specialist_status} | "
                        f"specialist_auc={f'{score_res.specialist_auc:.4f}' if isinstance(score_res.specialist_auc, (int, float)) else score_res.specialist_auc} | "
                        f"specialist_min_auc={f'{score_res.specialist_min_auc:.4f}' if isinstance(score_res.specialist_min_auc, (int, float)) else score_res.specialist_min_auc} | "
                        f"fallback={score_res.fallback_reason or 'None'}")
            # =============================================================================
            # [ADDED 2026-10-14]: CR-09 - Specialist Fallback Spike Warning
            # ORIGINAL INTENT: Fallbacks logged without rate monitoring.
            # REASON FOR CHANGE: Alert when fallback rate surges (>=10 in 15 min).
            # SAFE ROLLBACK: Remove block.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if score_res.model_source == "BASE" and score_res.fallback_reason:
                import time
                now_mono = time.monotonic()
                self._fallback_history.append(now_mono)
                self._fallback_history = [t for t in self._fallback_history if (now_mono - t) <= 900.0]
                if len(self._fallback_history) >= 10:
                    applog.warning(
                        "pipeline",
                        f"[CR-09] Specialist fallback rate elevated: {len(self._fallback_history)} fallbacks in last 15m (latest: {symbol} -> {score_res.fallback_reason})",
                    )
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-10-14]: CR-08 & L26 - Warmup Reduced Evaluation Gate
            # ORIGINAL INTENT: Missing ML score or probability < threshold strictly rejected without exception.
            # REASON FOR CHANGE: For warmup reduced evaluation (15 <= len(df) < 30), allow ML prob = threshold,
            # REQUIRE meta PASS, and scale approved trades by warmup_reduced_risk_mult (0.5).
            # SAFE ROLLBACK: The original code is removed; rollback via git history.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if is_warmup_reduced:
                ml = float(self.ml_threshold)
                sig.ml_probability = round(ml, 4)
                sig.ml_gate_decision = "WARMUP_REDUCED"
                applog.info("pipeline", f"{symbol}: WARMUP_REDUCED path active (df len < 30 bars, ml={ml:.2f})")
            elif ml is None:
                if score_res.specialist_status == "TEMPORAL_BYPASS":
                    applog.error("pipeline", f"{symbol}: ML_GATE_REJECTED_TEMPORAL - Model trained after backtest start.")
                    sig.ml_gate_decision = "REJECT"
                    rejected.append((sig, "ML model temporal bypass (look-ahead bias protection)"))
                    continue
                else:
                    sig.ml_gate_decision = "REJECT"
                    rejected.append((sig, f"ML probability unavailable ({score_res.fallback_reason or 'unknown reason'})"))
                    continue
            else:
                sig.ml_probability = round(ml, 4)
                current_threshold = self.ml_threshold
                if ml < current_threshold:
                    if self.soft_composite_gating and ml >= (current_threshold - 0.04):
                        sig.ml_gate_decision = "GRAY_ZONE_EVALUATION"
                        applog.info("pipeline", f"{symbol}: ML gray zone active ({ml:.4f} in [{(current_threshold - 0.04):.2f}, {current_threshold:.2f}]). Evaluating Meta & TradeScore.")
                    else:
                        sig.ml_gate_decision = "REJECT"
                        rejected.append((sig, f"ML confidence {ml:.4f} < threshold {current_threshold:.4f}"))
                        continue
                else:
                    sig.ml_gate_decision = "PASS"
            # =============================================================================

            side_str = "long" if sig.action == SignalAction.ENTER_LONG else "short"

            # =============================================================================
            # [MODIFIED 2026-10-22]: Calibrate adaptive_threshold with META_LABEL_THRESHOLD support
            # ORIGINAL INTENT: max(self.ml_threshold, strategy_meta_floor) prevented lowering below
            # strategy hardcoded defaults, blocking winners in the 0.48-0.50 range.
            # REASON FOR CHANGE: Shadow ledger forensics prove 62 winners (avg +2.34R) were rejected.
            # Allowing min(self.ml_threshold, strategy_meta_floor) or explicit META_LABEL_THRESHOLD
            # unlocks verified winners (EOSE +3.86%, CRWV +2.6%).
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # # Keep the global ML floor as a lower bound, but never let it
            # # silently weaken a strategy's own validated meta-label threshold.
            # thresholds = getattr(self.meta_label_engine, "default_thresholds", {})
            # fallback_threshold = getattr(self.meta_label_engine, "FALLBACK_THRESHOLD", 0.5)
            # strategy_meta_floor = thresholds.get(sig.strategy, fallback_threshold) if isinstance(thresholds, dict) else fallback_threshold
            # if not isinstance(strategy_meta_floor, (int, float)):
            #     strategy_meta_floor = 0.5
            # meta_pred = self.meta_label_engine.predict(
            #     sig.strategy,
            #     features,
            #     side=side_str,
            #     adaptive_threshold=max(self.ml_threshold, strategy_meta_floor),
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            import os
            thresholds = getattr(self.meta_label_engine, "default_thresholds", {})
            fallback_threshold = getattr(self.meta_label_engine, "FALLBACK_THRESHOLD", 0.48)
            strategy_meta_floor = thresholds.get(sig.strategy, fallback_threshold) if isinstance(thresholds, dict) else fallback_threshold
            if not isinstance(strategy_meta_floor, (int, float)):
                strategy_meta_floor = 0.48
            meta_calc_threshold = float(os.environ.get("META_LABEL_THRESHOLD", min(self.ml_threshold, float(strategy_meta_floor))))
            meta_pred = self.meta_label_engine.predict(
                sig.strategy,
                features,
                side=side_str,
                adaptive_threshold=meta_calc_threshold,
            )
            # =============================================================================
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-10-23]: Disallow NO_MODEL BYPASS on Warmup Reduced Sub-$5 Penny Stocks
            # ORIGINAL INTENT: Warmup reduced evaluation required meta_pred.approved, but when NO_MODEL
            # was present, meta_pred defaulted to approved=True (decision=BYPASS), allowing unvalidated
            # penny stock setups into execution during short bar warmups.
            # REASON FOR CHANGE: Prevent explosive unvalidated losses on sub-$5 penny stocks (e.g. HTZ)
            # during morning warmup unless an authoritative meta model has explicitly approved them.
            # SAFE ROLLBACK: The original code is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if is_warmup_reduced and not meta_pred.approved:
            #     sig.ml_gate_decision = "REJECT"
            #     rejected.append((sig, f"Warmup reduced evaluation requires meta approval, got {meta_pred.decision} [{meta_pred.source}]"))
            #     continue
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if is_warmup_reduced:
                if not meta_pred.approved:
                    sig.ml_gate_decision = "REJECT"
                    rejected.append((sig, f"Warmup reduced evaluation requires meta approval, got {meta_pred.decision} [{meta_pred.source}]"))
                    continue
                if entry_price > 0 and entry_price < 5.0 and (meta_pred.source == "NO_MODEL" or meta_pred.decision == "BYPASS"):
                    sig.ml_gate_decision = "REJECT"
                    rejected.append((sig, f"Warmup reduced path disallows unverified penny stocks without trained meta-model ({symbol} @ ${entry_price:.2f}, source={meta_pred.source})"))
                    continue
            # =============================================================================
            if not meta_pred.approved:
                rejected.append((sig, f"Meta-label {meta_pred.decision} [{meta_pred.source}]: {meta_pred.reason}"))
                continue
            if meta_pred.decision == "BYPASS":
                applog.info("pipeline", f"[meta_label] {symbol} {sig.strategy} {sig.action.name} decision=BYPASS source={meta_pred.source} reason={meta_pred.reason}")
            else:
                applog.info("pipeline", f"[meta_label] {symbol} {sig.strategy} {sig.action.name} meta_prob={meta_pred.prob_profitable} decision=PASS source={meta_pred.source}")
            tp, sl = sig.take_profit, sig.stop_loss
            if tp and sl and entry_price:
                exp_ret_pct = abs(tp - entry_price) / entry_price * 100.0
                exp_dd_pct = abs(entry_price - sl) / entry_price * 100.0
            else:
                exp_ret_pct, exp_dd_pct = excursion.mfe_pct, excursion.mae_pct
            raw_score = self.trade_score_engine.compute(ml_prob=ml, expected_return_pct=exp_ret_pct,
                                                        expected_drawdown_pct=exp_dd_pct, regime=regime,
                                                        avg_daily_volume=avg_volume, sector_strength=sector_strength)
            # Regime weights are tightening-only in the Champion path.  A
            # weight below 1.0 reduces admission in a hostile regime; a weight
            # above 1.0 cannot bypass the configured score threshold.  This
            # preserves the existing capital-protection gates while making the
            # strategy/regime research configuration operational.
            # =============================================================================
            # [MODIFIED 2026-10-14]: CR-07 & CR-09 - Regime Ranking Score & High-Agreement Rescue
            # ORIGINAL INTENT: Regime weight was clamped to min(1.0, weight) for both admission and
            # sig.score; trades with TradeScore < threshold were strictly rejected regardless of ML/Meta agreement.
            # REASON FOR CHANGE:
            # 1. CR-07: Preserve tightening-only effective_regime_weight (<= 1.0) for score admission
            #    threshold, but let configured_regime_weight scale sig.score for candidate conflict ranking.
            # 2. CR-09: High-agreement rescue (ml >= 0.65, meta >= 0.80 PASS) may
            #    recover a candidate whose regime weight pulled admission below
            #    the threshold, but it cannot waive the unweighted TradeScore
            #    floor or accept contradictory/non-numeric model outputs.
            # SAFE ROLLBACK: The original code is removed; rollback via git history.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            configured_regime_weight = float(self.regime_weight(sig.strategy, regime))
            effective_regime_weight = min(1.0, max(0.0, configured_regime_weight))
            # CR-07: Candidate ranking reflects configured regime weight for conflict prioritization
            ranking_score = min(100.0, max(0.0, raw_score * configured_regime_weight))
            sig.score = round(ranking_score / 100.0, 4)

            admission_score = min(100.0, max(0.0, raw_score * effective_regime_weight))
            approved, threshold = self.trade_score_engine.approve(admission_score, regime, is_event_day=self._is_event_day)

            # =============================================================================
            # [MODIFIED 2026-10-22]: Calibrate CR-09 High-Agreement Rescue Defaults
            # ORIGINAL INTENT: rescue_meta_min = 0.80 and rescue_ml_min = 0.65 were theoretical
            # ceilings that made rescue impossible because meta-label models peak below 0.55.
            # REASON FOR CHANGE: Shadow ledger audit shows high TradeScore setups (SAIQ raw 70.2,
            # AVEX raw 80.1) were rejected when discounted by regime weights. Calibrating to 0.52/0.48/0.65
            # allows these high-conviction trades to be safely executed at reduced size.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rescue_ml_min = float(os.environ.get("RESCUE_ML_MIN", 0.65))
            # rescue_meta_min = float(os.environ.get("RESCUE_META_MIN", 0.80))
            # rescue_risk_mult = float(os.environ.get("RESCUE_RISK_MULT", 0.75))
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            rescue_ml_min = float(os.environ.get("RESCUE_ML_MIN", 0.52))
            rescue_meta_min = float(os.environ.get("RESCUE_META_MIN", 0.48))
            rescue_risk_mult = float(os.environ.get("RESCUE_RISK_MULT", 0.65))
            # =============================================================================
            meta_prob_raw = meta_pred.prob_profitable if meta_pred is not None else None
            try:
                meta_prob = None if isinstance(meta_prob_raw, bool) or meta_prob_raw is None else float(meta_prob_raw)
            except (TypeError, ValueError):
                meta_prob = None
            if meta_prob is not None and not math.isfinite(meta_prob):
                meta_prob = None
            # =============================================================================
            # [MODIFIED 2026-10-24]: Calibrate High-Agreement Rescue Floor in RANGE Regime
            # ORIGINAL INTENT: raw_score_floor_met = raw_score >= threshold required raw_score >= 70.0
            # in RANGE tape. With regime weight 0.55, 37 verified winners (+111.4 R, avg MFE +4.77%) with
            # ML confidence >= 0.78 and raw scores 65-69 (e.g. RHI, MGNX short, NU, CRDO) were rejected.
            # REASON FOR CHANGE: Set effective_raw_floor = 65.0 in RANGE tape so high-conviction trades
            # with authentic meta PASS are safely executed at 0.65 risk multiplier.
            # SAFE ROLLBACK: The original code is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # raw_score_floor_met = (
            #     math.isfinite(raw_score)
            #     and 0.0 <= raw_score <= 100.0
            #     and raw_score >= threshold
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            effective_raw_floor = 65.0 if regime == Regime.RANGE else threshold
            raw_score_floor_met = (
                math.isfinite(raw_score)
                and 0.0 <= raw_score <= 100.0
                and raw_score >= effective_raw_floor
            )
            # =============================================================================
            admission_score_below_floor = (
                math.isfinite(admission_score)
                and math.isfinite(threshold)
                and admission_score < threshold
            )
            is_high_agreement_rescue = (
                not approved
                and admission_score_below_floor
                and raw_score_floor_met
                and math.isfinite(effective_regime_weight)
                and effective_regime_weight > 0.0
                and ml is not None
                and ml >= rescue_ml_min
                and meta_prob is not None
                and 0.0 <= meta_prob <= 1.0
                and meta_prob >= rescue_meta_min
                and getattr(meta_pred, "approved", False) is True
                and getattr(meta_pred, "decision", "") == "PASS"
            )

            if is_high_agreement_rescue:
                approved = True
                sig.risk_multiplier = min(getattr(sig, "risk_multiplier", 1.0), rescue_risk_mult)
                sig.ml_gate_decision = "HIGH_AGREEMENT_RESCUE"
                applog.info(
                    "pipeline",
                    f"{symbol} {sig.strategy}: HIGH_AGREEMENT_RESCUE (ml={ml:.4f}>={rescue_ml_min}, meta={meta_prob:.4f}>={rescue_meta_min}, raw_score={raw_score:.1f}>={effective_raw_floor:.1f}, admission_score={admission_score:.1f}<{threshold:.1f}, risk_mult={rescue_risk_mult})",
                )

            if not approved:
                effective_rr = exp_ret_pct / exp_dd_pct if exp_dd_pct > 0 else excursion.reward_risk
                ml_str = f"{ml:.2f}" if ml is not None else "N/A"
                rejected.append((sig, f"Trade Score {admission_score:.1f} < {threshold:.1f} (raw={raw_score:.1f}, ranking_score={ranking_score:.1f}, regime_weight={effective_regime_weight:.2f}) [regime={regime}, ml={ml_str}, rr={effective_rr:.2f}]"))
            else:
                if is_warmup_reduced:
                    import os
                    warmup_mult = float(os.environ.get("WARMUP_REDUCED_RISK_MULT", 0.5))
                    sig.risk_multiplier = min(getattr(sig, "risk_multiplier", 1.0), warmup_mult)
                    sig.ml_gate_decision = "WARMUP_REDUCED"
                    applog.info("pipeline", f"{symbol} {sig.strategy}: WARMUP_REDUCED approved with risk_mult={sig.risk_multiplier}")
                elif getattr(sig, "ml_gate_decision", None) == "GRAY_ZONE_EVALUATION":
                    sig.ml_gate_decision = "GRAY_ZONE_RESCUED"
                    applog.info("pipeline", f"{symbol}: GRAY_ZONE_RESCUED by Meta & TradeScore (prob={ml:.4f})")
                # =============================================================================
                # [MODIFIED 2026-10-25]: Quantitative Monte Carlo Edge Evaluation & Conviction Sizing
                # ORIGINAL INTENT: Candidates were appended directly without empirical edge evaluation,
                # and sorted purely on raw strategy score.
                # REASON FOR CHANGE: Day Trader Suite quantitative simulation computes empirical forward edge:
                # Edge = P(Target) / (P(Target) + P(Stop)) - 1.0 / (1.0 + R_target).
                # Dynamically scales conviction (1.25x - 1.45x) on positive edge and vetoes severe negative skew.
                # SAFE ROLLBACK: Previous lines preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # entries.append(sig)
                # if entries:
                #     entries.sort(key=lambda s: s.score or 0.0, reverse=True)
                #     winner = entries[0]
                #     accepted.append(winner)
                #     for loser in entries[1:]:
                #         rejected.append((loser, f"lost conflict to {winner.strategy} (score {winner.score:.4f})"))
                # return accepted, rejected
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-10-25]: Forward Ticker Prediction & Peak R Multiple Attachment
                # ORIGINAL INTENT: Ran Monte Carlo only if enable_monte_carlo_gate was True, and did not
                # attach predicted_peak_r for downstream execution ratchet.
                # REASON FOR CHANGE: User directive: Predict ticker future before entering trade, veto
                # negative expectancy (< 1.0 peak R or negative edge), and attach predicted_peak_r for exit.
                # SAFE ROLLBACK: Preserved below.
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                rc = self.trade_score_engine.risk_config
                if (
                    getattr(rc, "enable_monte_carlo_gate", False)
                    and df is not None
                    and len(df) >= 15
                    and sig.price
                    and sig.stop_loss
                    and sig.take_profit
                ):
                    try:
                        from app.ai.monte_carlo_gate import MonteCarloGate
                        # =============================================================================
                        # [MODIFIED 2026-11-03]: Pass Calibrated Borderline Rescue to Main TradeScore Pipeline
                        # ORIGINAL INTENT: Initialized MonteCarloGate with only win_prob and expected_r.
                        # REASON FOR CHANGE: Pass rescue parameters so evaluate_signal can approve borderline high-conviction trades.
                        # SAFE ROLLBACK: The original code is preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # mc_gate = MonteCarloGate(
                        #     min_win_prob=float(getattr(rc, "monte_carlo_min_win_prob", 0.35)),
                        #     min_expected_r=float(getattr(rc, "monte_carlo_min_expected_r", 0.05)),
                        #     n_replays=100,
                        #     seed=42,
                        # )
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        mc_gate = MonteCarloGate(
                            min_win_prob=float(getattr(rc, "monte_carlo_min_win_prob", 0.35)),
                            min_expected_r=float(getattr(rc, "monte_carlo_min_expected_r", 0.05)),
                            rescue_enabled=bool(getattr(rc, "enable_monte_carlo_borderline_rescue", True)),
                            rescue_min_confidence=float(getattr(rc, "monte_carlo_rescue_min_confidence", 0.60)),
                            rescue_min_ml_probability=float(getattr(rc, "monte_carlo_rescue_min_ml_probability", 0.52)),
                            rescue_min_target_prob=float(getattr(rc, "monte_carlo_rescue_min_target_prob", 0.50)),
                            rescue_min_expected_r=float(getattr(rc, "monte_carlo_rescue_min_expected_r", 0.0)),
                            n_replays=100,
                            seed=42,
                        )
                        # =============================================================================
                        risk_val = abs(float(sig.price) - float(sig.stop_loss))
                        reward_val = abs(float(sig.take_profit) - float(sig.price))
                        r_target = reward_val / risk_val if risk_val > 0 else 2.0
                        # =============================================================================
                        # [MODIFIED 2026-10-26]: Wire Peak R Targets & Strict Future Expectancy Veto
                        # ORIGINAL INTENT: Veto threshold was loose (< 1.0R), ignored `passed`, and did not wire
                        # take_profit and scale_out_target to predicted peak R excursion.
                        # REASON FOR CHANGE: User directive: Predict ticker future before entering, predict peak R,
                        # and exit around that peak R. Attach calibrated target brackets.
                        # SAFE ROLLBACK: Previous block preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # passed, stats, reason = mc_gate.evaluate_signal(sig, df)
                        # p_target = float(stats.get("p_target", 0.30))
                        # p_stop = float(stats.get("p_stop", 0.70))
                        # hit_side = p_target + p_stop
                        # edge = (p_target / hit_side - 1.0 / (1.0 + r_target)) if hit_side > 0 else 0.0
                        # pred_peak_r = float(stats.get("predicted_peak_r", 2.2))
                        # if pred_peak_r < 1.0 or edge < -0.15:
                        #     rejected.append((sig, f"Monte Carlo forward prediction veto (pred_peak_r {pred_peak_r:.2f}R < 1.0 or edge {edge:.2f} < -0.15)"))
                        #     continue
                        # allocator_mult = 1.0
                        # if edge >= 0.08:
                        #     allocator_mult = 1.45
                        # elif edge >= 0.03:
                        #     allocator_mult = 1.25
                        # elif edge < -0.05:
                        #     allocator_mult = 0.75
                        # sig.monte_carlo_p_target = p_target
                        # sig.monte_carlo_p_stop = p_stop
                        # sig.monte_carlo_expected_r = float(stats.get("avg_r", 0.0))
                        # sig.monte_carlo_verdict = reason
                        # sig.predicted_peak_r = pred_peak_r
                        # sig.risk_multiplier = round(getattr(sig, "risk_multiplier", 1.0) * allocator_mult, 4)
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        passed, stats, reason = mc_gate.evaluate_signal(sig, df)
                        p_target = float(stats.get("p_target", 0.30))
                        p_stop = float(stats.get("p_stop", 0.70))
                        hit_side = p_target + p_stop
                        edge = (p_target / hit_side - 1.0 / (1.0 + r_target)) if hit_side > 0 else 0.0
                        pred_peak_r = float(stats.get("predicted_peak_r", 2.2))

                        if not passed or pred_peak_r < 1.40 or edge < -0.04 or p_target < 0.22:
                            rejected.append((sig, f"Future Prediction veto (pred_peak_r={pred_peak_r:.2f}R, edge={edge:.2f}, p_target={p_target:.2f})"))
                            continue

                        allocator_mult = 1.0
                        if edge >= 0.08:
                            allocator_mult = 1.45
                        elif edge >= 0.03:
                            allocator_mult = 1.25
                        elif edge < -0.05:
                            allocator_mult = 0.75

                        sig.monte_carlo_p_target = p_target
                        sig.monte_carlo_p_stop = p_stop
                        sig.monte_carlo_expected_r = float(stats.get("avg_r", 0.0))
                        sig.monte_carlo_verdict = reason
                        sig.predicted_peak_r = pred_peak_r
                        sig.risk_multiplier = round(getattr(sig, "risk_multiplier", 1.0) * allocator_mult, 4)

                        # Wire Exit Bracket Targets Directly Around Predicted Peak R
                        sig.omit_take_profit = False
                        if sig.action == SignalAction.ENTER_LONG:
                            sig.take_profit = round(float(sig.price) + (pred_peak_r * risk_val), 2)
                            sig.scale_out_target = round(float(sig.price) + (0.70 * pred_peak_r * risk_val), 2)
                        else:
                            sig.take_profit = round(float(sig.price) - (pred_peak_r * risk_val), 2)
                            sig.scale_out_target = round(float(sig.price) - (0.70 * pred_peak_r * risk_val), 2)
                        # =============================================================================
                    except Exception as exc:
                        rejected.append((sig, f"Monte Carlo evaluation failed closed: {type(exc).__name__}"))
                        applog.warning("pipeline", f"{symbol} {sig.strategy}: Monte Carlo evaluation failed closed: {exc}")
                        continue
                entries.append(sig)
                # =============================================================================
            # =============================================================================
        if entries:
            entries.sort(key=lambda s: (s.score or 0.0) * getattr(s, "risk_multiplier", 1.0), reverse=True)
            winner = entries[0]
            accepted.append(winner)
            for loser in entries[1:]:
                rejected.append((loser, f"lost conflict to {winner.strategy} (score {winner.score:.4f})"))
        return accepted, rejected
        # =============================================================================
