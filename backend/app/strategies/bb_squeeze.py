"""Bollinger Band Squeeze Strategy.

Enters on volume-confirmed breakouts from low-volatility consolidation periods (squeezes).
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register

EVENT_WINDOW_BARS = 3  # short confirmation window

@register
class BollingerBandSqueeze(Strategy):
    name = "bb_squeeze"
    description = "Volume-confirmed breakout from a Bollinger Band squeeze"

    is_breakout = True
    is_structural_breakout = True
    ml_threshold = 0.53
    evaluation_horizons = ["60m", "close"]
    regime_weights = {
        Regime.TREND_UP: 1.10, Regime.TREND_DOWN: 1.10, Regime.RANGE: 0.80, Regime.VOLATILE: 0.90
    }
    default_params = {
        "width_percentile_lookback": 100,
        "width_percentile_threshold": 0.15,
        "vol_z_min": 1.0,
        # =============================================================================
        # [MODIFIED 2026-11-12]: High-Margin Reward:Risk (2.5R) and 3.5% Minimum Target Floor
        # ORIGINAL INTENT: reward_risk was 2.0 without any minimum profit margin percentage.
        # REASON FOR CHANGE: User directive: "make sure we make huge profits with great margins and not small trades,
        #   min profit should be more than 3-4%". Raising reward_risk to 2.5 and adding min_profit_pct (0.035).
        #   Preserve atr_stop_mult: 2.0 and trailing_stop_atr_mult: 1.5.
        # SAFE ROLLBACK: Previous line preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "atr_stop_mult": 2.0,
        # "reward_risk": 2.0,
        # "trailing_stop_atr_mult": 1.5,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "atr_stop_mult": 2.0,
        "reward_risk": 2.5,
        "min_profit_pct": 0.035,
        "trailing_stop_atr_mult": 1.5,
        # =============================================================================
        "use_trend_filter": True,
        # =============================================================================
        # [MODIFIED 2026-10-14]: CR-04 — BB Squeeze min_minutes and new gates
        # ORIGINAL INTENT: min_minutes_since_open=5; open-auction excluded for 5 bars.
        # REASON FOR CHANGE: 5 minutes is not enough for a reliable VWAP/BB context.
        #   Squeezes need an established intraday range (>=15 min) for the band width
        #   percentile to be meaningful. Also adding:
        #   - breakout_buffer_atr: bar must close >= bb_upper + 0.2*ATR to kill head-fake wick tags.
        #   - volatile_squeeze_pct: VOLATILE regime allowed only when true extreme squeeze (<=0.10 pct) AND vol>=1.5.
        #   - min_target_atr: economic gate — skip when target < 0.5*ATR (uneconomic R).
        # SAFE ROLLBACK: Set min_minutes_since_open=5, breakout_buffer_atr=0.0,
        #   volatile_squeeze_pct=None, min_target_atr=0.0
        # [NEW CODE]:
        "min_minutes_since_open": 15,          # CR-04: need established VWAP range
        # =============================================================================
        # [MODIFIED 2026-12-16]: Restore afternoon window (16:00 ET) for BB Squeeze
        # ORIGINAL INTENT: 10-session audit set end_time="14:00" after one TWLO loss (-$104.72).
        # REASON FOR CHANGE: 20-session audit proved >=14:00 ET is bb_squeeze's highest-PnL
        #   window (+$1,045.03, 62.5% WR, 43% of total strategy PnL). Preserving 16:00 keeps
        #   the env-var/param hook without sacrificing profitable afternoon squeezes.
        # SAFE ROLLBACK: Set end_time="14:00" or BB_SQUEEZE_END_TIME="14:00".
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "end_time": "14:00",
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "end_time": "16:00",
        # =============================================================================
        "event_window_bars": EVENT_WINDOW_BARS,
        "breakout_buffer_atr": 0.2,            # CR-04: kill head-fake wick tags (must clear bb_upper + 0.2*ATR)
        "volatile_squeeze_pct": 0.10,          # CR-04: allow VOLATILE only if width_pct <= this extreme
        "volatile_min_vol_z": 1.5,             # CR-04: allow VOLATILE only if vol_z >= this threshold
        "min_target_atr": 0.5,                 # CR-04: economic gate (target < 0.5*ATR = skip)
        # =============================================================================
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        # {symbol: {"long": {"time": datetime, "emitted": bool}, "short": ...}}
        self._events: dict[str, dict[str, dict]] = {}

    def reset(self) -> None:
        self._events.clear()

    def _set_event(self, symbol: str, side: str, event_time: datetime) -> None:
        if symbol not in self._events:
            self._events[symbol] = {}
        self._events[symbol][side] = {"time": event_time, "emitted": False}

    def _check_and_consume_event(self, symbol: str, side: str, df: pd.DataFrame, window: int) -> bool:
        """Timestamp-based confirmation.

        Positional indices (``len(df)``) are constant under fixed-length rolling
        windows, which permanently froze events at ``bars_elapsed == 0`` — the
        strategy could never confirm or expire an event. Elapsed bars are now
        derived from the event timestamp's location inside the current frame.
        """
        if symbol not in self._events or side not in self._events[symbol]:
            return False

        event = self._events[symbol][side]
        if event["emitted"]:
            return False

        try:
            event_idx = df.index.get_loc(event["time"])
        except KeyError:
            # Event rolled out of the frame without confirming.
            self._events[symbol].pop(side, None)
            return False

        bars_elapsed = (len(df) - 1) - event_idx
        # Must be within window, and > 0 (don't fire on the exact bar it was armed, wait for confirmation)
        if 0 < bars_elapsed <= window:
            event["emitted"] = True
            return True

        # Expired
        if bars_elapsed > window:
            self._events[symbol].pop(side, None)

        return False

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        p = self.params
        if ctx.position is not None:
            return None

        # Block the violently erratic opening auction and late-day EOD traps
        import os
        from datetime import time as dtime
        from zoneinfo import ZoneInfo
        now_et = ctx.now.astimezone(ZoneInfo("America/New_York"))
        mins_since_open = (now_et.hour * 60 + now_et.minute) - (9 * 60 + 30)
        if mins_since_open < p.get("min_minutes_since_open", 5):
            return None
        # =============================================================================
        # [ADDED 2026-12-16]: Enforce BB Squeeze afternoon entry cutoff (default 14:00 ET)
        # ORIGINAL INTENT: Allowed new entries up to 15:59 ET without time to hit 2.5R/3.5%.
        # REASON FOR CHANGE: Prevent late-session entries that bleed into EOD liquidation.
        # SAFE ROLLBACK: Comment out the end_t check below or set BB_SQUEEZE_END_TIME="16:00".
        # =============================================================================
        # [MODIFIED 2026-12-17]: Align p.get("end_time") Fallback With "16:00" Default
        # ORIGINAL INTENT: default_params restored "end_time": "16:00", but this fallback
        #   still defaulted to "14:00" if a caller supplied custom params without end_time.
        # REASON FOR CHANGE: >14:00 ET is bb_squeeze's highest-PF window (+$1,392.49, PF 13.99
        #   since Nov 1; +$1,075.15, PF 2.37 all-time). Prevent silent fallback cutoff.
        # SAFE ROLLBACK: Previous line preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # end_time_str = os.environ.get("BB_SQUEEZE_END_TIME", str(p.get("end_time", "14:00")))
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        end_time_str = os.environ.get("BB_SQUEEZE_END_TIME", str(p.get("end_time", "16:00")))
        # =============================================================================
        if end_time_str:
            end_t = dtime.fromisoformat(end_time_str)
            if now_et.time() > end_t:
                return None
        # =============================================================================

        lb = int(p["width_percentile_lookback"])
        if len(df) < lb + 5:
            return None

        last, prev = df.iloc[-1], df.iloc[-2]
        needed = ("bb_width", "bb_upper", "bb_lower", "vol_z", "atr14")
        if any(pd.isna(last.get(c)) for c in needed) or any(pd.isna(prev.get(c)) for c in ("bb_upper", "bb_lower")):
            return None

        close = float(last["close"])
        vol_z = float(last["vol_z"])
        atr = float(last["atr14"])
        if atr <= 0:
            return None

        window = int(p.get("event_window_bars", EVENT_WINDOW_BARS))

        # Check if squeezed within the last 5 bars (consolidation phase)
        width_series = df["bb_width"]
        squeeze_active = False
        for i in range(-5, 0):
            window_df = width_series.iloc[i - lb : i].dropna()
            if len(window_df) < lb // 2:
                continue
            val = width_series.iloc[i]
            pct = (window_df <= val).mean()
            if pct <= p["width_percentile_threshold"]:
                squeeze_active = True
                break

        if squeeze_active:
            crossed_up = prev["close"] <= prev["bb_upper"] and close > last["bb_upper"]
            crossed_down = prev["close"] >= prev["bb_lower"] and close < last["bb_lower"]

            # Anchor events to the decision bar's own timestamp so the event can
            # be located inside future (possibly fixed-length) frames.
            event_ts = df.index[-1].to_pydatetime()
            if crossed_up and vol_z >= p["vol_z_min"]:
                self._set_event(symbol, "long", event_ts)
            if crossed_down and vol_z >= p["vol_z_min"]:
                self._set_event(symbol, "short", event_ts)

        # Check for confirmed event
        confirmed_long = self._check_and_consume_event(symbol, "long", df, window)
        confirmed_short = self._check_and_consume_event(symbol, "short", df, window)

        if not confirmed_long and not confirmed_short:
            return None

        # Ensure the breakout is still valid and hasn't totally collapsed back into the band
        if confirmed_long and close < last["bb_mid"]:
            return None
        if confirmed_short and close > last["bb_mid"]:
            return None

        # =============================================================================
        # [ADDED 2026-10-14]: CR-04 — breakout_buffer_atr head-fake kill
        # ORIGINAL INTENT: Only check close vs bb_mid; any close above bb_upper counted.
        # REASON FOR CHANGE: Wick tags at exactly bb_upper trigger false confirmations.
        #   Requiring close >= bb_upper + 0.2*ATR ensures the breakout bar body has
        #   genuinely cleared the band, not just poked it with a wick.
        # SAFE ROLLBACK: Set breakout_buffer_atr=0.0
        bb_upper = float(last["bb_upper"])
        bb_lower = float(last["bb_lower"])
        buf_atr = float(p.get("breakout_buffer_atr", 0.2)) * atr
        if buf_atr > 0:
            if confirmed_long and close < (bb_upper + buf_atr):
                return None
            if confirmed_short and close > (bb_lower - buf_atr):
                return None
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-11-04]: Anti-Counter-Trend & Falling Knife Protection for BB Squeeze
        # ORIGINAL INTENT: Only checked EMA20 vs VWAP after 30 minutes, allowing long squeeze
        # entries on collapsing stocks trading below VWAP and session open (e.g. ADI on Nov 3).
        # Also lacked penny stock minimum price filtering.
        # REASON FOR CHANGE: Forensic audit of Nov 3 showed -$142.08 loss on ADI when BB Squeeze
        # bought long into an intraday breakdown below VWAP. Breakout long must be >= VWAP and
        # >= session open; breakdown short must be <= VWAP and <= session open.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # Structural VWAP vs EMA20 trend filter (sibling-proven anchor) to
        # # filter out false breakouts (head-fakes). After the first 30 minutes
        # # the EMA20/session-VWAP relationship is reliable; before that, both
        # # are still catching up to the gap, so structural checks are skipped.
        # if p.get("use_trend_filter", True):
        #     ema20 = float(last.get("ema20", 0.0))
        #     vwap_px = float(last.get("vwap", 0.0))
        #     if ema20 > 0 and vwap_px > 0 and mins_since_open > 30:
        #         structural_uptrend = ema20 > vwap_px
        #         structural_downtrend = ema20 < vwap_px
        #         if confirmed_long and structural_downtrend:
        #             return None
        #         if confirmed_short and structural_uptrend:
        #             return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Universal penny stock rejection: BB Squeeze requires institutional volatility structure
        if close < 5.0:
            return None

        # Intraday VWAP, session open, and mover bias alignment
        vwap_px = float(last.get("vwap", 0.0))
        session_open = float(df["open"].iloc[0]) if ("open" in df.columns and len(df) > 0) else None
        is_gainer = getattr(ctx, "mover_bias", None) == "gainer" or getattr(ctx, "is_gainer", False)
        is_loser = getattr(ctx, "mover_bias", None) == "loser" or getattr(ctx, "is_loser", False)

        # Do not buy long breakout if price is below VWAP or below session open (falling knife)
        if confirmed_long:
            if vwap_px > 0 and close < vwap_px:
                return None
            if session_open is not None and close < session_open:
                return None
            if is_loser:
                return None

        # Do not short breakdown if price is above VWAP or above session open (counter-trend)
        if confirmed_short:
            if vwap_px > 0 and close > vwap_px:
                return None
            if session_open is not None and close > session_open:
                return None
            if is_gainer:
                return None

        if p.get("use_trend_filter", True):
            ema20 = float(last.get("ema20", 0.0))
            if ema20 > 0 and vwap_px > 0 and mins_since_open > 30:
                structural_uptrend = ema20 > vwap_px
                structural_downtrend = ema20 < vwap_px
                if confirmed_long and structural_downtrend:
                    return None
                if confirmed_short and structural_uptrend:
                    return None
        # =============================================================================

            from app.core.domain import Regime
            # =============================================================================
            # [MODIFIED 2026-10-14]: CR-04 — Intelligent VOLATILE regime handling for extreme squeezes
            # ORIGINAL INTENT: Blanket VOLATILE reject regardless of squeeze quality.
            # REASON FOR CHANGE: An extreme squeeze (width_pct <= volatile_squeeze_pct=0.10)
            #   in a VOLATILE regime represents the coil before the spring — this is exactly
            #   when BB squeeze has highest expected value. Blanket rejection throws away
            #   the highest-quality setups. Allow when: extreme squeeze AND vol_z >= 1.5.
            # SAFE ROLLBACK: Remove the condition; keep the original blanket VOLATILE reject.
            # [NEW CODE]:
            if ctx.regime == Regime.VOLATILE:
                volatile_squeeze_pct = float(p.get("volatile_squeeze_pct", 0.10))
                # Compute the current bar's width percentile
                w_series = df["bb_width"].iloc[:-1].dropna()
                lb = int(p["width_percentile_lookback"])
                current_width_pct = (w_series.iloc[-lb:] <= float(last["bb_width"])).mean() if len(w_series) >= lb // 2 else 1.0
                is_extreme_squeeze = current_width_pct <= volatile_squeeze_pct
                # [NEW CODE]:
                volatile_min_vol = float(p.get("volatile_min_vol_z", 1.5))
                high_vol = vol_z >= volatile_min_vol
                if not (is_extreme_squeeze and high_vol):
                    return None  # Still reject non-extreme VOLATILE
            # =============================================================================

        confidence = min(0.85, 0.55 + 0.08 * max(0.0, vol_z))

        if confirmed_long:
            stop = close - p["atr_stop_mult"] * atr
            risk = close - stop
            # =============================================================================
            # [MODIFIED 2026-11-12]: Enforce Minimum Profit Margin Floor (>= 3.5%) on BB Squeeze Long Target
            # ORIGINAL INTENT: target was close + p["reward_risk"] * risk without % profit floor.
            # REASON FOR CHANGE: User directive: "make sure we make huge profits with great margins and not small trades,
            #   min profit should be more than 3-4%". Enforce min_profit_pct (default 3.5%).
            # SAFE ROLLBACK: Previous line preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # target = close + p["reward_risk"] * risk
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            rr = float(p.get("reward_risk", 2.5))
            min_profit_pct = float(p.get("min_profit_pct", 0.035))
            calc_target = close + rr * risk
            target = max(calc_target, close * (1.0 + min_profit_pct))
            # =============================================================================
            # =============================================================================
            # [ADDED 2026-10-14]: CR-04 — Economic gate (min_target_atr)
            # ORIGINAL INTENT: No target-size sanity check; all confirmed breakouts emitted.
            # REASON FOR CHANGE: When ATR is very small, the reward (target - entry) can be
            #   sub-ATR, making the trade uneconomic relative to spread + slippage costs.
            #   Skip when target - entry < 0.5 * ATR (mirrors vwap_reversion.py:100-105).
            # SAFE ROLLBACK: Set min_target_atr=0.0
            min_t_atr = float(p.get("min_target_atr", 0.5))
            if min_t_atr > 0 and risk > 0 and (target - close) < min_t_atr * atr:
                return None
            # =============================================================================
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=confidence,
                strategy=self.name,
                reason=f"BB Squeeze breakout up confirmed (vol z {vol_z:.1f})",
                price=close,
                stop_loss=stop,
                take_profit=target,
            )

        if confirmed_short:
            stop = close + p["atr_stop_mult"] * atr
            risk = stop - close
            # =============================================================================
            # [MODIFIED 2026-11-12]: Enforce Minimum Profit Margin Floor (>= 3.5%) on BB Squeeze Short Target
            # ORIGINAL INTENT: target was close - p["reward_risk"] * risk without % profit floor.
            # REASON FOR CHANGE: User directive: "make sure we make huge profits with great margins and not small trades,
            #   min profit should be more than 3-4%". Enforce min_profit_pct (default 3.5%).
            # SAFE ROLLBACK: Previous line preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # target = close - p["reward_risk"] * risk
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            rr = float(p.get("reward_risk", 2.5))
            min_profit_pct = float(p.get("min_profit_pct", 0.035))
            calc_target = close - rr * risk
            target = min(calc_target, close * (1.0 - min_profit_pct))
            # =============================================================================
            # Economic gate (same as long)
            min_t_atr = float(p.get("min_target_atr", 0.5))
            if min_t_atr > 0 and risk > 0 and (close - target) < min_t_atr * atr:
                return None
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=confidence,
                strategy=self.name,
                reason=f"BB Squeeze breakout down confirmed (vol z {vol_z:.1f})",
                price=close,
                stop_loss=stop,
                take_profit=target,
            )

        return None
