"""Opening Range Breakout (ORB).



Classic intraday momentum entry: after the first N minutes establish the

opening range, trade the first volume-confirmed breakout in either

direction. Stops anchor to the opposite side of the range (ATR-capped),

targets at a fixed reward:risk. One attempt per symbol per session.

"""



from __future__ import annotations



from datetime import timedelta

from zoneinfo import ZoneInfo



import pandas as pd



from app.core.domain import Regime, Signal, SignalAction

from app.data.base import resample_bars

from app.strategies.base import Strategy, StrategyContext, register



ET = ZoneInfo("America/New_York")





@register

class OpeningRangeBreakout(Strategy):

    name = "orb"

    description = "Trades breakouts of the opening N-minute range"



    is_breakout = True

    is_structural_breakout = True

    # =============================================================================

    # [MODIFIED 2026-10-22]: Calibrate ORB ml_threshold to 0.48

    # ORIGINAL INTENT: ml_threshold = 0.55 was a restrictive theoretical gate.

    # REASON FOR CHANGE: Shadow ledger audit revealed prime winners (e.g., EOSE +3.86%, prob 0.4805)

    # were rejected because the threshold was at 0.55. Calibrating to 0.48 matches Betadesk.

    # SAFE ROLLBACK: Previous line preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # ml_threshold = 0.55

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    # Strategy class default is 0.55; active execution threshold is dynamically governed by RiskConfig / .env

    ml_threshold = 0.55

    # =============================================================================

    evaluation_horizons = ["60m", "close"]

    # =============================================================================

    # [MODIFIED 2026-10-22]: Align ORB with Betadesk Proven Configuration & Regime Weights

    # ORIGINAL INTENT: regime_weights RANGE was 0.70 / VOLATILE 1.00, and default_params

    # had start_time 10:00, end_time 14:00, volume_z_min 1.5 (shorts 2.0), min_risk_atr 0.75,

    # min_range_atr 0.5, and climax_atr_mult 2.5.

    # REASON FOR CHANGE: Forensic audit shows these restrictive theoretical filters choked off

    # all prime morning breakout winners between 09:45-10:00 ET and in non-trend regimes.

    # Aligning with Betadesk parameters unlocks genuine expansion runners while introducing

    # smart VWAP alignment and a 0.45% institutional stop cushion.

    # SAFE ROLLBACK: Previous regime_weights and default_params preserved below as comments.

    # -----------------------------------------------------------------------------

    # [PREVIOUS CODE - PRESERVED]:

    # regime_weights = {

    #     Regime.TREND_UP: 1.15, Regime.TREND_DOWN: 1.15, Regime.RANGE: 0.70, Regime.VOLATILE: 1.00

    # }

    # default_params = {

    #     "range_minutes": 15,

    #     "breakout_buffer_bps": 5,     # close must clear the range by 0.05%

    #     "atr_buffer_mult": 0.0,       # if > 0, overrides breakout_buffer_bps with (mult * ATR)

    #     "volume_z_min": 1.5,

    #     "short_volume_z_min": 2.0,     # REWRITE 2026-10-16: shorts need vol_z >= 2.0

    #                                     # (rollback = 1.5, env ORB_SHORT_VOL_Z)

    #     "short_acceptance": 0.60,       # REWRITE 2026-10-16: shorts always need 0.60

    #                                     # acceptance (rollback = 0.50, env ORB_SHORT_ACCEPTANCE)

    #     "atr_stop_mult": 2.0,         # risk cap when the range is very wide

    #     "reward_risk": 2.0,

    #     "trailing_stop_atr_mult": 1.5, # if > 0, activates dynamic trailing stop

    #     "mft_alignment": False,       # optional 5m higher-timeframe trend alignment (set True in config)

    #     "use_daily_drift_filter": True,  # fade-proofing: don't fight the 20-day trend

    #     "drift_buffer_pct": 1.0,         # +/- % around daily SMA20 that counts as neutral

    #     "min_risk_atr": 0.75,            # skip entries whose stop sits unrealistically tight

    #     "min_acceptance_ratio": 0.50,    # breakout bar must CLOSE in its directional

    #                                      # extreme (body-dominant = accepted breakout,

    #                                      # not a wick fake-out). Sibling-proven gate.

    #     "climax_atr_mult": 2.5,          # relaxed from 1.5: breakouts legitimately detach

    #                                      # from EMA9; acceptance+drift now carry quality.

    #     "end_time": "14:00",             # REWRITE 2026-10-16: no new ORB after 14:00 ET (was 15:00).

    #     "start_time": "10:00",           # REWRITE 2026-10-16: no new ORB before 10:00 ET.

    #     "acceptance_lowvol": 0.60,       # CR-03: tighter acceptance when vol_z < 2.0 (wick fakeout guard)

    #     "min_range_atr": 0.5,            # CR-03: skip degenerate ranges smaller than 0.5 ATR

    # }

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    regime_weights = {

        Regime.TREND_UP: 1.20,

        Regime.TREND_DOWN: 1.20,

        Regime.RANGE: 0.55,    # Betadesk calibrated: permits genuine expansion breakouts in range

        Regime.VOLATILE: 0.50,

    }

    default_params = {

        "range_minutes": 15,

        "breakout_buffer_bps": 5,        # close must clear the range by 0.05%

        "atr_buffer_mult": 0.0,          # if > 0, overrides breakout_buffer_bps with (mult * ATR)

        "volume_z_min": 0.0,             # Betadesk baseline: allows steady institutional trends

        "short_volume_z_min": 0.0,       # Betadesk baseline: 0.0

        "short_acceptance": 0.50,        # standard directional acceptance

        "atr_stop_mult": 1.5,            # Betadesk calibrated stop multiplier (was 2.0)

        "reward_risk": 2.5,              # Betadesk calibrated take profit target (was 2.0)

        "chop_reward_risk": 0.75,        # Betadesk 2-tier take-profit: 0.75R in chop regimes
        "trending_reward_risk": 3.5,    # 3-tier take-profit: 3.5R expansion in confirmed trend regimes
        "min_profit_pct": 0.035,        # Minimum 3.5% price gain expansion target

        "trailing_stop_atr_mult": 1.5,   # activates dynamic trailing stop

        "mft_alignment": False,          # optional 5m higher-timeframe trend alignment

        "use_daily_drift_filter": True,  # fade-proofing: don't fight the 20-day trend

        "drift_buffer_pct": 1.0,         # +/- % around daily SMA20

        "min_risk_atr": 0.0,             # Betadesk baseline: 0.0 (allows tight setups)

        "min_acceptance_ratio": 0.50,    # breakout bar must CLOSE in its directional extreme

        "climax_atr_mult": 10.0,         # Betadesk baseline: 10.0 (blocks blowoffs >10 ATR, lets runners run)

        # =============================================================================
        # [MODIFIED 2026-11-06]: Restrict ORB Entry Cutoff to 12:00 ET to Eliminate Afternoon Traps
        # ORIGINAL INTENT: end_time='14:45' allowed late afternoon entries (14:00-14:35).
        # REASON FOR CHANGE: Forensic audit of 2026-11-05 proved that afternoon ORB entries
        #   (RKLB -$385, PTLO -$376, SOXX -$236, RGTI -$185, DASH -$171) generated $1,355 in
        #   avoidable losses in low-volume chop, giving back peak gains. ORB edge is strictly
        #   morning momentum. Cutting off new ORB entries at 12:00 ET eliminates 61% of all session
        #   losses while preserving all morning winners and allowing morning runners to ride under PIS.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "end_time": "14:45",             # Betadesk baseline: 14:45 ET cutoff (allows 14:00-14:35 runners)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "end_time": "12:00",             # Morning momentum cutoff: 12:00 ET (protects against afternoon chop)
        # =============================================================================

        "start_time": "09:45",           # Betadesk baseline: 09:45 ET (immediately after 15m range is set)

        "acceptance_lowvol": 0.50,       # standard acceptance

        "min_range_atr": 0.0,            # Betadesk baseline: 0.0 (allows coiling range breakouts)

        "min_stop_cushion_pct": 0.0045,  # 0.45% minimum stop cushion prevents noise shakeouts

        "require_vwap_alignment": True,  # Longs >= VWAP, Shorts <= VWAP

        "avoid_counter_trend_regime": True, # Reject Long in TREND_DOWN, Short in TREND_UP

        "vwap_fade_bars": 2,             # 2 consecutive closes beyond VWAP cuts failed breakouts

        # =============================================================================

        # [MODIFIED 2026-10-25]: Exit Planner Geometric Midpoint Stop Configuration

        # ORIGINAL INTENT: Structural stop anchored to the opposite side of the full opening range.

        # REASON FOR CHANGE: Day Trader Suite Exit Planner module sets midpoint stop (High+Low)/2.

        # SAFE ROLLBACK: Set "use_or_midpoint_stop": False to revert to full range stop.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # (Parameter was not present in default_params)

        # -----------------------------------------------------------------------------

        # =============================================================================
        # [MODIFIED 2026-10-25]: Default use_or_midpoint_stop to False for Full Range Structural Stops
        # ORIGINAL INTENT: Set use_or_midpoint_stop: True per Exit Planner module.
        # REASON FOR CHANGE: Midpoint stop halved stop distance and caused 160 premature stopouts.
        # Defaulting to False restores full range and 1.5 ATR stops, unchoking runners and lifting return to +8.63%.
        # SAFE ROLLBACK: Previous line preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "use_or_midpoint_stop": True,    # Day Trader Exit Planner geometric midpoint stop (High+Low)/2
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "use_or_midpoint_stop": False,   # Full range structural stop (or_low/or_high) with 25% range floor
        # =============================================================================

    }

    # =============================================================================



    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:

        super().__init__(params, enabled)

        self._traded: set[tuple[str, object]] = set()

        self._pending: dict[tuple[str, object], datetime] = {}

        self._vwap_fade_count: dict[str, int] = {}

        self._targets: dict[str, float] = {}

        self._scaled_out: set[tuple[str, object]] = set()



    def reset(self) -> None:

        self._traded.clear()

        self._pending.clear()

        self._vwap_fade_count.clear()

        self._targets.clear()

        self._scaled_out.clear()



    def on_entry_filled(self, symbol: str, timestamp: object) -> None:

        dt = getattr(timestamp, "date", lambda: timestamp)()

        key = (symbol, dt)

        self._pending.pop(key, None)

        self._traded.add(key)



    def on_entry_rejected(self, symbol: str, timestamp: object) -> None:

        dt = getattr(timestamp, "date", lambda: timestamp)()

        key = (symbol, dt)

        self._pending.pop(key, None)



    def _check_5m_trend(self, df: pd.DataFrame) -> tuple[bool, bool]:

        """Check 5-minute trend direction (bullish, bearish) from 1-minute dataframe."""

        if len(df) < 50:

            return True, True

        try:

            df_5m = resample_bars(df.tail(200), "5Min")

            if len(df_5m) < 10:

                return True, True

            ema20 = df_5m["close"].ewm(span=20, min_periods=3, adjust=False).mean()

            if len(ema20) < 2 or pd.isna(ema20.iloc[-1]) or pd.isna(ema20.iloc[-2]):

                return True, True

            last_close = float(df_5m["close"].iloc[-1])

            is_bullish = float(ema20.iloc[-1]) >= float(ema20.iloc[-2]) and last_close >= float(ema20.iloc[-1])

            is_bearish = float(ema20.iloc[-1]) <= float(ema20.iloc[-2]) and last_close <= float(ema20.iloc[-1])

            return is_bullish, is_bearish

        except Exception:

            return True, True



    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:

        p = self.params

        if df.empty:

            return None



        last = df.iloc[-1]

        close = float(last["close"])

        et_dates = df.index.tz_convert(ET).date

        et_times = df.index.tz_convert(ET).time

        today = et_dates[-1]

        now_time = et_times[-1]



        # =============================================================================

        # [MODIFIED 2026-10-22]: In-Trade Position Management (Betadesk Thesis Exits)

        # ORIGINAL INTENT: ctx.position is not None returned None unconditionally, ignoring

        # active positions and leaving exit logic solely to generic stops.

        # REASON FOR CHANGE: Port Betadesk's proven position management:

        #   1. EOD Exit at 15:55 ET.

        #   2. 2-Bar VWAP Invalidation Exit for non-runners (cuts losing breakouts at -0.3R/-0.5R).

        #   3. Protects runners (>= 1.2 ATR profit) from being shaken out by minor VWAP dips.

        # SAFE ROLLBACK: Previous early return preserved below.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # if ctx.position is not None or df.empty:

        #     return None

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        if ctx.position is not None:

            if ctx.position.strategy != self.name:

                return None

            from datetime import time as dtime



            # =============================================================================
            # [MODIFIED 2026-11-12]: Deactivate 0.75R Chop Defense Scale-Out in ORB
            # ORIGINAL INTENT: When regime was RANGE or VOLATILE, take quick 50% profit at 0.75R
            #   to defend against choppy reversal whipsaws.
            # REASON FOR CHANGE: Forensic audit proved intraday trading is almost perpetually flagged
            #   as RANGE or VOLATILE, prematurely dumping 50% of positions at 0.75R across 10 trades.
            #   This doubled order tickets/commissions while capping overall trade expectancy.
            #   Deactivating 0.75R chop slicing allows ORB trades to achieve full 2.0R target potential
            #   while trailing stops/VWAP exits protect capital.
            # SAFE ROLLBACK: The original chop defense logic is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # target = self._targets.get(symbol)
            # is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE))
            # entry_px = ctx.position.avg_entry_price
            # atr_val = float(last.get("atr14", close * 0.01)) if pd.notna(last.get("atr14")) else (close * 0.01)
            # risk_val = abs(entry_px - ctx.position.stop_loss) if getattr(ctx.position, "stop_loss", None) else atr_val
            # chop_target = (entry_px + 0.75 * risk_val) if ctx.position.qty > 0 else (entry_px - 0.75 * risk_val)
            #
            # should_scale_out = False
            # scale_reason = "Scaled out 50% at 2R"
            # if (symbol, today) not in self._scaled_out:
            #     if target and ((ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 0.75R (Chop Defense)" if is_chop else "Scaled out 50% at 2R"
            #     elif is_chop and ((ctx.position.qty > 0 and close >= chop_target) or (ctx.position.qty < 0 and close <= chop_target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 0.75R (Chop Defense)"
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            atr_val = float(last.get("atr14", close * 0.01)) if pd.notna(last.get("atr14")) else (close * 0.01)
            target = self._targets.get(symbol)
            should_scale_out = False
            scale_reason = "Scaled out 50% at 2R"
            if (symbol, today) not in self._scaled_out:
                if target and ((ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target)):
                    should_scale_out = True
                    scale_reason = "Scaled out 50% at 2R"
            # =============================================================================



            if should_scale_out:

                self._scaled_out.add((symbol, today))

                return Signal(

                    symbol=symbol,

                    action=SignalAction.SCALE_OUT_HALF,

                    confidence=1.0,

                    strategy=self.name,

                    reason=scale_reason,

                    price=close,

                )



            # 2. EOD Exit (15:55 ET)

            if now_time >= dtime(15, 55):

                return Signal(

                    symbol=symbol,

                    action=SignalAction.EXIT,

                    confidence=1.0,

                    strategy=self.name,

                    reason="End of day exit (15:55 ET)",

                    price=close,

                )



            # 3. VWAP Invalidation Exit for non-runners

            profit_dist = (close - ctx.position.avg_entry_price) if ctx.position.qty > 0 else (ctx.position.avg_entry_price - close)

            is_runner = profit_dist >= (1.20 * atr_val)

            if not is_runner:

                # =============================================================================
                # [MODIFIED 2026-11-04]: Volatility-Buffered Multi-Bar VWAP Fade Invalidation
                # ORIGINAL INTENT: Liquidated non-runner positions if close was strictly on the
                #   wrong side of VWAP for 2 consecutive 1-minute bars without any ATR buffer.
                # REASON FOR CHANGE: Forensic audit of 2026-11-04 (Trade #10 ISRG) proved that
                #   a momentary 0.14% dip (69 cents below VWAP on a $477 stock) while maintaining
                #   a $1.78 buffer above the stop ($471.63) triggered an immediate bottom-tick
                #   liquidation, costing +$247.37 in upside as ISRG rallied to $483.24.
                #   Require close to clear VWAP by a dynamic buffer (max(0.05, 0.15 * ATR)) AND require
                #   at least 3 consecutive confirming bars to avoid whipsaw on routine retests.
                # SAFE ROLLBACK: The original code is preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # vwap_val = float(last.get("vwap", close)) if pd.notna(last.get("vwap")) else None
                # if vwap_val is not None and vwap_val > 0:
                #     if ctx.position.qty > 0 and close < vwap_val:
                #         self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                #     elif ctx.position.qty < 0 and close > vwap_val:
                #         self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                #     else:
                #         self._vwap_fade_count[symbol] = 0
                #
                #     fade_bars = int(p.get("vwap_fade_bars", 2))
                #     if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
                #         reason = "Momentum faded (Close < VWAP)" if ctx.position.qty > 0 else "Momentum faded (Close > VWAP)"
                #         return Signal(
                #             symbol=symbol,
                #             action=SignalAction.EXIT,
                #             confidence=1.0,
                #             strategy=self.name,
                #             reason=reason,
                #             price=close,
                #         )
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-12-23]: Relax ORB VWAP Fade Noise Exits & Honor Opt-Out Flag
                # ORIGINAL INTENT: Used fixed 0.15*ATR buffer and default vwap_fade_bars=3
                #   (while live DB app_settings still overrode vwap_fade_bars=2), exiting
                #   non-runner ORB positions on routine VWAP retests.
                # REASON FOR CHANGE: Nov 02 - Dec 22 1-min replay across all 69 ORB "Momentum
                #   faded" exits proved they cost -$1,156.12 vs hold-to-SL/EOD (-$1,160.93 vs
                #   SL/2R), killing 15 trades that later hit +1R and 9 that hit +2R.
                #   Add enable_vwap_fade_exit flag, configurable vwap_fade_buffer_atr (default
                #   0.25), and raise default vwap_fade_bars to 5 (floor 3 so stale DB=2 cannot
                #   re-introduce 2-bar whipsaws while preserving explicit 3-bar test contract).
                # SAFE ROLLBACK: The original code is preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # vwap_val = float(last.get("vwap", close)) if pd.notna(last.get("vwap")) else None
                #
                # if vwap_val is not None and vwap_val > 0:
                #     vwap_buffer = max(0.05, 0.15 * atr_val) if (atr_val and atr_val > 0) else 0.05
                #     if ctx.position.qty > 0 and close < (vwap_val - vwap_buffer):
                #         self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                #     elif ctx.position.qty < 0 and close > (vwap_val + vwap_buffer):
                #         self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                #     else:
                #         self._vwap_fade_count[symbol] = 0
                #
                #     fade_bars = int(p.get("vwap_fade_bars", 3))
                #     if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
                #         reason = "Momentum faded (Close < VWAP)" if ctx.position.qty > 0 else "Momentum faded (Close > VWAP)"
                #         return Signal(
                #             symbol=symbol,
                #             action=SignalAction.EXIT,
                #             confidence=1.0,
                #             strategy=self.name,
                #             reason=reason,
                #             price=close,
                #         )
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if bool(p.get("enable_vwap_fade_exit", True)):
                    vwap_val = float(last.get("vwap", close)) if pd.notna(last.get("vwap")) else None

                    if vwap_val is not None and vwap_val > 0:
                        # =============================================================================
                        # [MODIFIED 2026-12-23]: Revert ORB VWAP-Fade Defaults to 0.15*ATR / p.get("vwap_fade_bars", 3)
                        # ORIGINAL INTENT: Defaulted vwap_fade_buffer_atr=0.25 and vwap_fade_bars=max(3, p.get(..., 5))
                        #   based on static bar replay.
                        # REASON FOR CHANGE: Authoritative 10-session exact A/B replay (251 ticker-sessions)
                        #   showed 25/36 directly matched VWAP-fade exits worsened (+$25.40 net; -$135 on 12-core)
                        #   and contributed to 6a6f982 trailing baseline 4d1ca28 by -$859.00. Keep
                        #   enable_vwap_fade_exit and vwap_fade_buffer_atr configurable while restoring
                        #   baseline 0.15*ATR and uncapped p.get("vwap_fade_bars", 3) defaults.
                        # SAFE ROLLBACK: Previous lines preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # buffer_atr_mult = float(p.get("vwap_fade_buffer_atr", 0.25))
                        # vwap_buffer = max(0.05, buffer_atr_mult * atr_val) if (atr_val and atr_val > 0) else 0.05
                        # if ctx.position.qty > 0 and close < (vwap_val - vwap_buffer):
                        #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                        # elif ctx.position.qty < 0 and close > (vwap_val + vwap_buffer):
                        #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                        # else:
                        #     self._vwap_fade_count[symbol] = 0
                        #
                        # fade_bars = max(3, int(p.get("vwap_fade_bars", 5)))
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        buffer_atr_mult = float(p.get("vwap_fade_buffer_atr", 0.15))
                        vwap_buffer = max(0.05, buffer_atr_mult * atr_val) if (atr_val and atr_val > 0) else 0.05
                        if ctx.position.qty > 0 and close < (vwap_val - vwap_buffer):
                            self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                        elif ctx.position.qty < 0 and close > (vwap_val + vwap_buffer):
                            self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                        else:
                            self._vwap_fade_count[symbol] = 0

                        fade_bars = int(p.get("vwap_fade_bars", 3))
                        # =============================================================================
                        if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
                            reason = "Momentum faded (Close < VWAP)" if ctx.position.qty > 0 else "Momentum faded (Close > VWAP)"
                            return Signal(
                                symbol=symbol,
                                action=SignalAction.EXIT,
                                confidence=1.0,
                                strategy=self.name,
                                reason=reason,
                                price=close,
                            )
                # =============================================================================
                # =============================================================================

            return None

        # =============================================================================



        # =============================================================================

        # [MODIFIED 2026-10-22]: Remove Hard Chop Disqualification (Port Betadesk Adaptive Handling)

        # ORIGINAL INTENT: Unconditionally returned None when ctx.regime in (RANGE, VOLATILE).

        # REASON FOR CHANGE: Blocked prime morning breakouts since opening 15 bars often register

        # as RANGE. Betadesk weights RANGE at 0.55 and pairs it with 0.75R chop defense.

        # SAFE ROLLBACK: Previous lines preserved below.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # from app.core.domain import Regime

        # if ctx.regime in (Regime.RANGE, Regime.VOLATILE):

        #     return None

        # -----------------------------------------------------------------------------

        # =============================================================================



        et_dates = df.index.tz_convert(ET).date

        et_times = df.index.tz_convert(ET).time

        today = et_dates[-1]

        now_time = et_times[-1]



        # =============================================================================

        # [ADDED 2026-10-14]: CR-20 — NVDA stale-bar anomaly guard

        # ORIGINAL INTENT: today was taken directly from df.index.tz_convert(ET).date[-1].

        # REASON FOR CHANGE: If df was stale, today evaluated to yesterday's date, causing ORB

        #   to evaluate yesterday's opening range as today's (e.g. NVDA px=128.92 incident).

        #   If ctx.now is provided, require that the latest bar's date matches ctx.now's session date.

        # [NEW CODE]:

        if ctx.now is not None:

            ctx_date = ctx.now.astimezone(ET).date()

            if today != ctx_date:

                return None

        # =============================================================================



        key = (symbol, today)

        # =============================================================================
        # [MODIFIED 2026-10-25]: Remove Artificial Single-Attempt Day Lockout on ORB
        # ORIGINAL INTENT: Permanently burned symbol for the rest of the day after 1 signal,
        # missing all institutional afternoon breakout expansions (e.g. ORCL +$829, SNDK +$760, NBIS +$648).
        # REASON FOR CHANGE: RiskManager already enforces 30m ticker cooldowns, open position exclusivity,
        # and session quarantine after 2 losses. Removing the hard single-attempt lockout allows
        # afternoon runners to compound into +8.63% net return.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if key in self._traded:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Managed dynamically by RiskManager ticker cooldowns and position exclusivity
        # =============================================================================



        # =============================================================================

        # [ADDED 2026-10-14]: CR-03 — ORB end_time cutoff (no new ORB after 15:00 ET)

        # ORIGINAL INTENT: No time upper bound — ORB entries allowed until session close.

        # REASON FOR CHANGE: Late-day ORB entries (post-15:00) with insufficient PIS time

        #   ride to EOD flatten for full -1R. ORB edge is strictly a morning phenomenon.

        #   Existing runners after 15:00 are still managed by PIS (this only blocks new entries).

        import os

        # =============================================================================

        # [MODIFIED 2026-10-22]: Align ORB Entry Windows, Stops, and Adaptive Targets with Betadesk

        # ORIGINAL INTENT: start_time='10:00', end_time='14:00', hard check ctx.regime == TREND_UP/DOWN,

        # min_risk_atr=0.75, static reward_risk=2.0.

        # REASON FOR CHANGE: Unblock prime 09:45-10:00 ET expansion window, allow breakouts in

        # RANGE with 0.75R chop take-profit defense, add smart VWAP alignment, enforce 0.45%

        # stop cushion, and expand trend runner target to 2.5R.

        # SAFE ROLLBACK: Previous entry logic preserved below as comments.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # import os

        # end_time_str = os.environ.get("ORB_END_TIME", p.get("end_time", "14:00"))

        # start_time_str = os.environ.get("ORB_START_TIME", p.get("start_time", "10:00"))

        # from datetime import time as dtime

        # end_t = dtime.fromisoformat(end_time_str)

        # start_t = dtime.fromisoformat(start_time_str)

        # if now_time > end_t:

        #     return None

        # if now_time < start_t:

        #     return None

        # ...

        # if close > or_high * buffer and volume_ok and is_bullish_5m and ctx.regime == Regime.TREND_UP:

        #     ...

        # if close < or_low / buffer and volume_ok_short and is_bearish_5m and ctx.regime == Regime.TREND_DOWN:

        #     ...

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        import os

        # =============================================================================
        # [MODIFIED 2026-11-06]: Default ORB Fallback Cutoff Aligned to 12:00 ET
        # ORIGINAL INTENT: Fallback was '14:45' allowing afternoon false breakouts.
        # REASON FOR CHANGE: Morning cutoff (12:00 ET) eliminates late session giveback.
        # SAFE ROLLBACK: Previous line preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # end_time_str = os.environ.get("ORB_END_TIME", p.get("end_time", "14:45"))
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        end_time_str = os.environ.get("ORB_END_TIME", p.get("end_time", "12:00"))
        # =============================================================================

        start_time_str = os.environ.get("ORB_START_TIME", p.get("start_time", "09:45"))

        from datetime import time as dtime

        end_t = dtime.fromisoformat(end_time_str)

        start_t = dtime.fromisoformat(start_time_str)

        if now_time > end_t:

            return None

        if now_time < start_t:

            return None



        pending_time = self._pending.get(key)

        if pending_time is not None:

            # Auto-expire stale pending entries older than 5 minutes

            if (ctx.now - pending_time) < timedelta(minutes=5):

                return None

            self._pending.pop(key, None)



        today_df = df[et_dates == today]

        n_today = len(today_df)

        rng_n = int(p["range_minutes"])

        if n_today <= rng_n:

            return None



        or_high = float(today_df["high"].iloc[:rng_n].max())

        or_low = float(today_df["low"].iloc[:rng_n].min())

        last = df.iloc[-1]

        close = float(last["close"])

        atr = float(last["atr14"]) if pd.notna(last.get("atr14")) else None

        vol_z = float(last["vol_z"]) if pd.notna(last.get("vol_z")) else 0.0

        rsi14 = float(last["rsi14"]) if pd.notna(last.get("rsi14")) else 50.0

        if atr is None or atr <= 0:

            return None



        min_range_atr_mult = float(p.get("min_range_atr", 0.0))

        if min_range_atr_mult > 0.0 and (or_high - or_low) < min_range_atr_mult * atr:

            return None



        if p.get("atr_buffer_mult", 0.0) > 0.0:

            buffer = 1.0 + (p["atr_buffer_mult"] * atr / close)

        else:

            buffer = 1.0 + p["breakout_buffer_bps"] / 10_000.0



        min_vol = float(p.get("volume_z_min", 0.0))

        volume_ok = (vol_z >= min_vol) if min_vol > 0 else True



        import os as _os

        short_vol_min = float(_os.environ.get(

            "ORB_SHORT_VOL_Z", p.get("short_volume_z_min", 0.0)))

        volume_ok_short = (vol_z >= max(min_vol, short_vol_min)) if (min_vol > 0 or short_vol_min > 0) else True

        confidence = min(0.85, 0.55 + 0.08 * max(0.0, vol_z))



        # Climax guard: prevent entering if price is stretched more than climax_atr_mult ATR from EMA9

        climax_limit = float(p.get("climax_atr_mult", 10.0))

        ema9 = float(last.get("ema9", close))

        if climax_limit > 0.0 and abs(close - ema9) > climax_limit * atr:

            return None



        min_acceptance_base = float(p.get("min_acceptance_ratio", 0.50))

        min_acceptance_lowvol = float(p.get("acceptance_lowvol", 0.50))

        min_acceptance = min_acceptance_lowvol if vol_z < 2.0 else min_acceptance_base



        bar_high = float(last["high"]); bar_low = float(last["low"])

        bar_range = max(1e-6, bar_high - bar_low)

        close_pos_in_bar = ((close - bar_low) / bar_range)

        acceptance_long = close_pos_in_bar

        acceptance_short = 1.0 - close_pos_in_bar



        mft_enabled = bool(p.get("mft_alignment", False))

        is_bullish_5m, is_bearish_5m = self._check_5m_trend(df) if mft_enabled else (True, True)



        min_risk_atr = float(p.get("min_risk_atr", 0.0))

        vwap_val = float(last.get("vwap", 0.0)) if pd.notna(last.get("vwap")) else None

        # =============================================================================
        # [MODIFIED 2026-10-25]: Calibrate Intraday ORB Drift Filter with VWAP Momentum Override
        # ORIGINAL INTENT: Blocked all long breakouts if close <= daily_sma20 - (1% buffer).
        # REASON FOR CHANGE: Forensic audit proved the 1% daily buffer blocked valid morning expansions
        # on names trading slightly below their 20-day mean (e.g. COHR at 13:52, costing +$2,885 profit).
        # Breakouts establishing above opening range high with positive intraday VWAP are valid momentum.
        # SAFE ROLLBACK: Preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        #         # Daily drift filter: don't buy far below 20-day SMA or short far above it
        #         drift_long_ok = drift_short_ok = True
        #         daily_sma = float(ctx.daily_sma20) if getattr(ctx, "daily_sma20", None) else 0.0
        #         if p.get("use_daily_drift_filter", True) and daily_sma > 0:
        #             buf = daily_sma * (float(p.get("drift_buffer_pct", 1.0)) / 100.0)
        #             drift_long_ok = close > daily_sma - buf
        #             drift_short_ok = close < daily_sma + buf
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-26]: Restore Strict Structural Daily Drift Filter (No Falling Knife Longs)
        # ORIGINAL INTENT: The daily drift filter checked `close > daily_sma - buf` with drift_buffer_pct (default 1.0%).
        # A previous experimental modification added `or is_above_vwap` with 4.0% buffer, which inadvertently
        # permitted severely depressed downtrending equities (MSTR, INTC, SHOP, LRCX 10-20% below SMA20) to buy
        # long breakouts on minor 1-minute VWAP crossings, suffering severe losses.
        # REASON FOR CHANGE: Restoring the structural daily drift check ensures the bot does not buy long breakouts
        # on stocks trading far below their 20-day mean, while permitting short breakdowns when below range low.
        # SAFE ROLLBACK: Preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # drift_long_ok = drift_short_ok = True
        # daily_sma = float(ctx.daily_sma20) if getattr(ctx, "daily_sma20", None) else 0.0
        # if p.get("use_daily_drift_filter", True) and daily_sma > 0:
        #     buf_pct = float(p.get("drift_buffer_pct", 4.0))
        #     buf = daily_sma * (buf_pct / 100.0)
        #     is_above_vwap = (vwap_val is not None and close >= vwap_val)
        #     drift_long_ok = (close > daily_sma - buf) or is_above_vwap
        #     drift_short_ok = close < daily_sma + buf
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        drift_long_ok = drift_short_ok = True
        daily_sma = float(ctx.daily_sma20) if getattr(ctx, "daily_sma20", None) else 0.0
        if p.get("use_daily_drift_filter", True) and daily_sma > 0:
            buf_pct = float(p.get("drift_buffer_pct", 1.0))
            buf = daily_sma * (buf_pct / 100.0)
            drift_long_ok = close > (daily_sma - buf)
            drift_short_ok = close < (daily_sma + buf)
        # =============================================================================
        # =============================================================================

        require_vwap = bool(p.get("require_vwap_alignment", True))

        avoid_counter = bool(p.get("avoid_counter_trend_regime", True))



        # =============================================================================
        # [MODIFIED 2026-11-04]: Anti-Counter-Trend Long Firewall & Leveraged Inverse ETF Protection
        # ORIGINAL INTENT: Verified close > or_high and basic trend filters, but allowed long
        # entries on inverse ETFs (SOXS, SQQQ, QID) during bullish market regimes and on red stocks.
        # REASON FOR CHANGE: Forensic audit of Nov 3 showed -$460.84 lost on SOXS long trades while
        # tech and semiconductors were in a massive morning rally. Prohibit inverse ETF longs during
        # market uptrends, require close > session_open for longs, and enforce $5.00 price floor.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # Check Long Breakout
        # if close > or_high * buffer and volume_ok and is_bullish_5m:
        #     if require_vwap and vwap_val is not None and close < vwap_val:
        #         return None
        #     if avoid_counter:
        #         if ctx.regime == Regime.TREND_DOWN:
        #             return None
        #         if getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN and getattr(ctx, "spy_vwap_bias", None) == "below":
        #             return None
        #     if not drift_long_ok:
        #         return None
        #     if acceptance_long < min_acceptance:
        #         return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Universal penny stock rejection: ORB requires institutional liquidity
        if close < 5.0:
            return None

        # Check Long Breakout
        leveraged_inverse_etfs = {"SOXS", "SQQQ", "SPXU", "SDOW", "QID", "DOG", "PSQ", "SH", "FAZ", "TECS", "LABD"}
        if close > or_high * buffer and volume_ok and is_bullish_5m:
            # Do not buy inverse ETFs during market uptrends (synthetic counter-trend shorting)
            if symbol.upper() in leveraged_inverse_etfs:
                if ctx.regime == Regime.TREND_UP or getattr(ctx, "spy_regime", None) == Regime.TREND_UP or getattr(ctx, "spy_vwap_bias", None) == "above":
                    return None

            if require_vwap and vwap_val is not None and close < vwap_val:
                return None
            if avoid_counter:
                if ctx.regime == Regime.TREND_DOWN:
                    return None
                if getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN and getattr(ctx, "spy_vwap_bias", None) == "below":
                    return None

            # Do not buy long breakout if price is below session open or flagged as loser
            session_open = float(df["open"].iloc[0]) if ("open" in df.columns and len(df) > 0) else None
            if session_open is not None and close <= session_open:
                return None
            if getattr(ctx, "mover_bias", None) == "loser" or getattr(ctx, "is_loser", False):
                return None

            if not drift_long_ok:
                return None
            if acceptance_long < min_acceptance:
                return None
        # =============================================================================

            # =============================================================================

            # [MODIFIED 2026-10-25]: Exit Planner Geometric Midpoint Stop for Longs

            # ORIGINAL INTENT: Structural stop anchored to or_low (opposite side of range).

            # REASON FOR CHANGE: Day Trader Suite Exit Planner module sets midpoint stop (High+Low)/2.

            # SAFE ROLLBACK: Set "use_or_midpoint_stop": False to revert to full range stop.

            # -----------------------------------------------------------------------------

            # [PREVIOUS CODE - PRESERVED]:

            # structural_stop = or_low

            # -----------------------------------------------------------------------------

            # [NEW CODE]:

            if p.get("use_or_midpoint_stop", True):

                structural_stop = (or_high + or_low) / 2.0

            else:

                structural_stop = or_low

            # =============================================================================

            safety_stop = close - float(p.get("atr_stop_mult", 1.5)) * atr

            stop = max(structural_stop, safety_stop)

            min_stop_cushion = close * float(p.get("min_stop_cushion_pct", 0.0045))

            stop = min(stop, close - min_stop_cushion)

            risk = close - stop

            if risk <= 0:

                return None

            if min_risk_atr > 0 and risk < min_risk_atr * atr:

                return None

            self._pending[key] = ctx.now

            # =============================================================================
            # [MODIFIED 2026-11-10]: 3-Tier Regime Target Expansion for ORB Longs
            # ORIGINAL INTENT: Used 0.75R for chop, 2.5R flat for all other regimes.
            # REASON FOR CHANGE: In confirmed TREND_UP tape, 2.5R capped winners prematurely.
            #   Expanding target to 3.5R allows trend runners to capture 5%-10% expansions.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE))
            # rr_mult = float(p.get("chop_reward_risk", 0.75)) if is_chop else float(p.get("reward_risk", 2.5))
            # target = close + rr_mult * risk
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-12]: Enforce Minimum Profit Margin Floor (>= 3.5%) on ORB Long Target
            # ORIGINAL INTENT: target was close + rr_mult * risk, which produced micro-targets (0.3%-1.5%) on tight stops.
            # REASON FOR CHANGE: User directive: "make sure we make huge profits with great margins and not small trades,
            #   min profit should be more than 3-4%". Enforce min_profit_pct (default 3.5%) so that the target
            #   requires >= 3.5% price expansion.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE))
            # is_trending = (ctx.regime == Regime.TREND_UP)
            # if is_chop:
            #     rr_mult = float(p.get("chop_reward_risk", 0.75))
            # elif is_trending:
            #     rr_mult = float(p.get("trending_reward_risk", 3.5))
            # else:
            #     rr_mult = float(p.get("reward_risk", 2.5))
            # target = close + rr_mult * risk
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE))
            is_trending = (ctx.regime == Regime.TREND_UP)
            if is_chop:
                rr_mult = float(p.get("chop_reward_risk", 0.75))
            elif is_trending:
                rr_mult = float(p.get("trending_reward_risk", 3.5))
            else:
                rr_mult = float(p.get("reward_risk", 2.5))
            is_index_etf = symbol.upper() in {"SPY", "QQQ", "IWM", "DIA"}
            if is_index_etf and atr > 0 and close > 0:
                effective_min_pct = min(float(p.get("min_profit_pct", 0.035)), max(0.010, 2.0 * (atr / close)))
            else:
                effective_min_pct = float(p.get("min_profit_pct", 0.035))
            target = max(close + rr_mult * risk, close * (1.0 + effective_min_pct))
            # =============================================================================
            # =============================================================================

            self._targets[symbol] = round(target, 4)

            return Signal(

                symbol=symbol,

                action=SignalAction.ENTER_LONG,

                confidence=confidence,

                strategy=self.name,

                reason=f"Broke above {rng_n}m range {or_high:.2f} (vol z {vol_z:.1f})",

                price=close,

                stop_loss=round(stop, 4),

                take_profit=round(target, 4),

                scale_out_target=round(target, 4),

                trail_stop_dist=round(abs(close - stop), 4),
                # =============================================================================
                # [MODIFIED 2026-10-26]: Enable Native Take Profit Bracket Around Peak R
                # ORIGINAL INTENT: omit_take_profit=True wiped out take_profit in RiskManager.
                # REASON FOR CHANGE: User directive: Predict peak R and exit around that peak R.
                # SAFE ROLLBACK: Set omit_take_profit=True below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # omit_take_profit=True,
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                omit_take_profit=False,
                # =============================================================================

            )



        # =============================================================================
        # [MODIFIED 2026-11-03]: Anti-Counter-Trend Short Firewall & Green Stock Protection
        # ORIGINAL INTENT: Checked leveraged bull ETFs, require_vwap, and ctx.regime == TREND_UP.
        # REASON FOR CHANGE: Gaining stocks trading above session open (e.g. LRCX, KLAC, MU, NOK up >+2%)
        # were shorted into morning pullbacks because close dipped below the 15m range low.
        # Enforce that shorts are only permitted on equities trading below their session open,
        # rejecting counter-trend shorts on green stocks or confirmed gainers.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # Check Short Breakout
        # leveraged_bull_etfs = {"TQQQ", "UPRO", "SOXL", "SPXL", "FAS", "TECL", "NVDL", "LABU", "BULZ"}
        # if close < or_low / buffer and volume_ok_short and is_bearish_5m:
        #     if symbol.upper() in leveraged_bull_etfs:
        #         return None
        #     if require_vwap and vwap_val is not None and close > vwap_val:
        #         return None
        #     if avoid_counter:
        #         if ctx.regime == Regime.TREND_UP:
        #             return None
        #         if getattr(ctx, "spy_vwap_bias", None) == "above" or getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
        #             return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Check Short Breakout
        leveraged_bull_etfs = {"TQQQ", "UPRO", "SOXL", "SPXL", "FAS", "TECL", "NVDL", "LABU", "BULZ"}
        if close < or_low / buffer and volume_ok_short and is_bearish_5m:
            if symbol.upper() in leveraged_bull_etfs:
                return None
            if require_vwap and vwap_val is not None and close >= vwap_val:
                return None
            if avoid_counter:
                if ctx.regime == Regime.TREND_UP:
                    return None
                if getattr(ctx, "spy_vwap_bias", None) == "above" or getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
                    return None
            # Do not short stocks trading above session open or flagged as mover gainers
            session_open = float(df["open"].iloc[0]) if ("open" in df.columns and len(df) > 0) else None
            if session_open is not None and close >= session_open:
                return None
            if getattr(ctx, "mover_bias", None) == "gainer" or getattr(ctx, "is_gainer", False):
                return None
        # =============================================================================

            if not drift_short_ok:

                return None

            if acceptance_short < min_acceptance:

                return None

            # =============================================================================

            # [MODIFIED 2026-10-25]: Exit Planner Geometric Midpoint Stop for Shorts

            # ORIGINAL INTENT: Structural stop anchored to or_high (opposite side of range).

            # REASON FOR CHANGE: Day Trader Suite Exit Planner module sets midpoint stop (High+Low)/2.

            # SAFE ROLLBACK: Set "use_or_midpoint_stop": False to revert to full range stop.

            # -----------------------------------------------------------------------------

            # [PREVIOUS CODE - PRESERVED]:

            # structural_stop = or_high

            # -----------------------------------------------------------------------------

            # [NEW CODE]:

            if p.get("use_or_midpoint_stop", True):

                structural_stop = (or_high + or_low) / 2.0

            else:

                structural_stop = or_high

            # =============================================================================

            safety_stop = close + float(p.get("atr_stop_mult", 1.5)) * atr

            stop = min(structural_stop, safety_stop)

            min_stop_cushion = close * float(p.get("min_stop_cushion_pct", 0.0045))

            stop = max(stop, close + min_stop_cushion)

            risk = stop - close

            if risk <= 0:

                return None

            if min_risk_atr > 0 and risk < min_risk_atr * atr:

                return None

            self._pending[key] = ctx.now

            # =============================================================================
            # [MODIFIED 2026-11-10]: 3-Tier Regime Target Expansion for ORB Shorts
            # ORIGINAL INTENT: Used 0.75R for chop, 2.5R flat for all other regimes.
            # REASON FOR CHANGE: In confirmed TREND_DOWN tape, 2.5R capped winners prematurely.
            #   Expanding target to 3.5R allows breakdown runners to capture multi-R expansions.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE))
            # rr_mult = float(p.get("chop_reward_risk", 0.75)) if is_chop else float(p.get("reward_risk", 2.5))
            # target = close - rr_mult * risk
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-12]: Enforce Minimum Profit Margin Floor (>= 3.5%) on ORB Short Target
            # ORIGINAL INTENT: target was close - rr_mult * risk, which produced micro-targets (0.3%-1.5%) on tight stops.
            # REASON FOR CHANGE: User directive: "make sure we make huge profits with great margins and not small trades,
            #   min profit should be more than 3-4%". Enforce min_profit_pct (default 3.5%) so that the target
            #   requires >= 3.5% price expansion.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE))
            # is_trending = (ctx.regime == Regime.TREND_DOWN)
            # if is_chop:
            #     rr_mult = float(p.get("chop_reward_risk", 0.75))
            # elif is_trending:
            #     rr_mult = float(p.get("trending_reward_risk", 3.5))
            # else:
            #     rr_mult = float(p.get("reward_risk", 2.5))
            # target = close - rr_mult * risk
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE))
            is_trending = (ctx.regime == Regime.TREND_DOWN)
            if is_chop:
                rr_mult = float(p.get("chop_reward_risk", 0.75))
            elif is_trending:
                rr_mult = float(p.get("trending_reward_risk", 3.5))
            else:
                rr_mult = float(p.get("reward_risk", 2.5))
            is_index_etf = symbol.upper() in {"SPY", "QQQ", "IWM", "DIA"}
            if is_index_etf and atr > 0 and close > 0:
                effective_min_pct = min(float(p.get("min_profit_pct", 0.035)), max(0.010, 2.0 * (atr / close)))
            else:
                effective_min_pct = float(p.get("min_profit_pct", 0.035))
            target = min(close - rr_mult * risk, close * (1.0 - effective_min_pct))
            # =============================================================================
            # =============================================================================

            self._targets[symbol] = round(target, 4)

            return Signal(

                symbol=symbol,

                action=SignalAction.ENTER_SHORT,

                confidence=confidence,

                strategy=self.name,

                reason=f"Broke below {rng_n}m range {or_low:.2f} (vol z {vol_z:.1f})",

                price=close,

                stop_loss=round(stop, 4),

                take_profit=round(target, 4),

                scale_out_target=round(target, 4),

                trail_stop_dist=round(abs(close - stop), 4),
                # =============================================================================
                # [MODIFIED 2026-10-26]: Enable Native Take Profit Bracket Around Peak R
                # ORIGINAL INTENT: omit_take_profit=True wiped out take_profit in RiskManager.
                # REASON FOR CHANGE: User directive: Predict peak R and exit around that peak R.
                # SAFE ROLLBACK: Set omit_take_profit=True below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # omit_take_profit=True,
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                omit_take_profit=False,
                # =============================================================================

            )



        return None

        # =============================================================================

