"""EMA momentum crossover with MACD-inflection pending event design.

Entry flow:
  1. MACD histogram inflection (histogram turns up/down on the current bar)
     creates a pending momentum event for the symbol/direction.
  2. The event stays valid for up to EVENT_WINDOW_BARS completed 1-minute bars.
  3. On each subsequent bar, if the standard confirmation conditions align
     (EMA trend direction, price vs VWAP, RSI range, volume z-score), a
     candidate signal is emitted and the event is consumed.
  4. Only one candidate is emitted per event.  After expiry or consumption a
     new inflection is required to re-arm.

Exit: EMA9/EMA20 cross-reversal while a momentum position is open.
"""

from __future__ import annotations

import logging

import pandas as pd

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register

logger = logging.getLogger("alphadesk")

EVENT_WINDOW_BARS = 10  # max bars a pending MACD event stays valid


@register
class MomentumCross(Strategy):
    name = "momentum"
    description = "EMA crossover momentum with MACD inflection pending event"

    is_breakout = True
    # Momentum confirmation is a continuation setup, not an opening-range
    # structural breakout.  It must remain subject to multi-bar exhaustion and
    # session-extreme protection.
    is_structural_breakout = False
    ml_threshold = 0.55
    evaluation_horizons = ["60m", "close"]
    regime_weights = {
        Regime.TREND_UP: 1.20, Regime.TREND_DOWN: 1.05, Regime.RANGE: 0.60, Regime.VOLATILE: 0.80
    }

    # =============================================================================
    # [MODIFIED 2026-10-14]: CR-01 & CR-02 - Momentum Timing & Stop Calibration
    # ORIGINAL INTENT: 10-bar MACD window, vol_z_min 0.5, rsi 50-78, min_minutes_since_open 5 unenforced,
    # and dynamic stop tightening to 1.0 on climax volume.
    # REASON FOR CHANGE: Momentum was the bot's largest loss contributor (632 trades, -$6,104).
    # Tightened admission via intelligence (vol 1.2, RSI 55-70), adaptive event window (3 bars),
    # stop widening on climax volume to 2.5 ATR (anti-stop hunt), and 1-trade/day cap.
    # SAFE ROLLBACK: The original code is removed; rollback via git history.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        # {symbol: {"long": {time, emitted}, "short": {time, emitted}}}
        self._events: dict[str, dict[str, dict]] = {}
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._events.clear()
        self._traded.clear()

    def on_entry_filled(self, symbol: str, timestamp: object) -> None:
        dt = getattr(timestamp, "date", lambda: timestamp)()
        self._traded.add((symbol, dt))

    default_params = {
        "rsi_min": 55.0,
        "rsi_max": 70.0,
        "vol_z_min": 1.2,
        "event_window_bars": 3,
        # =============================================================================
        # [MODIFIED 2026-12-16]: Tighten Momentum Stops, HTF Filter, ER20 & 12:00 ET Cutoff
        # ORIGINAL INTENT: atr_stop_mult=2.0, climax_stop_mult=2.5, htf_trend_filter=False,
        #   min_er20=0.25, no end_time cutoff.
        # REASON FOR CHANGE: 10-session 1m-bar audit showed BKV (-$503.88, 0.07R MFE) and
        #   COGT (-$210.25, 0.00R MFE) entered without 15m HTF alignment and wide 2.0-2.5 ATR stops.
        # SAFE ROLLBACK: Previous values preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "atr_stop_mult": 2.0,
        # "climax_stop_mult": 2.5,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "atr_stop_mult": 1.5,
        "climax_stop_mult": 1.8,
        "end_time": "12:00",
        # =============================================================================
        # =============================================================================
        # [MODIFIED 2026-11-12]: High-Margin Reward:Risk (2.5R) and 3.5% Minimum Target Floor
        # ORIGINAL INTENT: reward_risk was 1.8 without any minimum profit margin percentage.
        # REASON FOR CHANGE: User directive: "make sure we make huge profits with great margins and not small trades,
        #   min profit should be more than 3-4%". Raising reward_risk to 2.5 and adding min_profit_pct (0.035).
        # SAFE ROLLBACK: Previous line preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "reward_risk": 1.8,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "reward_risk": 2.5,
        "min_profit_pct": 0.035,
        # =============================================================================
        "trailing_stop_atr_mult": 1.5,
        # =============================================================================
        # [MODIFIED 2026-12-16]: Enable 15m HTF Trend Filter & Raise ER20 to 0.35
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "htf_trend_filter": False,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "htf_trend_filter": True,
        # =============================================================================
        "use_structural_vwap_filter": True,
        "min_minutes_since_open": 10,
        "max_entries_per_day": 1,
        "min_target_atr": 0.5,
        # =============================================================================
        # [MODIFIED 2026-10-14]: CR-01 - Efficiency, Climax & Stacked EMA Intelligence
        # ORIGINAL INTENT: No efficiency cutoff, no stacked EMA check, no climax distance check.
        # REASON FOR CHANGE: Prevent entering low-efficiency chop (er20 < 0.25), fighting
        # established 50 EMA trends, or buying exhausted bars > 2.0 ATR from EMA9.
        # SAFE ROLLBACK: Set min_er20=0.0, use_stacked_ema_filter=False, max_climax_ema_dist_atr=99.0
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "min_er20": 0.35,
        "max_climax_ema_dist_atr": 2.0,
        "climax_bar_tr_atr": 1.8,
        "climax_bar_close_pos": 0.65,
        "use_stacked_ema_filter": True,
        # =============================================================================
        # [MODIFIED 2026-11-03]: Minimum Price Filter for Momentum Strategy
        # ORIGINAL INTENT: No minimum price threshold existed, allowing sub-$5 penny stocks (e.g. INO at $1.90-$2.02)
        # to trigger capital-heavy allocations on speculative volume spikes.
        # REASON FOR CHANGE: Enforce a $5.00 minimum price floor to avoid illiquid micro-cap whipsaws and wide spreads.
        # SAFE ROLLBACK: Set "min_price": 0.0 in params to disable price floor.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "min_reward_risk": 1.0,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "min_reward_risk": 1.0,
        "min_price": 5.0,
        # =============================================================================
    }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _debug(self, ctx: StrategyContext, msg: str) -> None:
        if ctx.debug_mode:
            logger.info("momentum", msg)

    def _sym_events(self, symbol: str) -> dict[str, dict]:
        return self._events.setdefault(symbol, {})

    # =============================================================================
    # [MODIFIED 2026-10-14]: L09 - Opposite-Direction Event Expiry
    # ORIGINAL INTENT: Tracked 'long' and 'short' independently; opposing events coexisted.
    # REASON FOR CHANGE: When MACD inflects down, an existing pending long event must be
    # expired/cleared to prevent whipsawing opposite entries within the event window.
    # SAFE ROLLBACK: The original code is removed; rollback via git history.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def _set_event(self, ctx: StrategyContext, symbol: str, direction: str, bar_time) -> None:
        evt = self._sym_events(symbol)
        # L09 FIX: Clear opposing direction event on new inflection
        opposing = "short" if direction == "long" else "long"
        if opposing in evt:
            self._expire_event(ctx, symbol, opposing, bar_time)
        existing = evt.get(direction)
        if existing is None or existing.get("emitted", False):
            evt[direction] = {"origin_time": bar_time, "latest_time": bar_time, "emitted": False}
            self._debug(
                ctx,
                f"[momentum] MACD_EVENT_CREATED sym={symbol} dir={direction} event_ts={bar_time}",
            )
        else:
            # Keep original inflection origin_time to prevent event age reset
            existing["latest_time"] = bar_time
            self._debug(
                ctx,
                f"[momentum] MACD_EVENT_UPDATED sym={symbol} dir={direction} origin_ts={existing.get('origin_time')} latest_ts={bar_time}",
            )
    # =============================================================================

    def _consume_event(self, ctx: StrategyContext, symbol: str, direction: str, candidate_time) -> None:
        evt = self._sym_events(symbol).get(direction, {})
        event_time = evt.get("origin_time")
        self._sym_events(symbol)[direction]["emitted"] = True
        self._debug(
            ctx,
            f"[momentum] MACD_EVENT_CONSUMED sym={symbol} dir={direction} "
            f"event_ts={event_time} candidate_ts={candidate_time}",
        )

    def _expire_event(self, ctx: StrategyContext, symbol: str, direction: str, current_time) -> None:
        evt = self._sym_events(symbol).get(direction, {})
        event_time = evt.get("origin_time")
        del self._sym_events(symbol)[direction]
        self._debug(
            ctx,
            f"[momentum] MACD_EVENT_EXPIRED sym={symbol} dir={direction} "
            f"event_ts={event_time} current_ts={current_time}",
        )

    def _valid_event(
        self,
        ctx: StrategyContext,
        symbol: str,
        direction: str,
        current_bar_idx: int,
        df: pd.DataFrame,
    ) -> bool:
        """Return True if a pending (unconsumed, unexpired) event exists."""
        evt = self._sym_events(symbol).get(direction)
        if evt is None or evt.get("emitted"):
            return False
        event_time = evt.get("origin_time")
        if event_time is None:
            return False
        # Find the bar index of the event
        try:
            event_idx = df.index.get_loc(event_time)
        except KeyError:
            # Event time not in current window; treat as expired
            self._expire_event(ctx, symbol, direction, df.index[current_bar_idx])
            return False
        bars_elapsed = current_bar_idx - event_idx
        import os
        max_bars = int(os.environ.get("MOM_EVENT_WINDOW", self.params.get("event_window_bars", EVENT_WINDOW_BARS)))
        if bars_elapsed > max_bars:
            self._expire_event(ctx, symbol, direction, df.index[current_bar_idx])
            return False
        age = bars_elapsed
        self._debug(
            ctx,
            f"[momentum] MACD_EVENT_CONFIRMED sym={symbol} dir={direction} "
            f"event_ts={event_time} age_bars={age} candidate_ts={df.index[current_bar_idx]}",
        )
        return True

    # ------------------------------------------------------------------
    # Main bar handler
    # ------------------------------------------------------------------

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        p = self.params
        if len(df) < 30:
            return None

        last = df.iloc[-1]
        prev = df.iloc[-2]
        prev2 = df.iloc[-3]

        needed = ("ema9", "ema20", "vwap", "macd_hist", "rsi14", "atr14", "vol_z")
        if any(pd.isna(last.get(c)) for c in needed) or any(
            pd.isna(prev.get(c)) for c in ("ema9", "ema20", "macd_hist")
        ) or pd.isna(prev2.get("macd_hist")):
            return None

        close = float(last["close"])
        atr = float(last["atr14"])
        rsi = float(last["rsi14"])
        vol_z = float(last["vol_z"])
        current_bar_idx = len(df) - 1
        current_time = df.index[-1]

        # ---- EMA cross series (used for exit management and trend direction) ----
        crossed_up_series = (df["ema9"].shift(1) <= df["ema20"].shift(1)) & (df["ema9"] > df["ema20"])
        crossed_down_series = (df["ema9"].shift(1) >= df["ema20"].shift(1)) & (df["ema9"] < df["ema20"])
        crossed_up = bool(crossed_up_series.iloc[-1])
        crossed_down = bool(crossed_down_series.iloc[-1])

        # ---- Exit management for an open momentum position ----
        if ctx.position is not None:
            # Let the PIS manage exits (trailing stops and momentum decay)
            return None

        # ---- Time and Slippage Guards ----
        import os
        from datetime import time as dtime
        from zoneinfo import ZoneInfo
        now_et = ctx.now.astimezone(ZoneInfo("America/New_York"))
        mins_et = now_et.hour * 60 + now_et.minute
        end_time_str = os.environ.get("MOMENTUM_END_TIME", str(p.get("end_time", "12:00")))
        if end_time_str and now_et.time() > dtime.fromisoformat(end_time_str):
            return None

        # =============================================================================
        # [MODIFIED 2026-10-14]: CR-01 - Event tracking and entry gating
        # ORIGINAL INTENT: Track MACD inflection events on bars and gate candidate signals.
        # REASON FOR CHANGE: Event tracking must record inflections properly on bars, while entry
        # admission gates (min_minutes_since_open and max_entries_per_day) apply to entry signals.
        # SAFE ROLLBACK: The original code is removed; rollback via git history.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Evaluated below after inflection event creation to allow event state arming.
        # =============================================================================

        # ---- HTF trend filter ----
        if p.get("htf_trend_filter", False) and (crossed_up or crossed_down):
            df_15 = df.resample("15Min").agg({"close": "last"}).dropna()
            if len(df_15) >= 20:
                ema20_15 = df_15["close"].ewm(span=20, adjust=False).mean()
                ema_15_rising = ema20_15.iloc[-1] > ema20_15.iloc[-2]
                if crossed_up and not ema_15_rising:
                    return None
                if crossed_down and ema_15_rising:
                    return None

        # ---- Structural VWAP filter (VWAP-trap guard, param-gated) ----
        # Don't buy when EMA20 is below session VWAP (bearish structure), don't
        # short above it. In the first 30 minutes the EMA/VWAP relationship is
        # unreliable right after the VWAP reset, so use the gap direction
        # (today's open vs yesterday's close) as the structural bias instead.
        # Ported from sibling-bot evidence: momentum aligned to structure won;
        # counter-structure entries were its biggest bleed.
        structural_uptrend = False
        structural_downtrend = False
        if p.get("use_structural_vwap_filter", True):
            vwap_now = float(last.get("vwap", close)) if pd.notna(last.get("vwap")) else None
            ema20_now = float(last["ema20"]) if pd.notna(last["ema20"]) else None
            if vwap_now is not None and ema20_now is not None and vwap_now > 0.0:
                minutes_from_open = mins_et - (9 * 60 + 30)
                if minutes_from_open > 30:
                    structural_uptrend = ema20_now > vwap_now
                    structural_downtrend = ema20_now < vwap_now
                else:
                    et_zone = ZoneInfo("America/New_York")
                    et_dates = df.index.tz_convert(et_zone).date
                    today_mask = et_dates == et_dates[-1]
                    prev_days = df[et_dates < et_dates[-1]]
                    if today_mask.any() and not prev_days.empty:
                        session_open = float(df.loc[today_mask, "open"].iloc[0])
                        prev_close = float(prev_days["close"].iloc[-1])
                        structural_uptrend = session_open > prev_close
                        structural_downtrend = session_open < prev_close
                    else:
                        structural_uptrend = structural_downtrend = False



        # ---- Mover directional bias ----
        # top_gainer → long bias only; top_loser → short bias only; None → both
        bias = ctx.mover_bias   # "gainer" | "loser" | None
        allow_long  = bias != "loser"   # neutrals + gainers can go long
        allow_short = bias != "gainer"  # neutrals + losers can go short
        if bias is not None:
            self._debug(
                ctx,
                f"[momentum] MOVER_BIAS sym={symbol} bias={bias} "
                f"chg={ctx.mover_change_pct:+.1f}% allow_long={allow_long} allow_short={allow_short}",
            )

        # ---- MACD inflection detection ----
        hist_now = float(last["macd_hist"])
        hist_prev = float(prev["macd_hist"])
        hist_prev2 = float(prev2["macd_hist"])

        macd_inflected_up = hist_now > hist_prev and hist_prev <= hist_prev2
        macd_inflected_down = hist_now < hist_prev and hist_prev >= hist_prev2

        # Create new events (a fresh inflection resets the prior event for that direction)
        if macd_inflected_up:
            self._set_event(ctx, symbol, "long", current_time)
        if macd_inflected_down:
            self._set_event(ctx, symbol, "short", current_time)

        # ---- Volume / ATR guard for signal emission ----
        if atr <= 0 or vol_z < p["vol_z_min"]:
            return None

        # Confidence: hump curve so climax volume does not monotonically inflate confidence
        vol_bonus = 0.05 * min(max(0.0, vol_z), 2.0) - 0.08 * max(0.0, vol_z - 2.5)
        confidence = min(
            0.90,
            max(
                0.50,
                0.55
                + vol_bonus
                + 0.1 * (float(last["er20"]) if pd.notna(last.get("er20")) else 0.0)
                + (0.10 if ctx.mover_bias is not None else 0.0)
            )
        )

        # =============================================================================
        # [MODIFIED 2026-10-14]: CR-01 - Entry admission gates (Opening minutes & 1 trade/day)
        # ORIGINAL INTENT: Gated candidate signal emission without restricting event arming.
        # REASON FOR CHANGE: Enforces min_minutes_since_open (default 10) and one-trade-per-day cap
        # on actual signal emission while allowing events to be logged/tracked across bars.
        # SAFE ROLLBACK: The original code is removed; rollback via git history.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        import os
        minutes_from_open = mins_et - (9 * 60 + 30)
        min_mins_open = int(os.environ.get("MOM_MIN_MINS_OPEN", p.get("min_minutes_since_open", 10)))
        if minutes_from_open < min_mins_open:
            return None

        today_date = now_et.date()
        if p.get("max_entries_per_day", 1) > 0 and (symbol, today_date) in self._traded:
            return None

        # Minimum price floor to prevent penny-stock whipsaws (e.g. INO at $2.02)
        if close < float(p.get("min_price", 5.0)):
            return None
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-14]: CR-01 - Efficiency, Climax & Stacked EMA Intelligence
        # ORIGINAL INTENT: Entered on EMA cross above VWAP without checking er20, distance to EMA9,
        # or broader 50 EMA trend stack.
        # REASON FOR CHANGE: Enforce er20 >= 0.25 (avoid churn), abs(close - ema9) <= 2.0*ATR (prevent climax chase),
        # wide-bar climax rejection, and stacked EMA alignment (no longs into ema9<ema20<ema50).
        # SAFE ROLLBACK: Set min_er20=0.0, use_stacked_ema_filter=False, max_climax_ema_dist_atr=99.0
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if pd.notna(last.get("er20")) and float(last["er20"]) < float(p.get("min_er20", 0.25)):
            return None

        max_climax_ema = float(p.get("max_climax_ema_dist_atr", 2.0))
        if atr > 0 and abs(close - float(last["ema9"])) > (max_climax_ema * atr):
            return None

        bar_range = float(last["high"]) - float(last["low"])
        climax_tr_mult = float(p.get("climax_bar_tr_atr", 1.8))
        climax_close_pos = float(p.get("climax_bar_close_pos", 0.65))
        is_wide_bar = (bar_range / atr) >= climax_tr_mult if atr > 0 else False

        ema50_val = float(last["ema50"]) if ("ema50" in last and pd.notna(last["ema50"])) else None
        if p.get("use_stacked_ema_filter", True) and ema50_val is not None:
            ema9_val = float(last["ema9"])
            ema20_val = float(last["ema20"])
            bearish_stack = ema9_val < ema20_val < ema50_val
            bullish_stack = ema9_val > ema20_val > ema50_val
        else:
            bearish_stack = bullish_stack = False
        # =============================================================================

        # ---- Long candidate ----
        long_climax_reject = (
            is_wide_bar
            and bar_range > 0
            and ((close - float(last["low"])) / bar_range) >= climax_close_pos
        )
        if (
            allow_long
            and not structural_downtrend
            and not bearish_stack
            and not long_climax_reject
            and last["ema9"] > last["ema20"]
            and close > float(last["vwap"])
            and p["rsi_min"] <= rsi <= p["rsi_max"]
            and self._valid_event(ctx, symbol, "long", current_bar_idx, df)
        ):
            # =============================================================================
            # [MODIFIED 2026-10-14]: CR-02 - Invert momentum dynamic-stop tightening
            # ORIGINAL INTENT: Dynamic Stop Tightening: 1.0 * ATR if explosive volume (vol_z > 2.0)
            # REASON FOR CHANGE: Halving stops to 1.0 ATR on the highest-volatility bars caused
            # artificial stop-outs and whipsaws. Invert to widen stop on climax volume (default 2.5 ATR)
            # and give trades room to breathe.
            # SAFE ROLLBACK: The original code is removed; rollback via git history.
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-12]: Enforce Minimum Profit Margin Floor (>= 3.5%) on Momentum Long Target
            # ORIGINAL INTENT: target was round(close + (rr * dynamic_mult * atr), 4), producing sub-1% moves on low ATR.
            # REASON FOR CHANGE: User directive: "make sure we make huge profits with great margins and not small trades,
            #   min profit should be more than 3-4%". Enforce min_profit_pct (default 3.5%) so that the target
            #   requires >= 3.5% price expansion.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # dynamic_mult = float(p.get("climax_stop_mult", 2.5)) if (vol_z > 2.0 and hist_now > hist_prev) else float(p.get("atr_stop_mult", 2.0))
            # stop = round(close - dynamic_mult * atr, 4)
            # rr = float(p.get("reward_risk", 1.8))
            # target = round(close + (rr * dynamic_mult * atr), 4)
            # min_target_atr = float(p.get("min_target_atr", 0.5))
            # risk_dist = abs(close - stop)
            # reward_dist = abs(target - close)
            # min_rr = float(p.get("min_reward_risk", 1.0))
            # if reward_dist < (min_target_atr * atr) or risk_dist <= 0 or (reward_dist / risk_dist) < min_rr:
            #     return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            dynamic_mult = float(p.get("climax_stop_mult", 2.5)) if (vol_z > 2.0 and hist_now > hist_prev) else float(p.get("atr_stop_mult", 2.0))
            stop = round(close - dynamic_mult * atr, 4)
            rr = float(p.get("reward_risk", 2.5))
            min_profit_pct = float(p.get("min_profit_pct", 0.035))
            calc_target = round(close + (rr * dynamic_mult * atr), 4)
            target = max(calc_target, round(close * (1.0 + min_profit_pct), 4))
            min_target_atr = float(p.get("min_target_atr", 0.5))
            risk_dist = abs(close - stop)
            reward_dist = abs(target - close)
            min_rr = float(p.get("min_reward_risk", 1.0))
            if reward_dist < (min_target_atr * atr) or risk_dist <= 0 or (reward_dist / risk_dist) < min_rr:
                return None
            # =============================================================================
            # =============================================================================
            self._consume_event(ctx, symbol, "long", current_time)
            mover_tag = f" [top_gainer +{ctx.mover_change_pct:.1f}%]" if bias == "gainer" else ""
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=confidence,
                strategy=self.name,
                reason=f"EMA9>EMA20 above VWAP, MACD event confirmed, RSI {rsi:.0f}{mover_tag}",
                price=close,
                stop_loss=stop,
                take_profit=target,
            )

        # ---- Short candidate ----
        short_climax_reject = (
            is_wide_bar
            and bar_range > 0
            and ((float(last["high"]) - close) / bar_range) >= climax_close_pos
        )
        if (
            allow_short
            and not structural_uptrend
            and not bullish_stack
            and not short_climax_reject
            and last["ema9"] < last["ema20"]
            and close < float(last["vwap"])
            and (100.0 - p["rsi_max"]) <= rsi <= (100.0 - p["rsi_min"])
            and self._valid_event(ctx, symbol, "short", current_bar_idx, df)
        ):
            # =============================================================================
            # [MODIFIED 2026-10-14]: CR-02 - Invert momentum dynamic-stop tightening
            # ORIGINAL INTENT: Dynamic Stop Tightening: 1.0 * ATR if explosive volume (vol_z > 2.0)
            # REASON FOR CHANGE: Halving stops on climax volume caused artificial stop-outs.
            # Invert to widen stop on climax volume (default 2.5 ATR).
            # SAFE ROLLBACK: The original code is removed; rollback via git history.
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-12]: Enforce Minimum Profit Margin Floor (>= 3.5%) on Momentum Short Target
            # ORIGINAL INTENT: target was round(close - (rr * dynamic_mult * atr), 4), producing sub-1% moves on low ATR.
            # REASON FOR CHANGE: User directive: "make sure we make huge profits with great margins and not small trades,
            #   min profit should be more than 3-4%". Enforce min_profit_pct (default 3.5%) so that the target
            #   requires >= 3.5% price expansion.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # dynamic_mult = float(p.get("climax_stop_mult", 2.5)) if (vol_z > 2.0 and hist_now < hist_prev) else float(p.get("atr_stop_mult", 2.0))
            # stop = round(close + dynamic_mult * atr, 4)
            # rr = float(p.get("reward_risk", 1.8))
            # target = round(close - (rr * dynamic_mult * atr), 4)
            # min_target_atr = float(p.get("min_target_atr", 0.5))
            # risk_dist = abs(stop - close)
            # reward_dist = abs(close - target)
            # min_rr = float(p.get("min_reward_risk", 1.0))
            # if reward_dist < (min_target_atr * atr) or risk_dist <= 0 or (reward_dist / risk_dist) < min_rr:
            #     return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            dynamic_mult = float(p.get("climax_stop_mult", 2.5)) if (vol_z > 2.0 and hist_now < hist_prev) else float(p.get("atr_stop_mult", 2.0))
            stop = round(close + dynamic_mult * atr, 4)
            rr = float(p.get("reward_risk", 2.5))
            min_profit_pct = float(p.get("min_profit_pct", 0.035))
            calc_target = round(close - (rr * dynamic_mult * atr), 4)
            target = min(calc_target, round(close * (1.0 - min_profit_pct), 4))
            min_target_atr = float(p.get("min_target_atr", 0.5))
            risk_dist = abs(stop - close)
            reward_dist = abs(close - target)
            min_rr = float(p.get("min_reward_risk", 1.0))
            if reward_dist < (min_target_atr * atr) or risk_dist <= 0 or (reward_dist / risk_dist) < min_rr:
                return None
            # =============================================================================
            # =============================================================================
            self._consume_event(ctx, symbol, "short", current_time)
            mover_tag = f" [top_loser {ctx.mover_change_pct:.1f}%]" if bias == "loser" else ""
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=confidence,
                strategy=self.name,
                reason=f"EMA9<EMA20 below VWAP, MACD event confirmed, RSI {rsi:.0f}{mover_tag}",
                price=close,
                stop_loss=stop,
                take_profit=target,
            )

        return None
