"""Pullback re-arm strategy (CR-02b).

Second-chance continuation entry for high-conviction movers that were
initially rejected by session-extreme or signal-bar chase vetoes.
Instead of loosening the veto, this strategy waits for the move to digest:
holding near highs/lows + multi-bar pullback + reclaiming EMA9 with volume.
"""

from __future__ import annotations

import logging
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register

logger = logging.getLogger("alphadesk")


@register
class PullbackRearm(Strategy):
        # =============================================================================
    # [MODIFIED 2026-10-25]: Mark experimental PullbackRearm as enabled_by_default = False
    # ORIGINAL INTENT: Strategy was enabled by default across all engine runs.
    # REASON FOR CHANGE: PullbackRearm is a specialized continuation strategy that should only
    # be active when explicitly requested in strategy suite configuration.
    # SAFE ROLLBACK: Set enabled_by_default = True.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    #     name = "pullback_rearm"
    #     description = "Pullback re-arm continuation entry following extreme/chase exhaustion"
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    name = "pullback_rearm"
    description = "Pullback re-arm continuation entry following extreme/chase exhaustion"
    enabled_by_default = False
    # =============================================================================

    is_breakout = False
    is_structural_breakout = False
    is_mean_reversion = False
    # Re-arm carries its own bar-structure location discipline (held EMA20
    # +/- 1.0 ATR + EMA9 reclaim + 0.5 ATR econ gate). Exempt from the
    # pipeline session-VWAP stretch veto, which otherwise rejects the exact
    # post-pullback reclaim this path exists for.
    skip_location_veto = True
    ml_threshold = 0.53
    evaluation_horizons = ["30m", "60m", "close"]
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.70,
        Regime.VOLATILE: 0.85,
    }

    default_params = {
        "rearm_lookback_bars": 30,
        # =============================================================================
        # [MODIFIED 2026-12-16]: Restore rearm_vol_z_min=1.0 after 1m/20-session check
        # ORIGINAL INTENT: Raised to 1.2 alongside 12:00 ET cutoff and candle body filter.
        # REASON FOR CHANGE: 20-session 1m-bar audit showed vol_z >= 1.2 filtered out 27
        #   morning trades (+$1,679.46, 59.3% WR), leaving only 3 trades (-$181.18).
        # SAFE ROLLBACK: Set rearm_vol_z_min=1.2.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "rearm_vol_z_min": 1.2,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "rearm_vol_z_min": 1.0,
        # =============================================================================
        "min_pullback_bars": 3,
        "atr_stop_mult": 1.5,
        "reward_risk": 2.0,
        "trailing_stop_atr_mult": 1.5,
        "min_minutes_since_open": 15,
        # =============================================================================
        # [ADDED 2026-12-16]: 12:00 ET Cutoff & Tighter 1m-Bar Quality Gates
        # ORIGINAL INTENT: rearm_vol_z_min=1.0, atr_stop_mult=2.0, no end_time cutoff.
        # REASON FOR CHANGE: 10-session 1m-bar audit showed 84% of pullback_rearm losses
        #   (-$1,340.10 of -$1,590.97) occurred after 12:00 ET (17:00 UTC).
        # SAFE ROLLBACK: Set end_time="16:00", rearm_vol_z_min=1.0, atr_stop_mult=2.0.
        "end_time": "12:00",
        # =============================================================================
        "max_entries_per_day": 1,
        "min_target_atr": 0.5,
        # =============================================================================
        # [ADDED 2026-10-14]: CR-02b - enable_pullback_rearm knob
        # ORIGINAL INTENT: Always-on strategy without explicit enable param.
        # REASON FOR CHANGE: Expose configurable enable_pullback_rearm parameter and env support.
        # SAFE ROLLBACK: Remove param.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "enable_pullback_rearm": True,
        # =============================================================================
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._traded.clear()

    def on_entry_filled(self, symbol: str, timestamp: object) -> None:
        dt = getattr(timestamp, "date", lambda: timestamp)()
        self._traded.add((symbol, dt))

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        p = self.params
        import os
        if not bool(p.get("enable_pullback_rearm", True)) or os.environ.get("ENABLE_PULLBACK_REARM", "1").lower() in ("0", "false", "no"):
            return None
        if len(df) < 35:
            return None

        # Exit management handled by PIS
        if ctx.position is not None:
            return None

        now_et = ctx.now.astimezone(ZoneInfo("America/New_York"))
        mins_et = now_et.hour * 60 + now_et.minute
        minutes_from_open = mins_et - (9 * 60 + 30)
        if minutes_from_open < int(p.get("min_minutes_since_open", 15)):
            return None
        # =============================================================================
        # [ADDED 2026-12-16]: Enforce PullbackRearm 12:00 ET Afternoon Cutoff
        # ORIGINAL INTENT: Allowed afternoon entries (SMCI -$415.91, ANT -$394.65, VNDA -$382.91).
        # REASON FOR CHANGE: Eliminate afternoon chop bleed (-$1,340.10 over 10 sessions).
        # SAFE ROLLBACK: Set PULLBACK_REARM_END_TIME="16:00" or end_time="16:00".
        from datetime import time as dtime
        end_time_str = os.environ.get("PULLBACK_REARM_END_TIME", str(p.get("end_time", "12:00")))
        if end_time_str and now_et.time() > dtime.fromisoformat(end_time_str):
            return None
        # =============================================================================

        today_date = now_et.date()
        if p.get("max_entries_per_day", 1) > 0 and (symbol, today_date) in self._traded:
            return None

        last = df.iloc[-1]
        needed = ("close", "open", "high", "low", "ema9", "ema20", "vwap", "atr14", "vol_z")
        if any(pd.isna(last.get(c)) for c in needed):
            return None

        close = float(last["close"])
        open_px = float(last["open"])
        ema9 = float(last["ema9"])
        ema20 = float(last["ema20"])
        vwap = float(last["vwap"])
        atr = float(last["atr14"])
        vol_z = float(last["vol_z"])

        # =============================================================================
        # [MODIFIED 2026-12-16]: Sync fallback rearm_vol_z_min=1.0
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if atr <= 0 or vol_z < float(p.get("rearm_vol_z_min", 1.2)):
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if atr <= 0 or vol_z < float(p.get("rearm_vol_z_min", 1.0)):
        # =============================================================================
            return None

        lookback = int(p.get("rearm_lookback_bars", 30))
        recent_df = df.iloc[-lookback:]
        if len(recent_df) < 10:
            return None

        # ---- Long Pullback Re-Arm ----
        # =============================================================================
        # [MODIFIED 2026-12-16]: Strict VWAP Alignment & Bullish Candle Confirmation
        # ORIGINAL INTENT: Allowed ema20 >= vwap - 0.2*atr and any close > ema9 (even red bars).
        # REASON FOR CHANGE: Longs had 29.4% WR (-$1,294.33) due to dead-cat bounces.
        # SAFE ROLLBACK: Restore - 0.2 * atr slack and remove close > open.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # long_aligned = ema20 >= (vwap - 0.2 * atr) and close > vwap
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        long_aligned = ema20 > vwap and close > vwap and close > open_px
        # =============================================================================
        if ctx.daily_sma20 is not None and close < ctx.daily_sma20:
            long_aligned = False

        if long_aligned and (ctx.mover_bias != "loser"):
            # 2. Reclaim: Prior bars dipped below EMA9, current bar reclaims above EMA9
            prev_bars = df.iloc[-4:-1]
            had_pullback = (prev_bars["close"] <= prev_bars["ema9"]).any() or (prev_bars["low"] <= prev_bars["ema20"]).any()
            reclaimed_ema9 = close > ema9 and df["close"].iloc[-2] <= df["ema9"].iloc[-2]

            # 3. Held structure: Low of pullback did not break below EMA20 - 1.0*ATR
            recent_low = float(prev_bars["low"].min())
            held_structure = recent_low >= (ema20 - 1.0 * atr)

            if had_pullback and reclaimed_ema9 and held_structure:
                stop = round(min(recent_low - 0.2 * atr, close - float(p.get("atr_stop_mult", 2.0)) * atr), 4)
                risk_dist = close - stop
                min_target_atr = float(p.get("min_target_atr", 0.5))
                if risk_dist >= min_target_atr * atr:
                    target = round(close + float(p.get("reward_risk", 2.0)) * risk_dist, 4)
                    confidence = min(0.85, 0.60 + 0.05 * min(vol_z, 2.0))
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.ENTER_LONG,
                        confidence=confidence,
                        strategy=self.name,
                        reason=f"Pullback re-arm: reclaimed EMA9 after {len(prev_bars)}-bar dip (vol_z {vol_z:.1f})",
                        price=close,
                        stop_loss=stop,
                        take_profit=target,
                    )

        # ---- Short Pullback Re-Arm ----
        # =============================================================================
        # [MODIFIED 2026-12-16]: Strict VWAP Alignment & Bearish Candle Confirmation
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # short_aligned = ema20 <= (vwap + 0.2 * atr) and close < vwap
        # -----------------------------------------------------------------------------
        # [MODIFIED 2026-12-17]: Restore Profitable Short Slack While Keeping Strict Long Filter
        # ORIGINAL INTENT: 2026-12-16 comment cited poor LONG WR (29.4%, -$1,294.33), yet
        #   symmetrically tightened shorts too.
        # REASON FOR CHANGE: 1m-bar replay across all pullback_rearm trades proved strict long
        #   filtering blocked 23 losing longs (-$523.46, GOOD), whereas strict short filtering
        #   blocked 30 PROFITABLE shorts (+$638.52, BAD). Last 20 sessions shorts had 62.1% WR
        #   (+$623.20, PF 1.39). Restoring short slack preserves winning shorts without re-admitting
        #   losing dead-cat long bounces.
        # SAFE ROLLBACK: Re-enable `ema20 < vwap and close < vwap and close < open_px` below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # short_aligned = ema20 < vwap and close < vwap and close < open_px
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        short_aligned = ema20 <= (vwap + 0.2 * atr) and close < vwap
        # =============================================================================
        if ctx.daily_sma20 is not None and close > ctx.daily_sma20:
            short_aligned = False

        if short_aligned and (ctx.mover_bias != "gainer"):
            prev_bars = df.iloc[-4:-1]
            had_pullback = (prev_bars["close"] >= prev_bars["ema9"]).any() or (prev_bars["high"] >= prev_bars["ema20"]).any()
            reclaimed_ema9 = close < ema9 and df["close"].iloc[-2] >= df["ema9"].iloc[-2]

            recent_high = float(prev_bars["high"].max())
            held_structure = recent_high <= (ema20 + 1.0 * atr)

            if had_pullback and reclaimed_ema9 and held_structure:
                stop = round(max(recent_high + 0.2 * atr, close + float(p.get("atr_stop_mult", 2.0)) * atr), 4)
                risk_dist = stop - close
                min_target_atr = float(p.get("min_target_atr", 0.5))
                if risk_dist >= min_target_atr * atr:
                    target = round(close - float(p.get("reward_risk", 2.0)) * risk_dist, 4)
                    confidence = min(0.85, 0.60 + 0.05 * min(vol_z, 2.0))
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.ENTER_SHORT,
                        confidence=confidence,
                        strategy=self.name,
                        reason=f"Pullback re-arm short: rejected EMA9 after {len(prev_bars)}-bar bounce (vol_z {vol_z:.1f})",
                        price=close,
                        stop_loss=stop,
                        take_profit=target,
                    )

        return None
