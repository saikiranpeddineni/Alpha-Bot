"""PIS Thesis Drift Tracking Engine.

Measures thesis degradation, adverse excursion, and trade stagnation.
"""

from __future__ import annotations

import math

from app.pis.models import PISConfig, PositionObservation, ThesisDrift


class ThesisDriftEvaluator:
    """Evaluates position thesis health and degradation without numerical instability."""

    def __init__(self, config: PISConfig | None = None) -> None:
        self.config = config or PISConfig()

    def evaluate(
        self,
        obs: PositionObservation,
        trough_r: float,
        stagnation_bars: int,
        peak_r: float = 0.0,
        history_len: int = 1,
    ) -> ThesisDrift:
        """Evaluate thesis drift for a position observation.

        Args:
            obs: PositionObservation snapshot.
            trough_r: Lowest R-multiple recorded for position.
            stagnation_bars: Count of consecutive bars with flat/no progress.
            peak_r: Highest R-multiple recorded for position.
            history_len: Total count of bars observed so far.

        Returns:
            ThesisDrift object.
        """
        # Adverse excursion magnitude (in R)
        adverse_r = abs(min(0.0, trough_r))
        if math.isnan(adverse_r) or math.isinf(adverse_r):
            adverse_r = 0.0

        # Score component based on adverse excursion (0.0 = clean, 1.0 = approaching stop boundary)
        adverse_penalty = max(0.0, min(1.0, adverse_r / 1.00))

        # Stagnation component (0.0 = fresh/moving, 1.0 = completely stalled)
        max_bars = max(1, self.config.stagnation_max_bars)
        stagnation_penalty = max(0.0, min(1.0, stagnation_bars / max_bars))

        # Composite drift score [0.0, 1.0] where higher = worse degradation
        drift_score = max(0.0, min(1.0, (adverse_penalty * 0.70) + (stagnation_penalty * 0.30)))

        # Early Thesis Invalidation (Quadrant 2 - Asymmetric Loss Reduction):
        # Cuts trades that show sustained structural failure and heavy adverse excursion (<= -0.55R)
        # with zero upside traction within the initial entry window, preserving capital before full -1.0R stop.
        early_invalidation = False
        # =============================================================================
        # [MODIFIED 2026-12-23]: Skip Early Invalidation for Excluded Strategies (ORB)
        # ORIGINAL INTENT: Evaluated early_invalidation for every strategy whenever
        #   enable_early_invalidation was True.
        # REASON FOR CHANGE: Per-strategy Nov 02 - Dec 22 1-min replay showed early
        #   invalidation helped gap_and_go (+$217.73) and pullback_rearm (+$160.26) but
        #   cost orb -$1,284.38 vs SL/EOD (-$1,698.38 vs SL/2R). Hard stop-loss and
        #   Two-Tier Protection remain unchanged.
        # SAFE ROLLBACK: The original line is preserved below as a comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if getattr(self.config, "enable_early_invalidation", True):
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        _obs_strat = str(getattr(obs, "strategy", "") or "").strip().lower()
        _excluded_early = {
            str(s).strip().lower()
            for s in (getattr(self.config, "early_invalidation_excluded_strategies", ()) or ())
        }
        if getattr(self.config, "enable_early_invalidation", True) and _obs_strat not in _excluded_early:
        # =============================================================================
            # --- NEW IMPLEMENTATION ---
            # Require at least min_early_bars (default 2 completed observation bars)
            # before evaluating early thesis invalidation. This prevents instant 0-second
            # scratch exits on the entry fill tick (history_len == 1) before the setup
            # has printed a single full candle of price action.
            max_early_bars = getattr(self.config, "early_invalidation_max_bars", 5)
            min_early_bars = getattr(self.config, "early_invalidation_min_bars", 2)
            confirmation_bars = max(
                1,
                int(getattr(self.config, "early_invalidation_confirmation_bars", 2)),
            )
            earliest_confirmed_bar = min_early_bars + confirmation_bars - 1
            r_threshold = getattr(self.config, "early_invalidation_r_threshold", -0.55)
            if (
                earliest_confirmed_bar <= history_len <= max_early_bars
                and obs.r_multiple <= r_threshold
                and peak_r <= 0.05
            ):
                # Check for volume/wick confirmation of aggressive rejection
                bar_range = obs.high - obs.low
                adverse_wick = (obs.high - obs.close) if obs.side > 0 else (obs.close - obs.low)
                wick_ratio = adverse_wick / max(1e-6, bar_range)
                if wick_ratio >= 0.60 or obs.r_multiple <= -0.65:
                    early_invalidation = True

        # Structural invalidation:
        # 1. Early thesis failure within entry window (Quadrant 2)
        # 2. Severe adverse excursion approaching hard risk boundary (>= 0.90R)
        # 3. Complete momentum stagnation (>= max_bars)
        # 4. Composite drift score exceeding critical structural threshold (>= 0.70)
        #
        # Do not turn a merely underwater 15-minute trade into a discretionary
        # panic exit. The former ``history_len >= 15 and R <= -0.40`` rule was
        # firing on ordinary live pullbacks (QQQ/SPY/CRWV on 2026-10-16) and
        # then the lifecycle persistence gate converted it into FULL_EXIT.
        # DOA_STAGNATION_HARVEST in ExitPlanner already handles genuinely dead
        # money, while the broker stop remains the hard loss boundary.
        is_degraded = (
            early_invalidation
            or drift_score >= 0.70
            or stagnation_bars >= max_bars
            or adverse_r >= 0.90
        )

        return ThesisDrift(
            drift_score=drift_score,
            adverse_excursion_r=adverse_r,
            stagnation_bars=stagnation_bars,
            is_degraded=is_degraded,
            early_invalidation_detected=early_invalidation,
        )
