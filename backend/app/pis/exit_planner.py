"""PIS Exit Planner & Decision Synthesizer.

Synthesizes health, thesis drift, lifecycle state, and protection levels
to produce deterministic, explainable PISDecision outputs.
"""

from __future__ import annotations

import math

from app.pis.evidence import EvidenceEvaluator
from app.pis.models import (
    ExitAction,
    LifecycleState,
    PISConfig,
    PISDecision,
    PositionObservation,
    ReasonCode,
    ThesisDrift,
    TradeHealth,
)


def is_degraded_thesis(thesis: ThesisDrift) -> bool:
    """True when the trade thesis itself is breaking down (not just price noise)."""
    return bool(getattr(thesis, "is_degraded", False))


class ExitPlanner:
    """Synthesizes position multi-factor state into a PISDecision."""

    def __init__(self, config: PISConfig | None = None) -> None:
        self.config = config or PISConfig()

    def synthesize_decision(
        self,
        obs: PositionObservation,
        lifecycle: LifecycleState,
        health: TradeHealth,
        thesis: ThesisDrift,
        runner_score: float,
        is_runner: bool,
        target_stop: float,
        peak_r: float,
        trough_r: float,
        history_len: int,
        has_scaled_out: bool = False,
        predicted_max_r: float = 2.0,
        runner_probability: float = 0.0,
        causal_reversal_confirmed: bool = False,
        causal_giveback_r: float = 0.0,
    ) -> PISDecision:
        """Synthesize final PISDecision.

        Args:
            obs: PositionObservation snapshot.
            lifecycle: Current LifecycleState.
            health: TradeHealth breakdown.
            thesis: ThesisDrift breakdown.
            runner_score: Runner potential score [0.0, 1.0].
            is_runner: True if qualified runner.
            target_stop: Protection floor target stop loss price.
            peak_r: Peak R achieved.
            trough_r: Trough R achieved.
            history_len: Count of history observations.
            has_scaled_out: True if position has already executed its first-stage scale out.
            predicted_max_r: Predicted maximum R capacity.
            runner_probability: Quant runner probability score [0.0, 1.0].
            causal_reversal_confirmed: True only after the position brain has
                observed the configured number of adverse completed-bar closes.
            causal_giveback_r: High-water peak-R minus the latest completed-bar
                close-R, supplied by the position brain.

        Returns:
            Immutable PISDecision.
        """
        side = obs.side
        price = obs.current_price

        # Check protection breach
        protection_breached = False
        if target_stop > 0:
            if side > 0 and price <= target_stop or side < 0 and price >= target_stop:
                protection_breached = True

        # Check protection floor ratchet update
        protection_updated = False
        if obs.current_stop is not None and target_stop > 0:
            if side > 0 and target_stop > obs.current_stop + 1e-4 or side < 0 and target_stop < obs.current_stop - 1e-4:
                protection_updated = True
        elif target_stop > 0 and abs(target_stop - obs.initial_stop) > 1e-4:
            protection_updated = True

        # =============================================================================
        # [MODIFIED 2026-10-14]: CR-07 - Wire RSI2 Normalization as Target Hit
        # ORIGINAL INTENT: Target hit only evaluated static take_profit price boundary.
        # REASON FOR CHANGE: For rsi2_reversion setups, reaching RSI2 >= 70 (long) or <= 30 (short)
        # represents full thesis completion/normalization. Wire into target_hit as a Stage-1 trigger.
        # SAFE ROLLBACK: The original code is removed; rollback via git history.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        target_hit = False
        if obs.take_profit is not None and obs.take_profit > 0:
            target_dist = (obs.take_profit - obs.high) if side > 0 else (obs.low - obs.take_profit)
            target_tolerance = max(0.05, 0.20 * obs.atr)
            if side > 0 and (obs.high >= obs.take_profit or (peak_r >= 1.50 and target_dist <= target_tolerance)) or side < 0 and (obs.low <= obs.take_profit or (peak_r >= 1.50 and target_dist <= target_tolerance)):
                target_hit = True

        # CR-07: Mean reversion RSI2 target normalization
        is_rsi2_strat = "rsi2" in str(getattr(obs, "strategy", "")).lower()
        rsi2_val = getattr(obs, "rsi2", None)
        if is_rsi2_strat and rsi2_val is not None:
            if (side > 0 and rsi2_val >= 70.0) or (side < 0 and rsi2_val <= 30.0):
                target_hit = True
        # =============================================================================

        # Check Climax Reversal Exhaustion (On extreme extension >= 1.50R with wide-range blowoff wick)
        bar_range = obs.high - obs.low
        exhaustion_climax = False
        if peak_r >= 1.50 and bar_range >= 2.0 * obs.atr:
            adverse_wick = (obs.high - obs.close) if side > 0 else (obs.close - obs.low)
            wick_ratio = adverse_wick / max(1e-6, bar_range)
            if wick_ratio >= 0.60:
                exhaustion_climax = True

        # Check Predicted Max-R Ceiling Exhaustion Harvesting
        # Triggered when position reaches its predicted max R ceiling with signs of momentum exhaustion
        ceiling_harvested = False
        if (
            predicted_max_r > 0
            and peak_r >= (predicted_max_r * 0.95)
            and (health.overall <= 0.60 or health.momentum_score <= 0.35 or exhaustion_climax)
        ):
            ceiling_harvested = True

        # Check Early Thesis Invalidation Scratch Exit (Quadrant 2)
        early_invalidation_breach = thesis.early_invalidation_detected

        # Check Extended Stagnation / Time-Decay Profit Harvesting
        # 1. Fast post-peak stall: >= 1.0R peak that stalls for >= 10 bars with fading momentum
        # 2. Structural stall over substantial duration (>= 25 bars)
        fast_stagnation = (
            peak_r >= 1.00
            and history_len >= 12
            and thesis.stagnation_bars >= 10
            and health.momentum_score <= 0.35
            and obs.r_multiple >= 0.20
        )
        stagnation_harvest = (
            not has_scaled_out
            and (
                fast_stagnation
                or (
                    history_len >= 25
                    and thesis.stagnation_bars >= 20
                    and peak_r >= 0.50
                    and obs.r_multiple >= 0.30
                    and health.momentum_score <= 0.30
                )
            )
        )

        # --- TWO-STAGE 50/50 INSTITUTIONAL SCALE-OUT & RUNNER EXTENSION ---
        # Stage 1: When target hit, peak R >= effective scale-out target, or
        # genuine exhaustion climax, bank profit.
        # Stage 2: Qualify remaining as runner with breakeven floor + adaptive ATR trail.
        #
        # The scale-out gate is trend-quality adaptive: in a weakening trend
        # (momentum fading or health deteriorating) waiting for the full
        # scale_out_target_r is how winners round-trip, so the gate drops to
        # weak_trend_scale_out_r. Strong trends keep the full target and let
        # runners breathe.
        effective_scale_out_r = self.config.scale_out_target_r
        trend_weakening = (
            health.momentum_score < self.config.weak_momentum_threshold
            or health.overall < self.config.health_weakening_threshold
        )
        if trend_weakening:
            effective_scale_out_r = min(effective_scale_out_r, self.config.weak_trend_scale_out_r)

        # =============================================================================
        # [MODIFIED 2026-10-14]: CR-11 - Predicted-Ceiling Scale-Out Extension
        # ORIGINAL INTENT: Scale-out triggered only at fixed 2.0R (or 1.0R in weak trend),
        # target hit, exhaustion climax, or stagnation harvest.
        # REASON FOR CHANGE: Average winner peak R is ~0.44-1.5R, so fixed 2.0R rarely arms.
        # When predicted_max_r is available, trigger Stage-1 50% scale-out when position reaches
        # >= 70% of predicted ceiling (min 1.0R) with fading momentum (score <= 0.45), banking
        # profit at predicted capacity.
        # SAFE ROLLBACK: The original code is removed; rollback via git history.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        predicted_ceiling_scale_out = (
            predicted_max_r > 0
            and peak_r >= max(1.0, 0.70 * predicted_max_r)
            and health.momentum_score <= 0.45
        )
        scale_out_triggered = False
        if getattr(self.config, "enable_scale_out", True) and not has_scaled_out:
            if (
                target_hit
                or peak_r >= effective_scale_out_r
                or exhaustion_climax
                or stagnation_harvest
                or predicted_ceiling_scale_out
            ):
                scale_out_triggered = True
        # =============================================================================

        if scale_out_triggered and not is_runner:
            is_runner = True

        # =============================================================================
        # [MODIFIED 2026-10-14]: CR-12 & CR-13 - Tiered Giveback Guard & DOA Stagnation Cut
        # ORIGINAL INTENT: Flat 55% giveback guard for all peak >= 0.60R; stagnation harvest only on green trades.
        # REASON FOR CHANGE: Excursions > 1R gave back 55% of gains. Tier giveback (40% for 1-2R, 30% for >=2R)
        # to lock in proven moves. Dead-money losers (r <= -0.25 after 12-15 bars with peak < 0.30R)
        # bled 30 bars to full -1R; DOA stagnation cut exits early to protect capital.
        # SAFE ROLLBACK: The original code is removed; rollback via git history.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # CR-13: DOA-stall harvest for underwater, zero-excursion dead money
        doa_stall_triggered = False
        if getattr(self.config, "enable_doa_stagnation_harvest", True):
            doa_bars = getattr(self.config, "doa_stagnation_bars", 12)
            doa_r_thresh = getattr(self.config, "doa_r_threshold", -0.25)
            if history_len >= 15 and thesis.stagnation_bars >= doa_bars and peak_r < 0.30 and obs.r_multiple <= doa_r_thresh:
                doa_stall_triggered = True
            # =============================================================================
            # [ADDED 2026-12-16]: Stale Sub-0.80R Green-Turned-Red Protection
            # ORIGINAL INTENT: doa_stall_triggered only covered peak_r < 0.30, while
            #   breakeven_trigger_r (0.80) and profit_guard_peak_r (1.20) left 0.45R-0.79R
            #   excursions completely unprotected across multi-hour holds (e.g. ORCL 246 bars).
            # REASON FOR CHANGE: 10-session forensic audit proved 70 losers peaked below 0.80R
            #   (+$5,528.67 MFE) and reversed into -$12,148.75 realized losses. After 45+ bars
            #   and 20+ stagnation bars, exit if a 0.45R+ winner gives back all gains (<= 0.0R).
            # SAFE ROLLBACK: Remove this elif branch; preserves all PISConfig defaults & tests.
            elif history_len >= 45 and thesis.stagnation_bars >= 20 and 0.45 <= peak_r < self.config.breakeven_trigger_r and obs.r_multiple <= 0.0:
                doa_stall_triggered = True
            # =============================================================================

        # =============================================================================
        # [ADDED 2026-12-16]: Per-Trade Dollar Peak Giveback Lock ($250 arm / 50% retain)
        # ORIGINAL INTENT: Only R-based giveback guard (profit_guard_peak_r=1.80) existed.
        # REASON FOR CHANGE: Protect $250+ unrealized winners (e.g. MUU +$314.90 -> +$52.02)
        #   with a full exit at 50% of peak dollars, without restricting the rest of the bot.
        # SAFE ROLLBACK: Set dollar_peak_lock_arm_usd=0.0 in PISConfig.
        # =============================================================================
        # [MODIFIED 2026-12-17]: Guard Dollar Peak Lock With Minimum Peak R and Priority (RC-5)
        # ORIGINAL INTENT: dollar_peak_lock_triggered fired at any R >= 0 once peak >= $250,
        #   with no check on has_scaled_out or min peak_r, bypassing scale_out_triggered and
        #   giveback_guard_triggered in the action ladder.
        # REASON FOR CHANGE: Broke test_partial_exit_decision_reports_recomputed_runner_floor
        #   and test_giveback_guard_banks_partial_while_green; large-notional sub-0.5R dips
        #   or already-banked runners should follow R-based partial exits first.
        # SAFE ROLLBACK: Previous dollar_peak_lock_triggered preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # dollar_lock_arm = float(getattr(self.config, "dollar_peak_lock_arm_usd", 0.0) or 0.0)
        # dollar_lock_retain = float(getattr(self.config, "dollar_peak_lock_retain_frac", 0.50) or 0.50)
        # pos_dollar_scale = obs.risk_per_share * abs(obs.qty)
        # peak_usd = max(0.0, peak_r) * pos_dollar_scale
        # curr_usd = obs.r_multiple * pos_dollar_scale
        # dollar_peak_lock_triggered = (
        #     dollar_lock_arm > 0.0
        #     and pos_dollar_scale > 0.0
        #     and peak_usd >= dollar_lock_arm
        #     and curr_usd <= peak_usd * dollar_lock_retain
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        dollar_lock_arm = float(getattr(self.config, "dollar_peak_lock_arm_usd", 0.0) or 0.0)
        dollar_lock_retain = float(getattr(self.config, "dollar_peak_lock_retain_frac", 0.50) or 0.50)
        dollar_lock_min_peak_r = float(getattr(self.config, "dollar_peak_lock_min_peak_r", 0.50) or 0.0)
        pos_dollar_scale = obs.risk_per_share * abs(obs.qty)
        peak_usd = max(0.0, peak_r) * pos_dollar_scale
        curr_usd = obs.r_multiple * pos_dollar_scale
        dollar_peak_lock_triggered = (
            dollar_lock_arm > 0.0
            and not has_scaled_out
            and not scale_out_triggered
            and pos_dollar_scale > 0.0
            and peak_r >= dollar_lock_min_peak_r
            and peak_usd >= dollar_lock_arm
            and curr_usd <= peak_usd * dollar_lock_retain
        )
        # =============================================================================

        giveback_guard_triggered = False
        if (
            getattr(self.config, "enable_profit_giveback_guard", True)
            and not has_scaled_out
            and not scale_out_triggered
            and peak_r >= self.config.profit_guard_peak_r
            and obs.r_multiple > 0.0
        ):
            giveback = peak_r - obs.r_multiple
            atr_r_buffer = (
                getattr(self.config, "profit_guard_min_giveback_atr_r", 0.0)
                * (obs.atr / obs.risk_per_share if obs.risk_per_share > 1e-8 else 0.0)
            )
            # CR-12 Tiered giveback threshold
            if peak_r >= 2.0:
                giveback_pct = getattr(self.config, "profit_guard_pct_tier3", 0.30)
            elif peak_r >= 1.0:
                giveback_pct = getattr(self.config, "profit_guard_pct_tier2", 0.40)
            else:
                giveback_pct = getattr(self.config, "profit_guard_pct_tier1", self.config.profit_guard_max_giveback_pct)

            min_giveback = min(
                peak_r * 0.50,
                max(
                    giveback_pct * peak_r,
                    atr_r_buffer,
                ),
            )
            if giveback >= min_giveback:
                giveback_guard_triggered = True
        # =============================================================================

        # Causal high-water harvest.  The position brain supplies a signal built
        # only from observations already received; this planner never consults a
        # future bar or an end-of-day maximum.  After a first-stage scale-out the
        # remaining runner is harvested in full once reversal confirmation and
        # material giveback are both present.  Before scale-out, the same signal
        # banks the configured first tranche and leaves the new runner protected.
        causal_peak_capture_triggered = False
        causal_giveback_threshold = max(
            getattr(self.config, "causal_peak_capture_min_giveback_r", 0.50),
            max(0.0, peak_r)
            * getattr(self.config, "causal_peak_capture_giveback_pct", 0.25),
        )
        if (
            getattr(self.config, "enable_causal_peak_capture", True)
            and causal_reversal_confirmed
            and peak_r >= getattr(self.config, "causal_peak_capture_min_peak_r", 1.00)
            and causal_giveback_r >= causal_giveback_threshold
        ):
            causal_peak_capture_triggered = True
            is_runner = True
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-11-24]: Two-Tier Protection Architecture (Soft Technical & Catastrophe)
        # ORIGINAL INTENT: Exits were solely R-multiple or ATR floor driven without absolute
        # dollar loss bounding. On high-notional positions ($15k-$20k), a 1.7% dip equaled -$300.
        # When unhandled splits or runaway failures occurred, positions suffered up to -$15k losses.
        # REASON FOR CHANGE: Forensic audit across 1,841 trades proved:
        #   1. Tier 2 Hard Catastrophe Circuit Breaker (-$500): Immediately liquidates rogue blowups.
        #   2. Tier 1 Soft Technical Breach (-$300): Exits only if market structure / structural stop
        #      is broken; if structural stop holds, lets position breathe, saving 70% of winners.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # (none - two-tier evaluation added)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        tier2_catastrophe_breached = False
        tier1_soft_breached = False
        tier1_breathed = False

        if getattr(self.config, "enable_two_tier_protection", True):
            t2_limit = abs(float(getattr(self.config, "tier2_loss_usd", 500.0) or 500.0))
            t1_limit = abs(float(getattr(self.config, "tier1_loss_usd", 300.0) or 300.0))

            # [MODIFIED 2026-11-25]: Include live current_price quote to prevent 60s bar-close lag
            # [PREVIOUS CODE - PRESERVED]:
            # worst_pnl_usd = (obs.low - obs.entry_price) * obs.qty if side > 0 else (obs.entry_price - obs.high) * obs.qty
            # -----------------------------------------------------------------------------
            live_pnl_usd = (obs.current_price - obs.entry_price) * obs.qty * side
            bar_worst_pnl_usd = (obs.low - obs.entry_price) * obs.qty if side > 0 else (obs.entry_price - obs.high) * obs.qty
            worst_pnl_usd = min(live_pnl_usd, bar_worst_pnl_usd)

            if worst_pnl_usd <= -t2_limit:
                tier2_catastrophe_breached = True
            elif worst_pnl_usd <= -t1_limit:
                structure_broken = False
                if obs.initial_stop is not None and not math.isnan(obs.initial_stop) and obs.initial_stop > 0:
                    # [PREVIOUS CODE - PRESERVED]:
                    # structure_broken = (obs.low <= obs.initial_stop) if side > 0 else (obs.high >= obs.initial_stop)
                    live_stop_broken = (obs.current_price <= obs.initial_stop) if side > 0 else (obs.current_price >= obs.initial_stop)
                    bar_stop_broken = (obs.low <= obs.initial_stop) if side > 0 else (obs.high >= obs.initial_stop)
                    structure_broken = live_stop_broken or bar_stop_broken
                else:
                    structure_broken = is_degraded_thesis(thesis) or health.overall < 0.40

                if structure_broken:
                    tier1_soft_breached = True
                else:
                    tier1_breathed = True
        # =============================================================================

        # Determine exit action
        # Floor-tag runner gate: thesis must be intact and health not collapsing.
        # A tagged floor WITH degradation is a real exit, not an option to run.
        floor_tag_runner = (
            protection_breached
            and getattr(self.config, "enable_floor_tag_runner", True)
            and not early_invalidation_breach
            and lifecycle != LifecycleState.EXIT_CANDIDATE
            and health.overall >= self.config.health_weakening_threshold
            and not is_degraded_thesis(thesis)
        )

        # =============================================================================
        # [MODIFIED 2026-10-14]: CR-13 - Action determination with DOA stall harvest
        # ORIGINAL INTENT: Early invalidation was the only negative-R fast harvest.
        # REASON FOR CHANGE: Dead-money trades stuck at <= -0.25R with zero excursion for 12+ bars
        # held all the way to 30 bars or -1R. Trigger FULL_EXIT on doa_stall_triggered.
        # SAFE ROLLBACK: The original code is removed; rollback via git history.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-24]: Two-Tier Action Determination Priority
        # ORIGINAL INTENT: Checked early_invalidation_breach or doa_stall_triggered first.
        # REASON FOR CHANGE: Prioritize Tier 2 hard catastrophe breaker and Tier 1 confirmed
        # technical breach to immediately cut capital-destroying outliers.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if early_invalidation_breach or doa_stall_triggered:
        #     action = ExitAction.FULL_EXIT
        #     exit_ratio = 1.0
        # elif causal_peak_capture_triggered:
        #     action = ExitAction.FULL_EXIT if has_scaled_out else ExitAction.PARTIAL_EXIT
        #     exit_ratio = 1.0 if has_scaled_out else getattr(self.config, "scale_out_ratio", 0.50)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if tier2_catastrophe_breached or tier1_soft_breached:
            action = ExitAction.FULL_EXIT
            exit_ratio = 1.0
        # =============================================================================
        # [MODIFIED 2026-12-17]: Reorder Action Priority Below Partial Scale-Out & Giveback Guard
        # ORIGINAL INTENT: `elif early_invalidation_breach or doa_stall_triggered or dollar_peak_lock_triggered:`
        #   forced FULL_EXIT ahead of scale_out_triggered and giveback_guard_triggered.
        # REASON FOR CHANGE: R-based PARTIAL_EXIT rules (scale-out and profit_giveback_guard)
        #   must evaluate before dollar_peak_lock_triggered so scaled-out / giveback tests pass,
        #   while still protecting unscaled $250+ winners like MUU ($314.90 -> $136.10).
        # SAFE ROLLBACK: Original action ladder preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # elif early_invalidation_breach or doa_stall_triggered or dollar_peak_lock_triggered:
        #     action = ExitAction.FULL_EXIT
        #     exit_ratio = 1.0
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        elif early_invalidation_breach or doa_stall_triggered:
            action = ExitAction.FULL_EXIT
            exit_ratio = 1.0
        # =============================================================================
        elif causal_peak_capture_triggered:
            action = ExitAction.FULL_EXIT if has_scaled_out else ExitAction.PARTIAL_EXIT
            exit_ratio = 1.0 if has_scaled_out else getattr(self.config, "scale_out_ratio", 0.50)
        # =============================================================================
        # =============================================================================
        elif protection_breached or lifecycle == LifecycleState.EXIT_CANDIDATE:
            if floor_tag_runner and not has_scaled_out:
                # Evidence-driven refinement: the floor was tagged but the trade
                # thesis still holds. Bank half now; the remainder keeps this
                # same floor as its stop, so downside risk shrinks while the
                # measured post-exit continuation gets a vehicle. A second tag
                # (or any degradation) exits everything via has_scaled_out.
                action = ExitAction.PARTIAL_EXIT
                exit_ratio = getattr(self.config, "floor_tag_exit_ratio", 0.50)
            else:
                action = ExitAction.FULL_EXIT
                exit_ratio = 1.0
        elif ceiling_harvested and has_scaled_out:
            # Full harvest of runner at predicted max R ceiling
            action = ExitAction.FULL_EXIT
            exit_ratio = 1.0
        elif scale_out_triggered:
            # Stage 1 Scale-Out: Secure 50% core profit, trail remaining 50% as runner
            action = ExitAction.PARTIAL_EXIT
            exit_ratio = getattr(self.config, "scale_out_ratio", 0.50)
        elif giveback_guard_triggered:
            # Bank partial profit into demonstrated weakness while still green.
            action = ExitAction.PARTIAL_EXIT
            exit_ratio = self.config.profit_guard_exit_ratio
        # =============================================================================
        # [MODIFIED 2026-12-17]: Apply Dollar Peak Lock After R-Based Scale-Out & Giveback Guard
        # ORIGINAL INTENT: Replaced scale-out and giveback guard priority.
        # REASON FOR CHANGE: Preserve FULL_EXIT protection for $250+ winners (e.g. MUU) whose
        #   R-based giveback guard or scale-out did not fire, while keeping PARTIAL_EXIT contracts intact.
        # SAFE ROLLBACK: Remove elif branch below.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        elif dollar_peak_lock_triggered:
            action = ExitAction.FULL_EXIT
            exit_ratio = 1.0
        # =============================================================================
        elif (
            lifecycle == LifecycleState.DISTRIBUTION
            and health.overall < self.config.health_distribution_threshold
            and obs.r_multiple >= 0.0
        ):
            # Distribution trim only applies to PROFITABLE positions. Trimming a
            # losing position "because distribution" is a panic exit with extra
            # steps -- the protection floor already governs losses.
            action = ExitAction.PARTIAL_EXIT
            exit_ratio = getattr(self.config, "scale_out_ratio", 0.50)
        elif protection_updated:
            action = ExitAction.UPDATE_PROTECTION
            exit_ratio = 0.0
        else:
            action = ExitAction.HOLD
            exit_ratio = 0.0

        # Build evidence coverage and reason codes
        coverage = EvidenceEvaluator.compute_coverage(history_len, health, thesis)
        reasons = EvidenceEvaluator.build_reason_codes(
            lifecycle, health, thesis, protection_updated, is_runner
        )

        # =============================================================================
        # [MODIFIED 2026-11-24]: Two-Tier Reason Code Telemetry
        # ORIGINAL INTENT: Appended EARLY_THESIS_INVALIDATED or DOA_STAGNATION_HARVEST.
        # REASON FOR CHANGE: Tag decisions with TIER2_CATASTROPHE_BREAKER / TIER1_SOFT_TECHNICAL
        # for audit and reporting clarity.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if early_invalidation_breach:
        #     reasons.append(ReasonCode.EARLY_THESIS_INVALIDATED)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if tier2_catastrophe_breached:
            reasons.append(ReasonCode.TIER2_CATASTROPHE_BREAKER)
            reasons.append(ReasonCode.EMERGENCY_STOP)
        elif tier1_soft_breached:
            reasons.append(ReasonCode.TIER1_SOFT_TECHNICAL)
            reasons.append(ReasonCode.PROTECTION_BREACH)
        elif early_invalidation_breach:
            reasons.append(ReasonCode.EARLY_THESIS_INVALIDATED)
        # =============================================================================
        elif doa_stall_triggered:
            reasons.append(ReasonCode.DOA_STAGNATION_HARVEST)
        elif causal_peak_capture_triggered:
            reasons.append(ReasonCode.CAUSAL_PEAK_REVERSAL)
            if protection_breached:
                # Keep the hard-stop evidence visible when the tightened causal
                # floor and the live quote reach the broker boundary together.
                reasons.append(ReasonCode.PROTECTION_BREACH)
        elif floor_tag_runner and action == ExitAction.PARTIAL_EXIT:
            # Order matters: this must precede the plain PROTECTION_BREACH tag so
            # telemetry distinguishes "runner left behind" from "full cut".
            reasons.append(ReasonCode.FLOOR_TAG_RUNNER)
        elif protection_breached:
            reasons.append(ReasonCode.PROTECTION_BREACH)
        elif ceiling_harvested:
            reasons.append(ReasonCode.MAX_R_CEILING_REACHED)
        elif giveback_guard_triggered:
            reasons.append(ReasonCode.PROFIT_GIVEBACK_GUARD)
        # =============================================================================
        # [MODIFIED 2026-12-17]: Append ReasonCode.DOLLAR_PEAK_LOCK when Dollar Lock Exits
        # ORIGINAL INTENT: Returned without tagging the decision with DOLLAR_PEAK_LOCK.
        # REASON FOR CHANGE: Tag full exits triggered by dollar_peak_lock_triggered explicitly.
        # SAFE ROLLBACK: Remove elif branch below.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        elif dollar_peak_lock_triggered:
            reasons.append(ReasonCode.DOLLAR_PEAK_LOCK)
        # =============================================================================
        elif scale_out_triggered:
            reasons.append(ReasonCode.SCALE_OUT_TARGET)
        elif target_hit:
            reasons.append(ReasonCode.HEALTHY_TREND)

        return PISDecision(
            timestamp=obs.timestamp,
            symbol=obs.symbol,
            action=action,
            target_stop_loss=target_stop,
            exit_ratio=exit_ratio,
            reason_codes=reasons,
            health=health,
            thesis=thesis,
            runner_score=runner_score,
            confidence=coverage.confidence,
            lifecycle_state=lifecycle,
            evidence_coverage=coverage,
            peak_r=peak_r,
            trough_r=trough_r,
            predicted_max_r=predicted_max_r,
            runner_probability=runner_probability,
            metadata={
                "is_runner": is_runner,
                "protection_updated": protection_updated,
                "protection_breached": protection_breached,
                "tier2_catastrophe_breached": tier2_catastrophe_breached,
                "tier1_soft_breached": tier1_soft_breached,
                "tier1_breathed": tier1_breathed,
                "predicted_max_r": predicted_max_r,
                "runner_probability": runner_probability,
                "early_invalidation": early_invalidation_breach,
                "causal_peak_capture": causal_peak_capture_triggered,
                "causal_giveback_r": causal_giveback_r,
                "causal_giveback_threshold_r": causal_giveback_threshold,
            },
        )
