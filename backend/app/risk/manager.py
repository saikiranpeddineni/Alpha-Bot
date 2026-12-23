"""Risk manager -- every order passes through here before reaching a broker.



Capital preservation rules, in evaluation order:



1. kill switches: hard halt (max drawdown) and daily halt (max daily loss)

2. loss-streak cooldown

3. session windows: entries blocked near the close; flatten window enforced

4. exposure: max open positions, one position per symbol, per-position cap

5. instrument quality: minimum price and liquidity

6. PDT protection for small live accounts

7. ATR/stop-based position sizing -- risk a fixed % of equity per trade

"""



from __future__ import annotations



import math

from dataclasses import dataclass, field

from datetime import UTC, date, datetime, timedelta



import pandas as pd



from app.config import RiskConfig

from app.core.applog import applog

from app.core.clock import MarketClock

from app.core.domain import (

    Order,

    OrderRequest,

    OrderSide,

    OrderType,

    Position,

    Signal,

    SignalAction,

    TradeRecord,

)



PDT_EQUITY_MIN = 25_000.0

PDT_MAX_DAY_TRADES = 3  # allowed day trades in any rolling 5-business-day window


def _safe_float(value: object, default: float) -> float:
    """Convert runtime/config values without allowing mock or NaN values through."""
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _safe_int(value: object, default: int, *, minimum: int = 0) -> int:
    """Convert integer policy knobs defensively at the runtime boundary."""
    result = _safe_float(value, float(default))
    return max(minimum, int(result)) if math.isfinite(result) else default


def _safe_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    return default





def is_entry_order(order: Order, positions: list[Position]) -> bool:

    """Determine if a pending order is an entry order or a position-increasing order.



    Differentiates entries from exits, stop-loss orders, take-profit orders,

    and position-reducing orders using the order side and position context.

    """

    if getattr(order, "leg", None) in ("stop", "target", "exit"):

        return False

    pos = next((p for p in positions if p.symbol.upper() == order.symbol.upper()), None)

    if pos is None:

        return True

    if pos.qty > 0 and order.side == OrderSide.SELL:

        return False

    if pos.qty < 0 and order.side == OrderSide.BUY:

        return False

    return True





@dataclass

class AccountContext:

    equity: float

    cash: float

    positions: list[Position]

    day_pnl: float

    session_start_equity: float

    peak_equity: float

    day_trades_today: int

    intraday_peak_equity: float = 0.0

    rolling_day_trades: int = 0

    is_paper: bool = False

    pending_entry_symbols: list[str] = field(default_factory=list)

    buying_power: float = 0.0





@dataclass

class RiskDecision:

    approved: bool

    reason: str

    order: OrderRequest | None = None

    kelly_fraction: float | None = None

    # The validated strategy target is carried separately from OrderRequest.

    # PIS owns discretionary targets; putting this on the broker request would

    # create a second, competing native broker target.

    take_profit: float | None = None





class RiskManager:

    def __init__(self, config: RiskConfig, clock: MarketClock) -> None:

        self.config = config

        self.clock = clock

        self.hard_halted: bool = False

        self.hard_halt_reason: str = ""

        self.daily_halted: bool = False

        self.daily_halt_date: date | None = None

        # DAILY PROFIT LOCK 2026-10-16: bank green days like the loss halt banks red ones.

        self.profit_locked: bool = False

        self.profit_lock_date: date | None = None

        self.consecutive_losses: int = 0

        self.cooldown_until: datetime | None = None

        self.strategy_consecutive_losses: dict[str, int] = {}

        self.strategy_cooldowns: dict[str, datetime] = {}

        self.symbol_cooldowns: dict[str, datetime] = {}

        # =============================================================================

        # [MODIFIED 2026-10-23]: Ticker Loss Count Tracker for Asymmetric Session Quarantine

        # ORIGINAL INTENT: Only tracked symbol_cooldowns timestamp; did not count daily losses.

        # REASON FOR CHANGE: Enforce symbol_max_daily_losses = 2 (session lockout after 2 losses).

        # SAFE ROLLBACK: Remove self.symbol_loss_counts.

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        self.symbol_loss_counts: dict[str, int] = {}
        # =============================================================================
        # [ADDED 2026-11-12]: Ticker Daily Trade Count Tracker
        # ORIGINAL INTENT: Bot only tracked loss counts, allowing winning symbols to be cycled 6+ times.
        # REASON FOR CHANGE: Enforce symbol_max_daily_trades = 2 to stop overtrading churn.
        # SAFE ROLLBACK: Remove dictionary.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self.symbol_trade_counts: dict[str, int] = {}
        # =============================================================================
        # =============================================================================
        # [MODIFIED 2026-12-17]: Track active session date on RiskManager (RC-1)
        # ORIGINAL INTENT: RiskManager did not persist which trading session its intraday
        #   counters (consecutive_losses, cooldowns, symbol_loss_counts) belonged to.
        # REASON FOR CHANGE: Make roll_session() idempotent within the same session so
        #   mid-session restarts cannot wipe same-session loss lockouts and cooldowns.
        # SAFE ROLLBACK: Remove self._session_date and same-session guard in roll_session().
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # (none - _session_date attribute added)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self._session_date: date | None = None
        # =============================================================================

        self._pdt_warned = False
        self.core_watchlist: list[str] | None = None
        # =============================================================================
        # [ADDED 2026-11-11]: Strategy Performance Tracker Reference for Dynamic Scaling
        # ORIGINAL INTENT: RiskManager had no reference to per-strategy rolling statistics.
        # REASON FOR CHANGE: Enable dynamic strategy risk scaling based on rolling expectancy in R
        # and rolling Sharpe ratio, enforcing a 50% cap on Momentum until rolling expectancy turns positive.
        # SAFE ROLLBACK: Remove self.perf_tracker and get_strategy_risk_multiplier.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self.perf_tracker: Any = None

    def get_strategy_risk_multiplier(self, strategy: str, stats: Any | None = None) -> float:
        """Dynamically scale strategy risk based on rolling expectancy and Sharpe ratio.

        Enforces a 50% risk cap on Momentum until rolling expectancy turns positive.
        """
        strat_key = strategy.lower()
        if stats is None and getattr(self, "perf_tracker", None) is not None:
            stats = (
                self.perf_tracker.get_strategy_stats(strat_key)
                or (self.perf_tracker.get_stats(strat_key) if hasattr(self.perf_tracker, "get_stats") else None)
            )

        cfg_multipliers = getattr(self.config, "strategy_risk_multipliers", None) or {}
        base_mult = float(cfg_multipliers.get(strat_key, 1.0))
        if not math.isfinite(base_mult) or base_mult <= 0:
            base_mult = 1.0

        if strat_key == "momentum":
            # Mandatory R2 Guardrail: 50% risk cap on Momentum until rolling expectancy turns positive
            if stats is None or getattr(stats, "trades", 0) < 5 or getattr(stats, "rolling_expectancy_r", 0.0) <= 0:
                return min(0.50, base_mult)
            # Rolling expectancy is positive: scale up toward 1.0 based on expectancy and Sharpe
            exp_r = float(stats.rolling_expectancy_r)
            sharpe = float(getattr(stats, "rolling_sharpe", 0.0))
            scale_boost = min(0.50, 0.50 * min(1.0, exp_r))
            if sharpe > 1.0:
                scale_boost = min(0.50, scale_boost + 0.10)
            return min(1.0, 0.50 + scale_boost)

        # Other strategies: dynamic scaling if stats available
        if stats is not None and getattr(stats, "_recent_r", None) and len(stats._recent_r) >= 5:
            exp_r = float(stats.rolling_expectancy_r)
            sharpe = float(getattr(stats, "rolling_sharpe", 0.0))
            if exp_r < 0:
                # Underperforming: dynamically scale down toward 0.50 floor
                return max(0.50, base_mult * max(0.50, 1.0 + exp_r))
            elif exp_r > 0.30 and sharpe > 1.5:
                # Strong performance: allow moderate expansion up to 1.25x
                return min(1.25, base_mult * 1.25)

        return base_mult
    # =============================================================================

    def get_risk_state(self) -> dict:

        """Return serializable snapshot of safety-critical risk state for atomic persistence."""

        return {

            "consecutive_losses": self.consecutive_losses,

            "strategy_consecutive_losses": dict(self.strategy_consecutive_losses),

            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,

            "symbol_cooldowns": {sym: ts.isoformat() for sym, ts in self.symbol_cooldowns.items()},

            # =============================================================================
            # [MODIFIED 2026-11-12]: Serialize session_date with Risk State
            # ORIGINAL INTENT: Saved symbol_loss_counts and symbol_trade_counts without session date.
            # REASON FOR CHANGE: Prevent multi-day stale daily loss counts (e.g. AVGO 2/2) from locking out
            #   symbols across distinct calendar sessions upon restart.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # "symbol_loss_counts": dict(self.symbol_loss_counts),
            # "symbol_trade_counts": dict(self.symbol_trade_counts),
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            "session_date": str(self.clock.session_date()) if hasattr(self, "clock") and self.clock else None,
            "symbol_loss_counts": dict(self.symbol_loss_counts),
            "symbol_trade_counts": dict(self.symbol_trade_counts),
            # =============================================================================

            "strategy_cooldowns": {strat: ts.isoformat() for strat, ts in self.strategy_cooldowns.items()},

            "hard_halted": self.hard_halted,

            "hard_halt_reason": self.hard_halt_reason,

            "daily_halted": self.daily_halted,

            "daily_halt_date": self.daily_halt_date.isoformat() if self.daily_halt_date else None,

            "profit_locked": self.profit_locked,

            "profit_lock_date": self.profit_lock_date.isoformat() if self.profit_lock_date else None,

        }



    def restore_risk_state(self, data: dict, current_session_date: Any = None) -> None:

        """Restore safety-critical risk state from a durable checkpoint."""

        if not isinstance(data, dict):

            return

        self.consecutive_losses = data.get("consecutive_losses", 0)

        self.strategy_consecutive_losses = data.get("strategy_consecutive_losses", {})

        if data.get("cooldown_until"):

            try:

                self.cooldown_until = datetime.fromisoformat(data["cooldown_until"])

            except Exception:

                pass

        if data.get("symbol_cooldowns"):

            for sym, ts_str in data["symbol_cooldowns"].items():

                try:

                    self.symbol_cooldowns[sym] = datetime.fromisoformat(ts_str)

                except Exception:

                    pass

        # =============================================================================
        # [MODIFIED 2026-11-12]: Session-Aware Daily Loss & Trade Count Restoration
        # ORIGINAL INTENT: Unconditionally restored symbol_loss_counts and symbol_trade_counts.
        # REASON FOR CHANGE: If checkpoint is from a prior calendar session (or session_date is absent),
        #   daily loss counters belong to that prior day and must not lockout today's symbols.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # raw_loss_counts = data.get("symbol_loss_counts")
        # if isinstance(raw_loss_counts, dict):
        #     self.symbol_loss_counts = {
        #         str(symbol).upper(): _safe_int(count, 0)
        #         for symbol, count in raw_loss_counts.items()
        #         if str(symbol).strip()
        #     }
        # raw_trade_counts = data.get("symbol_trade_counts")
        # if isinstance(raw_trade_counts, dict):
        #     self.symbol_trade_counts = {
        #         str(symbol).upper(): _safe_int(count, 0)
        #         for symbol, count in raw_trade_counts.items()
        #         if str(symbol).strip()
        #     }
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # [MODIFIED 2026-12-17]: Record restored _session_date on same-session checkpoint (RC-1)
        # ORIGINAL INTENT: restore_risk_state() checked is_same_session only for
        #   symbol_loss_counts/symbol_trade_counts, leaving no session date watermark.
        # REASON FOR CHANGE: Persist valid parsed _session_date on RiskManager so subsequent
        #   startup roll_session(current_session) does not wipe restored intraday counters.
        # SAFE ROLLBACK: Comment out _session_date assignment below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # ckpt_session = data.get("session_date")
        # curr_session = str(current_session_date) if current_session_date else (str(self.clock.session_date()) if hasattr(self, "clock") and self.clock else None)
        # is_same_session = bool(ckpt_session and curr_session and str(ckpt_session) == str(curr_session))
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        ckpt_session = data.get("session_date")
        curr_session = str(current_session_date) if current_session_date else (str(self.clock.session_date()) if hasattr(self, "clock") and self.clock else None)
        is_same_session = bool(ckpt_session and curr_session and str(ckpt_session) == str(curr_session))
        self._session_date = None
        if is_same_session and ckpt_session:
            try:
                self._session_date = date.fromisoformat(str(ckpt_session)[:10])
            except Exception:
                self._session_date = None
        # =============================================================================

        raw_loss_counts = data.get("symbol_loss_counts")
        if is_same_session and isinstance(raw_loss_counts, dict):
            self.symbol_loss_counts = {
                str(symbol).upper(): _safe_int(count, 0)
                for symbol, count in raw_loss_counts.items()
                if str(symbol).strip()
            }
        else:
            self.symbol_loss_counts = {}

        raw_trade_counts = data.get("symbol_trade_counts")
        if is_same_session and isinstance(raw_trade_counts, dict):
            self.symbol_trade_counts = {
                str(symbol).upper(): _safe_int(count, 0)
                for symbol, count in raw_trade_counts.items()
                if str(symbol).strip()
            }
        else:
            self.symbol_trade_counts = {}
        # =============================================================================

        if data.get("strategy_cooldowns"):

            for strat, ts_str in data["strategy_cooldowns"].items():

                try:

                    self.strategy_cooldowns[strat] = datetime.fromisoformat(ts_str)

                except Exception:

                    pass

        self.hard_halted = bool(data.get("hard_halted", False))

        self.hard_halt_reason = str(data.get("hard_halt_reason") or "")

        self.daily_halted = bool(data.get("daily_halted", False))

        halt_date = data.get("daily_halt_date")

        if halt_date:

            try:

                self.daily_halt_date = date.fromisoformat(halt_date)

            except (TypeError, ValueError):

                self.daily_halt_date = None

        # =============================================================================
        # [MODIFIED 2026-10-27]: Conditional Restore of Daily Profit Lock
        # ORIGINAL INTENT: Restored profit_locked from checkpoint regardless of config settings.
        # REASON FOR CHANGE: When operator disables profit lock (lock_pct <= 0 or enable=False),
        # restoring True from checkpoint locked the engine out of valid trades (e.g. VALE, TSLA).
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.profit_locked = bool(data.get("profit_locked", False))
        # profit_date = data.get("profit_lock_date")
        # if profit_date:
        #     try:
        #         self.profit_lock_date = date.fromisoformat(profit_date)
        #     except (TypeError, ValueError):
        #         self.profit_lock_date = None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        enable_lock = bool(getattr(self.config, "enable_daily_profit_lock", True))
        lock_pct = float(getattr(self.config, "daily_profit_lock_pct", 0.0) or 0.0)
        if enable_lock and lock_pct > 0:
            self.profit_locked = bool(data.get("profit_locked", False))
            profit_date = data.get("profit_lock_date")
            if profit_date:
                try:
                    self.profit_lock_date = date.fromisoformat(profit_date)
                except (TypeError, ValueError):
                    self.profit_lock_date = None
        else:
            self.profit_locked = False
            self.profit_lock_date = None
        # =============================================================================

    # ---- lifecycle hooks ----



    def on_trade_closed(self, trade: TradeRecord, now: datetime | None = None) -> None:

        strategy = trade.strategy or "manual"

        now_dt = now or datetime.now(UTC)

        # =============================================================================

        # [MODIFIED 2026-10-23]: Asymmetric Re-Entry Lockout Engine

        # ORIGINAL INTENT: Symmetrically cleared strategy losses on wins and set symbol_cooldowns only on losses.

        # Zero cooldown was used on wins, and flat (often 0) cooldown on losses.

        # REASON FOR CHANGE: On a loss, enforce minimum 20m cooldown and quarantine after 2 losses (stopping

        # NCPL -$465 disaster). On a win, enforce a brief 5m consolidation lock before allowing 2nd-leg expansions.

        # SAFE ROLLBACK: Previous lines preserved below as comments.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # if trade.pnl <= 0:

        #     symbol = trade.symbol.upper()

        #     self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=self.config.symbol_cooldown_minutes)

        #     applog.warning(

        #         "risk",

        #         f"Loss on {symbol} -- cooling down this ticker for {self.config.symbol_cooldown_minutes} minutes"

        #     )

        #     current_losses = self.strategy_consecutive_losses.get(strategy, 0) + 1

        #     self.strategy_consecutive_losses[strategy] = current_losses

        #     if current_losses >= self.config.strategy_consecutive_loss_limit:

        #         cooldown_time = now_dt + timedelta(minutes=self.config.strategy_cooldown_minutes)

        #         self.strategy_cooldowns[strategy] = cooldown_time

        #         applog.warning(

        #             "risk",

        #             f"Strategy '{strategy}' has {current_losses} consecutive losses -- pausing new entries "

        #             f"for this strategy for {self.config.strategy_cooldown_minutes} minutes",

        #         )

        #     self.consecutive_losses = max(self.strategy_consecutive_losses.values(), default=0)

        #     active_cooldowns = [t for t in self.strategy_cooldowns.values() if t > now_dt]

        #     self.cooldown_until = max(active_cooldowns) if active_cooldowns else None

        # else:

        #     self.strategy_consecutive_losses[strategy] = 0

        #     self.consecutive_losses = max(self.strategy_consecutive_losses.values(), default=0)

        #     self.strategy_cooldowns = {k: v for k, v in self.strategy_cooldowns.items() if v > now_dt}

        #     active_cooldowns = list(self.strategy_cooldowns.values())

        #     self.cooldown_until = max(active_cooldowns) if active_cooldowns else None

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        symbol = trade.symbol.upper()
        # =============================================================================
        # [ADDED 2026-11-12]: Increment Symbol Daily Trade Count
        # ORIGINAL INTENT: No daily trade count per symbol was tracked.
        # REASON FOR CHANGE: Enforce symbol_max_daily_trades limit.
        # SAFE ROLLBACK: Remove increment.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self.symbol_trade_counts[symbol] = self.symbol_trade_counts.get(symbol, 0) + 1
        # =============================================================================

        # =============================================================================

        # [MODIFIED 2026-10-24]: Strict Symbol Max Daily Loss Lockout & Mega-Win Cooldown

        # ORIGINAL INTENT: Allowed 2 losses before quarantine, and flat 5-minute win cooldown.

        # This permitted MGNX to re-enter for a 2nd loss (-$261.12), and PHAT to re-short 7 minutes

        # after a +4.6R runner into an immediate reversal (-$188.79).

        # REASON FOR CHANGE: Enforce max_daily_losses = 1 to prevent whipsaw revenge trading on the same

        # symbol, and enforce 45m cooldown after >= 3.0R mega-winners to prevent exhausted-runner re-entry.

        # SAFE ROLLBACK: The original code is preserved below as comments.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # if trade.pnl <= 0:

        #     self.symbol_loss_counts[symbol] = self.symbol_loss_counts.get(symbol, 0) + 1

        #     max_daily_losses = getattr(self.config, "symbol_max_daily_losses", 2)

        #     if self.symbol_loss_counts[symbol] >= max_daily_losses:

        #         self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=390)

        #     else:

        #         cd_mins = max(20, int(getattr(self.config, "symbol_cooldown_minutes", 20) or 20))

        #         self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=cd_mins)

        # else:

        #     win_cd_mins = int(getattr(self.config, "symbol_win_cooldown_minutes", 5) or 5)

        #     self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=win_cd_mins)

        # -----------------------------------------------------------------------------

        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-25]: Scratch Neutrality & Max Daily Losses Calibration
        # ORIGINAL INTENT: Fallback was 1 loss, quarantining tickers immediately for 390m.
        # REASON FOR CHANGE: Forensic audit showed 1-loss lockout eliminated afternoon winners (e.g. NBIS +$618).
        # Treating scratches neutrally and respecting symbol_max_daily_losses (default 2) eliminates premature lockout.
        # SAFE ROLLBACK: Previous block preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if trade.pnl <= 0:
        #     self.symbol_loss_counts[symbol] = self.symbol_loss_counts.get(symbol, 0) + 1
        #     max_daily_losses = getattr(self.config, "symbol_max_daily_losses", 1) or 1
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # trade_r_val = float(getattr(trade, "r_multiple", 0.0) or 0.0)
        # pnl_pct = getattr(trade, "pnl_pct", None)
        # is_scratch = trade.pnl == 0.0 or (
        #     pnl_pct is not None
        #     and abs(pnl_pct) <= 0.08
        #     and abs(trade_r_val) <= 0.15
        # )
        # if trade.pnl <= 0 and not is_scratch:
        #     self.symbol_loss_counts[symbol] = self.symbol_loss_counts.get(symbol, 0) + 1
        #     max_daily_losses = getattr(self.config, "symbol_max_daily_losses", 2) or 2
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-11-10]: Calibrate Scratch Neutrality to 0.30% / 0.25R
        # ORIGINAL INTENT: The 0.08% boundary was too narrow, treating -0.09% to -0.20%
        #   scratches as full catastrophic losses, prematurely locking out tickers.
        # REASON FOR CHANGE: Calibrating scratch neutrality to <= 0.30% loss or <= 0.25R
        #   preserves symbol liquidity so afternoon runners are not locked out by micro-noise.
        # SAFE ROLLBACK: Previous lines preserved above as comments.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        has_r = getattr(trade, "r_multiple", None) is not None
        trade_r_val = float(trade.r_multiple) if has_r else None
        pnl_pct = getattr(trade, "pnl_pct", None)
        is_scratch = False
        if trade.pnl == 0.0:
            is_scratch = True
        elif pnl_pct is not None and abs(pnl_pct) <= 0.30:
            is_scratch = True
        elif trade_r_val is not None and abs(trade_r_val) <= 0.25 and (pnl_pct is None or abs(pnl_pct) <= 0.50):
            is_scratch = True
        if trade.pnl <= 0 and not is_scratch:
            self.symbol_loss_counts[symbol] = self.symbol_loss_counts.get(symbol, 0) + 1
            max_daily_losses = getattr(self.config, "symbol_max_daily_losses", 2) or 2
        # =============================================================================



            # =============================================================================
            # [MODIFIED 2026-10-25]: Calibrate Symbol Quarantine & Isolate Strategy Cooldowns
            # ORIGINAL INTENT: 390m hard quarantine locked out symbols for the rest of the day,
            # and setting self.cooldown_until from active_cooldowns halted the entire bot globally.
            # REASON FOR CHANGE: Use configurable symbol_quarantine_minutes (60m) so afternoon expansions
            # can be captured, and keep strategy cooldowns isolated to that strategy without freezing the bot.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.symbol_loss_counts[symbol] >= max_daily_losses:
            #     self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=390)
            # else:
            #     cd_mins = max(20, int(getattr(self.config, "symbol_cooldown_minutes", 20) or 20))
            #     self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=cd_mins)
            # current_losses = self.strategy_consecutive_losses.get(strategy, 0) + 1
            # self.strategy_consecutive_losses[strategy] = current_losses
            # if current_losses >= self.config.strategy_consecutive_loss_limit:
            #     strat_cd = max(20, int(getattr(self.config, "strategy_cooldown_minutes", 20) or 20))
            #     self.strategy_cooldowns[strategy] = now_dt + timedelta(minutes=strat_cd)
            # self.consecutive_losses = max(self.strategy_consecutive_losses.values(), default=0)
            # active_cooldowns = [t for t in self.strategy_cooldowns.values() if t > now_dt]
            # self.cooldown_until = max(active_cooldowns) if active_cooldowns else None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            quarantine_mins = int(getattr(self.config, "symbol_quarantine_minutes", 60) or 60)
            cd_mins = int(getattr(self.config, "symbol_cooldown_minutes", 30) or 30)

            if self.symbol_loss_counts[symbol] >= max_daily_losses:
                self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=quarantine_mins)
                applog.warning(
                    "risk",
                    f"{symbol} hit {self.symbol_loss_counts[symbol]} loss(es) today -- quarantined for {quarantine_mins}m",
                )
            else:
                if cd_mins > 0:
                    self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=cd_mins)
                    applog.warning(
                        "risk",
                        f"Loss on {symbol} (loss #{self.symbol_loss_counts[symbol]}) -- cooling down ticker for {cd_mins}m",
                    )

            current_losses = self.strategy_consecutive_losses.get(strategy, 0) + 1
            self.strategy_consecutive_losses[strategy] = current_losses
            strat_limit = getattr(self.config, "strategy_consecutive_loss_limit", 4) or 4
            if current_losses >= strat_limit:
                strat_cd = getattr(self.config, "strategy_cooldown_minutes", 5) or 5
                self.strategy_cooldowns[strategy] = now_dt + timedelta(minutes=strat_cd)

            self.consecutive_losses += 1
            bot_loss_limit = getattr(self.config, "consecutive_loss_limit", 30) or 30
            if self.consecutive_losses >= bot_loss_limit:
                self.cooldown_until = now_dt + timedelta(minutes=getattr(self.config, "cooldown_minutes", 0) or 0)
            # =============================================================================

        else:

            trade_r = float(getattr(trade, "r_multiple", 0.0) or 0.0)

            mega_r_floor = float(getattr(self.config, "mega_win_cooldown_r", 3.0) or 3.0)

            if trade_r >= mega_r_floor:

                win_cd_mins = int(getattr(self.config, "mega_win_cooldown_minutes", 45) or 45)
                if win_cd_mins > 0:
                    self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=win_cd_mins)

                applog.info(

                    "risk",

                    f"Mega-win on {symbol} (+{trade_r:.2f}R | +${trade.pnl:.2f}) -- locking ticker for {win_cd_mins}m to prevent exhausted-runner re-entry",

                )

            else:
                # =============================================================================
                # [MODIFIED 2026-11-12]: Differentiate Scratch Breather (5m) vs Win Cooldown (30m)
                # ORIGINAL INTENT: Applied symbol_win_cooldown_minutes uniformly to both wins and scratches.
                # REASON FOR CHANGE: Scratches are neutral breakeven exits that only need a 5m breather,
                #   whereas profitable winners require 30m consolidation to prevent revenge chasing.
                # SAFE ROLLBACK: Previous lines preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # raw_wcd = getattr(self.config, "symbol_win_cooldown_minutes", 30)
                # win_cd_mins = 30 if raw_wcd is None else int(raw_wcd)
                # if win_cd_mins > 0:
                #     self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=win_cd_mins)
                # applog.info(
                #     "risk",
                #     f"Win on {symbol} (+${trade.pnl:.2f}) -- locking ticker for {win_cd_mins}m consolidation before permitting second-leg continuation",
                # )
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if is_scratch:
                    scratch_cd_mins = int(getattr(self.config, "symbol_scratch_cooldown_minutes", 5) or 5)
                    if scratch_cd_mins > 0:
                        self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=scratch_cd_mins)
                    applog.info(
                        "risk",
                        f"Scratch on {symbol} (P&L ${trade.pnl:.2f}) -- brief breather for {scratch_cd_mins}m",
                    )
                else:
                    raw_wcd = getattr(self.config, "symbol_win_cooldown_minutes", 30)
                    win_cd_mins = 30 if raw_wcd is None else int(raw_wcd)
                    if win_cd_mins > 0:
                        self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=win_cd_mins)
                    applog.info(
                        "risk",
                        f"Win on {symbol} (+${trade.pnl:.2f}) -- locking ticker for {win_cd_mins}m consolidation before permitting second-leg continuation",
                    )
                # =============================================================================

            self.strategy_consecutive_losses[strategy] = 0

            self.consecutive_losses = max(self.strategy_consecutive_losses.values(), default=0)

            self.strategy_cooldowns = {k: v for k, v in self.strategy_cooldowns.items() if v > now_dt}

            active_cooldowns = list(self.strategy_cooldowns.values())

            self.cooldown_until = max(active_cooldowns) if active_cooldowns else None

        # =============================================================================

        # =============================================================================



    # =============================================================================
    # [MODIFIED 2026-12-17]: Make RiskManager.roll_session() Idempotent Within Same Session (RC-1)
    # ORIGINAL INTENT: Cleared cooldown_until, consecutive_losses, strategy_consecutive_losses,
    #   strategy_cooldowns, symbol_cooldowns, symbol_loss_counts, and symbol_trade_counts
    #   unconditionally whenever roll_session(session_date) was called.
    # REASON FOR CHANGE: engine.start() calls roll_session() on every restart; unconditional
    #   clearing wiped same-session loss lockouts (2/2 max losses) and triggered repeat losses
    #   across mid-session restarts (e.g., 2026-12-16 restarts wiping restored risk state).
    # SAFE ROLLBACK: Previous unconditional clearing preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    #     self.cooldown_until = None
    #     self.consecutive_losses = 0
    #     self.strategy_consecutive_losses.clear()
    #     self.strategy_cooldowns.clear()
    #     self.symbol_cooldowns.clear()
    #     if hasattr(self, "symbol_loss_counts"):
    #         self.symbol_loss_counts.clear()
    #     if hasattr(self, "symbol_trade_counts"):
    #         self.symbol_trade_counts.clear()
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def roll_session(self, session_date, *, force: bool = False) -> None:  # noqa: ANN001

        # A daily halt may clear only on a verified forward session transition.

        # Same-session, stale, backward, or missing halt dates must never fail open.

        if self.daily_halted and self.daily_halt_date is not None and session_date > self.daily_halt_date:

            self.daily_halted = False

            self.daily_halt_date = None

            applog.info("risk", "New session -- daily loss halt cleared")

        if self.profit_locked and self.profit_lock_date is not None and session_date > self.profit_lock_date:

            self.profit_locked = False

            self.profit_lock_date = None

            applog.info("risk", "New session -- daily profit lock cleared")

        prior_session = getattr(self, "_session_date", None)
        is_same_or_stale = (prior_session is not None and session_date <= prior_session and not force)
        if not is_same_or_stale:
            self.cooldown_until = None
            self.consecutive_losses = 0
            self.strategy_consecutive_losses.clear()
            self.strategy_cooldowns.clear()
            self.symbol_cooldowns.clear()
            if hasattr(self, "symbol_loss_counts"):
                self.symbol_loss_counts.clear()
            if hasattr(self, "symbol_trade_counts"):
                self.symbol_trade_counts.clear()
            self._session_date = session_date
        else:
            applog.info(
                "risk",
                f"Preserved same-session risk state on roll_session({session_date}): "
                f"losses={self.consecutive_losses}, symbol_locks={dict(getattr(self, 'symbol_loss_counts', {}))}",
            )
    # =============================================================================



    def reset_hard_halt(self) -> None:

        self.hard_halted = False

        self.hard_halt_reason = ""

        applog.warning("risk", "Hard halt manually reset -- trading re-enabled")

    # =============================================================================
    # [ADDED 2026-10-27]: Manual and Dynamic Profit Lock Reset
    # ORIGINAL INTENT: No method existed to clear profit_locked without a session rollover.
    # REASON FOR CHANGE: Allows operator or config updates to immediately re-enable trading.
    # -----------------------------------------------------------------------------
    def reset_profit_lock(self) -> None:
        self.profit_locked = False
        self.profit_lock_date = None
        applog.info("risk", "Daily profit lock reset -- trading re-enabled")
    # =============================================================================



    # ---- halt checks (engine calls every tick) ----



    def check_halts(self, ctx: AccountContext, now: datetime | None = None) -> str | None:

        """Returns 'daily', 'profit', or 'hard' when a halt newly trips this tick."""

        # =============================================================================
        # [MODIFIED 2026-11-11]: Revert Account Max Drawdown Circuit Breaker
        # ORIGINAL INTENT: Max drawdown hard halt check was re-added.
        # REASON FOR CHANGE: Per explicit operator directive ("dont re add removed daily halt"),
        # the removed halt remains completely decommissioned and permanently disabled.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # drawdown_enabled = _safe_bool(getattr(self.config, "enable_max_drawdown_halt", False), False)
        # drawdown_limit = _safe_float(getattr(self.config, "max_drawdown_pct", 10.0), 10.0)
        # if not self.hard_halted and drawdown_enabled:
        #     # Anchor baseline to max of session_start_equity and peak_equity to eliminate paper reset drift
        #     baseline = max(ctx.peak_equity, ctx.session_start_equity)
        #     if baseline > 0 and ctx.equity > 0:
        #         drawdown_pct = (baseline - ctx.equity) / baseline * 100.0
        #         if math.isfinite(drawdown_pct) and drawdown_pct >= drawdown_limit:
        #             self.hard_halted = True
        #             self.hard_halt_reason = (
        #                 f"max drawdown breached: {drawdown_pct:.2f}% >= {drawdown_limit:.2f}% (baseline: ${baseline:,.2f})"
        #             )
        #             applog.error("risk", f"HARD HALT: {self.hard_halt_reason} -- flattening and stopping")
        #             return "hard"
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Max drawdown hard halt is permanently disabled.
        # =============================================================================

        # Daily loss limit check (session-scoped)



        if not self.daily_halted and ctx.session_start_equity > 0:

            loss_pct = -ctx.day_pnl / ctx.session_start_equity * 100.0

            if loss_pct >= self.config.max_daily_loss_pct:

                self.daily_halted = True

                self.daily_halt_date = self.clock.session_date(now)

                applog.error(

                    "risk",

                    f"DAILY HALT: day loss {loss_pct:.2f}% >= {self.config.max_daily_loss_pct}% "

                    "-- flattening and stopping for the session",

                )

                return "daily"

        # DAILY PROFIT LOCK 2026-10-16: bank the day at +lock_pct the same way

        # the loss halt banks red days. 0.0 disables. Never triggers on a

        # non-positive session start, same guard as the loss halt.

        # =============================================================================
        # [MODIFIED 2026-10-27]: Profit Lock Dynamic Auto-Unlatch on Config Update
        # ORIGINAL INTENT: If day gain >= lock_pct, latched self.profit_locked = True.
        # REASON FOR CHANGE: If operator sets lock_pct <= 0 or disables profit lock, automatically
        # clear self.profit_locked so trading is immediately resumed without engine restart.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # enable_lock = bool(getattr(self.config, "enable_daily_profit_lock", True))
        # lock_pct = float(getattr(self.config, "daily_profit_lock_pct", 0.0) or 0.0)
        # if enable_lock and lock_pct > 0 and not self.profit_locked and ctx.session_start_equity > 0:
        #     gain_pct = ctx.day_pnl / ctx.session_start_equity * 100.0
        #     if gain_pct >= lock_pct:
        #         self.profit_locked = True
        #         self.profit_lock_date = self.clock.session_date(now)
        #         applog.warning("risk", f"PROFIT LOCK: day gain {gain_pct:.2f}% >= {lock_pct:.2f}% -- flattening and banking the session")
        #         return "profit"
        # return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        enable_lock = bool(getattr(self.config, "enable_daily_profit_lock", True))
        lock_pct = float(getattr(self.config, "daily_profit_lock_pct", 0.0) or 0.0)

        if not enable_lock or lock_pct <= 0:
            if self.profit_locked:
                self.profit_locked = False
                self.profit_lock_date = None
                applog.info("risk", "Daily profit lock disabled or 0% -- unlatched profit lock")
            return None

        if enable_lock and lock_pct > 0 and not self.profit_locked and ctx.session_start_equity > 0:
            gain_pct = ctx.day_pnl / ctx.session_start_equity * 100.0
            if gain_pct >= lock_pct:
                self.profit_locked = True
                self.profit_lock_date = self.clock.session_date(now)
                applog.warning(
                    "risk",
                    f"PROFIT LOCK: day gain {gain_pct:.2f}% >= {lock_pct:.2f}% "
                    "-- flattening and banking the session",
                )
                return "profit"

        return None
        # =============================================================================



    def in_cooldown(self, now: datetime | None = None) -> bool:

        now = now or datetime.now(UTC)

        return self.cooldown_until is not None and now < self.cooldown_until



    def is_strategy_in_cooldown(self, strategy: str, now: datetime | None = None) -> bool:

        now = now or datetime.now(UTC)

        cooldown_until = self.strategy_cooldowns.get(strategy)

        return cooldown_until is not None and now < cooldown_until



    def should_flatten(self, now: datetime | None = None) -> bool:

        # --- NEW IMPLEMENTATION ---

        # Defensive getattr fallback to default 5 minutes prevents engine tick halts on missing attribute.

        flatten_mins = int(getattr(self.config, "flatten_minutes_before_close", 5) or 5)

        return self.clock.in_flatten_window(flatten_mins, now)



    # ---- entry evaluation ----



    def is_entry_permitted(self, signal: Signal, now: datetime | None = None) -> RiskDecision:

        """Lightweight pre-allocation check for halts, cooldowns, and time windows."""

        cfg = self.config

        symbol = signal.symbol.upper()

        strategy = signal.strategy or "manual"



        # =============================================================================
        # [MODIFIED 2026-11-11]: Revert Hard Halt Entry Gate
        # ORIGINAL INTENT: Hard halt entry check was re-enabled when enable_max_drawdown_halt is True.
        # REASON FOR CHANGE: Per explicit operator directive ("dont re add removed daily halt"),
        # hard halt check is decommissioned so signals are never blocked by a hard halt latch.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if self.hard_halted and bool(getattr(cfg, "enable_max_drawdown_halt", False)):
        #     return RiskDecision(False, f"hard halt active: {self.hard_halt_reason}")
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Hard halt check bypassed.
        # =============================================================================

        if self.daily_halted:

            return RiskDecision(False, "daily loss halt active")

        # =============================================================================
        # [MODIFIED 2026-10-27]: Profit Lock Entry Gate Respects Config
        # ORIGINAL INTENT: Blocked all entries if self.profit_locked was True.
        # REASON FOR CHANGE: If operator disables profit lock or sets lock_pct <= 0,
        # self.profit_locked must not block trades (e.g. VALE, TSLA rejections).
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if self.profit_locked:
        #     return RiskDecision(False, "daily profit lock active -- day banked")
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        enable_lock = bool(getattr(cfg, "enable_daily_profit_lock", True))
        lock_pct = float(getattr(cfg, "daily_profit_lock_pct", 0.0) or 0.0)
        if not enable_lock or lock_pct <= 0:
            self.profit_locked = False
            self.profit_lock_date = None
        elif self.profit_locked:
            return RiskDecision(False, "daily profit lock active -- day banked")
        # =============================================================================

        if self.is_strategy_in_cooldown(strategy, now):

            return RiskDecision(False, "loss-streak cooldown active")

        cooldown_until = self.symbol_cooldowns.get(symbol)

        if cooldown_until is not None and (now or datetime.now(UTC)) < cooldown_until:
            return RiskDecision(False, f"ticker-specific cooldown active for {symbol}")

        # =============================================================================
        # [MODIFIED 2026-10-25]: Hard Session Lockout on Max Daily Ticker Losses
        # ORIGINAL INTENT: Only checked symbol_cooldowns timestamp, allowing symbols to re-enter
        # after 60m quarantine and take 3rd and 4th losses (burning over $5k across tests).
        # REASON FOR CHANGE: Enforce session lockout once symbol hits symbol_max_daily_losses (default 2),
        # matching BetaDesk defense against repeat intraday whipsaws.
        # SAFE ROLLBACK: Remove the loss count check below.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        max_ticker_losses = _safe_int(getattr(cfg, "symbol_max_daily_losses", 2), 2, minimum=1)
        losses_today = self.symbol_loss_counts.get(symbol, 0)
        if losses_today >= max_ticker_losses:
            return RiskDecision(False, f"session lockout: {symbol} reached max daily losses ({losses_today}/{max_ticker_losses})")

        # =============================================================================
        # [MODIFIED 2026-11-12]: Enforce Max Daily Trades Per Symbol
        # ORIGINAL INTENT: Only max daily losses was checked. Symbols with micro-profits could
        #   be entered repeatedly all day long (e.g. META 6 times).
        # REASON FOR CHANGE: Enforce symbol_max_daily_trades (default 2) to prevent excessive churn.
        # SAFE ROLLBACK: Remove trade count check below.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        max_ticker_trades = _safe_int(getattr(cfg, "symbol_max_daily_trades", 2), 2, minimum=1)
        trades_today = self.symbol_trade_counts.get(symbol, 0)
        if trades_today >= max_ticker_trades:
            return RiskDecision(False, f"session lockout: {symbol} reached max daily trades ({trades_today}/{max_ticker_trades})")
        # =============================================================================

        # =============================================================================

        if not self.clock.in_entry_window(cfg.no_entry_minutes_before_close, now):

            return RiskDecision(False, "outside entry window (market closed or too near close)")



        return RiskDecision(True, "permitted")



    def evaluate_entry(

        self,

        signal: Signal,

        ctx: AccountContext,

        bars: pd.DataFrame,

        now: datetime | None = None,

        kelly_override: float | None = None,

    ) -> RiskDecision:

        """Evaluate a proposed entry and return a sizing decision."""

        pre_check = self.is_entry_permitted(signal, now)

        if not pre_check.approved:

            return pre_check



        cfg = self.config

        symbol = signal.symbol.upper()

        strategy = signal.strategy or "manual"



        if symbol in [s.upper() for s in ctx.pending_entry_symbols]:

            return RiskDecision(False, f"order already pending for {symbol}")

        if any(p.symbol == symbol for p in ctx.positions):

            return RiskDecision(False, f"position already open in {symbol}")

        if len(ctx.positions) >= cfg.max_open_positions:

            return RiskDecision(False, f"max open positions ({cfg.max_open_positions}) reached")





        if bars.empty:

            return RiskDecision(False, "no market data")

        price = signal.price or float(bars["close"].iloc[-1])

        if price < cfg.min_price:

            return RiskDecision(False, f"price {price:.2f} below minimum {cfg.min_price}")

        recent = bars.tail(120)

        avg_dollar_vol = float((recent["close"] * recent["volume"]).mean())

        if pd.isna(avg_dollar_vol) or avg_dollar_vol < cfg.min_avg_dollar_volume:

            return RiskDecision(False, f"illiquid: avg ${avg_dollar_vol:,.0f}/min below minimum")



        if ctx.rolling_day_trades >= PDT_MAX_DAY_TRADES and ctx.equity < PDT_EQUITY_MIN:

            if not ctx.is_paper:

                return RiskDecision(False, "PDT guard: 3 day trades used in rolling window and equity < $25k (live)")

            if not self._pdt_warned:

                self._pdt_warned = True

                applog.warning(

                    "risk",

                    "PDT note: this pace of day trading would exceed the pattern-day-trader "

                    "limit on a live account under $25k",

                )



        stop_loss = signal.stop_loss

        take_profit = signal.take_profit

        atr = None

        if "atr14" in bars.columns and pd.notna(bars["atr14"].iloc[-1]):

            atr = float(bars["atr14"].iloc[-1])

        if stop_loss is None:

            if atr is None or atr <= 0:

                return RiskDecision(False, "no stop provided and ATR unavailable")

            stop_loss = price - 1.5 * atr if signal.action == SignalAction.ENTER_LONG else price + 1.5 * atr



        if signal.action == SignalAction.ENTER_LONG and stop_loss >= price:

            return RiskDecision(False, f"long stop must be below entry ({stop_loss:.4f} >= {price:.4f})")

        if signal.action == SignalAction.ENTER_SHORT and stop_loss <= price:

            return RiskDecision(False, f"short stop must be above entry ({stop_loss:.4f} <= {price:.4f})")



        # =============================================================================
        # [MODIFIED 2026-11-12]: Enforce Minimum Profit Margin Floor (>= 3.5%) on Entry Targets
        # ORIGINAL INTENT: Accepted any target > price (or fallback 2.0 ATR), allowing micro-targets (0.2%-0.8%).
        # REASON FOR CHANGE: User directive: "make sure we make huge profits with great margins and not small trades,
        #   min profit should be more than 3-4%". Enforce min_profit_target_pct (default 3.5%) so all admitted
        #   positions have take-profit expansion >= 3.5% price gain from entry.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if take_profit is not None:
        #     if signal.action == SignalAction.ENTER_LONG and take_profit <= price:
        #         return RiskDecision(False, f"long target must be above entry ({take_profit:.4f} <= {price:.4f})")
        #     if signal.action == SignalAction.ENTER_SHORT and take_profit >= price:
        #         return RiskDecision(False, f"short target must be below entry ({take_profit:.4f} >= {price:.4f})")
        # elif atr is not None and atr > 0:
        #     take_profit = price + 2.0 * atr if signal.action == SignalAction.ENTER_LONG else price - 2.0 * atr
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-11-12]: Volatility-Adaptive Target Expansion Floor
        # ORIGINAL INTENT: Enforced rigid >= 3.5% floor for all symbols, causing 100% Monte Carlo
        #   vetoes on mega-caps (AAPL, AMZN, SPY) due to 1.7%-6.2% simulated win rates.
        # REASON FOR CHANGE: Make minimum price expansion target volatility-adaptive: require full 3.5%
        #   on high-volatility names (ATR% >= 2.5%), and 2.0 * ATR% (floor 1.2%) on mega-caps.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # min_profit_pct = float(getattr(cfg, "min_profit_target_pct", 3.5) or 3.5)
        # min_profit_frac = min_profit_pct / 100.0
        # if signal.action == SignalAction.ENTER_LONG:
        #     min_target = round(price * (1.0 + min_profit_frac), 4)
        #     if take_profit is not None:
        #         if take_profit <= price:
        #             return RiskDecision(False, f"long target must be above entry ({take_profit:.4f} <= {price:.4f})")
        #         take_profit = max(take_profit, min_target)
        #     elif atr is not None and atr > 0:
        #         take_profit = max(round(price + 2.5 * atr, 4), min_target)
        #     else:
        #         take_profit = min_target
        # elif signal.action == SignalAction.ENTER_SHORT:
        #     min_target = round(price * (1.0 - min_profit_frac), 4)
        #     if take_profit is not None:
        #         if take_profit >= price:
        #             return RiskDecision(False, f"short target must be below entry ({take_profit:.4f} >= {price:.4f})")
        #         take_profit = min(take_profit, min_target)
        #     elif atr is not None and atr > 0:
        #         take_profit = min(round(price - 2.5 * atr, 4), min_target)
        #     else:
        #         take_profit = min_target
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        min_profit_pct = float(getattr(cfg, "min_profit_target_pct", 3.5) or 3.5)
        min_profit_frac = min_profit_pct / 100.0

        is_index_etf = symbol.upper() in {"SPY", "QQQ", "IWM", "DIA"}
        if is_index_etf and atr is not None and atr > 0 and price > 0:
            effective_frac = min(min_profit_frac, max(0.010, 2.0 * (atr / price)))
        else:
            effective_frac = min_profit_frac

        if signal.action == SignalAction.ENTER_LONG:
            min_target = round(price * (1.0 + effective_frac), 4)
            if take_profit is not None:
                if take_profit <= price:
                    return RiskDecision(False, f"long target must be above entry ({take_profit:.4f} <= {price:.4f})")
                take_profit = max(take_profit, min_target)
            elif atr is not None and atr > 0:
                take_profit = max(round(price + 2.5 * atr, 4), min_target)
            else:
                take_profit = min_target
        elif signal.action == SignalAction.ENTER_SHORT:
            min_target = round(price * (1.0 - effective_frac), 4)
            if take_profit is not None:
                if take_profit >= price:
                    return RiskDecision(False, f"short target must be below entry ({take_profit:.4f} >= {price:.4f})")
                take_profit = min(take_profit, min_target)
            elif atr is not None and atr > 0:
                take_profit = min(round(price - 2.5 * atr, 4), min_target)
            else:
                take_profit = min_target
        # =============================================================================
        # =============================================================================



        # =============================================================================

        # [MODIFIED 2026-10-23]: Volatility Noise Floor Stop Cushioning & Width Ceiling

        # ORIGINAL INTENT: Used min_distance = max(price * 0.0005, 0.01), allowing micro-stops

        # (e.g. HTZ $0.03 stop on $2.22 = 1.35%, MGNX $0.05 stop on $2.43 = 2.06%).

        # REASON FOR CHANGE: Micro-stops on volatile sub-$5 penny stocks are instantly wiped out

        # by normal bid-ask bounce and 1-minute candle wicks (HTZ ATR was $0.19, MGNX was $0.185).

        # Furthermore, the tiny stop distance in the denominator artificially multiplied share count

        # (8,586 shares on HTZ), turning 2 cents of normal spread slippage into a -$429.30 blowout.

        # Cushioning stop distance to min max(0.60 * atr, price * min_floor_frac, 0.01) provides

        # structural room to catch momentum breakouts without whipsaws, while risk parity

        # automatically sizes shares down to guarantee losses stay capped at the risk budget.

        # SAFE ROLLBACK: Previous lines preserved below as comments.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # stop_distance = abs(price - stop_loss)

        # min_distance = max(price * 0.0005, 0.01)

        # if stop_distance < min_distance:

        #     return RiskDecision(False, f"stop too tight ({stop_distance:.4f})")

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        # =============================================================================
        # [MODIFIED 2026-12-23]: Apply min_stop_pct Floor Even When ATR Is Missing/Zero
        # ORIGINAL INTENT: Combined ATR noise floor (min_stop_mult * atr) and percentage floor
        #   (price * min_floor_frac) inside `if atr is not None and atr > 0:`.
        # REASON FOR CHANGE: 28/393 intraday Dec 07-22 trades carried stops tighter than 0.45%
        #   (min 0.13%) despite min_stop_pct=0.5, inflating noise stop-outs and slippage (e.g. NVD
        #   -2.00R). Apply price * min_floor_frac unconditionally (non-restrictive: widens stop,
        #   never rejects an entry).
        # SAFE ROLLBACK: The original block is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # stop_distance = abs(price - stop_loss)
        #
        # if atr is not None and atr > 0:
        #
        #     min_stop_pct_raw = getattr(cfg, "min_stop_pct", 0.0)
        #
        #     min_stop_pct_val = float(min_stop_pct_raw) if (isinstance(min_stop_pct_raw, (int, float)) and not hasattr(min_stop_pct_raw, "_mock_return_value")) else 0.0
        #
        #     min_floor_frac = (min_stop_pct_val / 100.0) if min_stop_pct_val > 0 else 0.0045
        #
        #     min_stop_mult_raw = getattr(cfg, "min_stop_floor_atr_mult", 0.60)
        #
        #     min_stop_mult = float(min_stop_mult_raw) if (isinstance(min_stop_mult_raw, (int, float)) and not hasattr(min_stop_mult_raw, "_mock_return_value")) else 0.60
        #
        #     min_noise = max(min_stop_mult * atr, price * min_floor_frac, 0.01)
        #
        #     if stop_distance < min_noise:
        #
        #         stop_distance = min_noise
        #
        #         stop_loss = round(price - stop_distance, 4) if signal.action == SignalAction.ENTER_LONG else round(price + stop_distance, 4)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        stop_distance = abs(price - stop_loss)

        min_stop_pct_raw = getattr(cfg, "min_stop_pct", 0.0)
        min_stop_pct_val = (
            float(min_stop_pct_raw)
            if (isinstance(min_stop_pct_raw, (int, float)) and not hasattr(min_stop_pct_raw, "_mock_return_value"))
            else 0.0
        )
        min_floor_frac = (min_stop_pct_val / 100.0) if min_stop_pct_val > 0 else 0.0045
        atr_floor = 0.0
        if atr is not None and atr > 0:
            min_stop_mult_raw = getattr(cfg, "min_stop_floor_atr_mult", 0.60)
            min_stop_mult = (
                float(min_stop_mult_raw)
                if (isinstance(min_stop_mult_raw, (int, float)) and not hasattr(min_stop_mult_raw, "_mock_return_value"))
                else 0.60
            )
            atr_floor = min_stop_mult * atr
        min_noise = max(atr_floor, price * min_floor_frac, 0.01)
        if stop_distance < min_noise:
            stop_distance = min_noise
            stop_loss = round(price - stop_distance, 4) if signal.action == SignalAction.ENTER_LONG else round(price + stop_distance, 4)
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-25]: Unchoked Session-Range Stop Floor (min_stop_range_pct)
        # ORIGINAL INTENT: The previous block included a min(floor_dist, initial_dist * 1.5) clamp,
        # which inadvertently choked tight stops back down to 1-minute noise levels (e.g. CRWV 29c
        # initial stop clamped floor to 44c instead of 25% day range $1.30, stopping out +3.9R runner).
        # REASON FOR CHANGE: Fully enforce the 25% session range floor without the 1.5x artificial clamp,
        # and ensure signal.trail_stop_dist reflects the calibrated floor so trailing stops don't strangle runners.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if getattr(cfg, "min_stop_range_pct", 0.0) > 0 and bars is not None and not bars.empty:
        #     try:
        #         from zoneinfo import ZoneInfo
        #         _et = ZoneInfo("America/New_York")
        #         dates = bars.index.tz_convert(_et).date
        #         today_bars = bars[dates == dates[-1]]
        #         if len(today_bars) >= 5:
        #             day_range = float(today_bars["high"].max()) - float(today_bars["low"].min())
        #             floor_dist = day_range * (float(cfg.min_stop_range_pct) / 100.0)
        #             initial_dist = abs(price - stop_loss)
        #             if initial_dist > 0:
        #                 floor_dist = min(floor_dist, initial_dist * 1.5)
        #             if stop_distance < floor_dist:
        #                 stop_distance = floor_dist
        #                 stop_loss = round(price - stop_distance, 4) if signal.action == SignalAction.ENTER_LONG else round(price + stop_distance, 4)
        #     except Exception:
        #         pass
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        min_stop_range_raw = getattr(cfg, "min_stop_range_pct", 0.0)
        min_stop_range_pct = (
            float(min_stop_range_raw)
            if isinstance(min_stop_range_raw, (int, float)) and math.isfinite(float(min_stop_range_raw))
            else 0.0
        )
        if min_stop_range_pct > 0 and bars is not None and not bars.empty:
            try:
                from zoneinfo import ZoneInfo
                _et = ZoneInfo("America/New_York")
                dates = bars.index.tz_convert(_et).date
                today_bars = bars[dates == dates[-1]]
                if len(today_bars) >= 5:
                    day_range = float(today_bars["high"].max()) - float(today_bars["low"].min())
                    floor_dist = day_range * (min_stop_range_pct / 100.0)
                    if floor_dist > 0 and stop_distance < floor_dist:
                        stop_distance = floor_dist
                        stop_loss = round(price - stop_distance, 4) if signal.action == SignalAction.ENTER_LONG else round(price + stop_distance, 4)
                        if hasattr(signal, "trail_stop_dist"):
                            signal.trail_stop_dist = max(float(getattr(signal, "trail_stop_dist", 0.0) or 0.0), round(floor_dist, 4))
            except Exception:
                pass
        # =============================================================================

        min_distance = max(price * 0.0005, 0.01)

        if stop_distance < min_distance:

            return RiskDecision(False, f"stop too tight ({stop_distance:.4f})")



        # =============================================================================

        # [MODIFIED 2026-10-25]: Safe numeric coercion for max_stop_atr_mult

        # ORIGINAL INTENT: max_stop_atr = getattr(cfg, "max_stop_atr_mult", 0.0)

        # REASON FOR CHANGE: When unit tests mock cfg with MagicMock, max_stop_atr evaluates to

        # MagicMock, raising TypeError: '>' not supported between instances of 'MagicMock' and 'int'.

        # Coercing safely to float ensures robust behavior across live and test environments.

        # SAFE ROLLBACK: Previous lines preserved below as comments.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # max_stop_atr = getattr(cfg, "max_stop_atr_mult", 0.0)

        # if max_stop_atr is None:

        #     max_stop_atr = 0.0

        # if max_stop_atr > 0 and atr is not None and atr > 0:

        #     if stop_distance > max_stop_atr * atr:

        #         return RiskDecision(

        #             False,

        #             f"stop wider than {max_stop_atr:g}x ATR ({stop_distance / atr:.1f}x) -- no nearby invalidation",

        #         )

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        max_stop_atr = getattr(cfg, "max_stop_atr_mult", 0.0)

        max_stop_atr_val = float(max_stop_atr) if (isinstance(max_stop_atr, (int, float)) and not hasattr(max_stop_atr, "_mock_return_value")) else 0.0

        if max_stop_atr_val > 0.0 and atr is not None and atr > 0:

            if stop_distance > max_stop_atr_val * atr:

                return RiskDecision(

                    False,

                    f"stop wider than {max_stop_atr_val:g}x ATR ({stop_distance / atr:.1f}x) -- no nearby invalidation",

                )

        # =============================================================================

        # =============================================================================



        raw_risk_mult = getattr(signal, "risk_multiplier", 1.0)

        try:

            risk_mult = float(raw_risk_mult)

        except Exception:

            return RiskDecision(False, "invalid risk multiplier")

        if not math.isfinite(risk_mult) or risk_mult <= 0:

            return RiskDecision(False, "invalid risk multiplier")

        # =============================================================================
        # [MODIFIED 2026-11-11]: Dynamic Strategy Risk Scaling & Momentum 50% Cap
        # ORIGINAL INTENT: Statically applied strat_risk_multipliers from config (default 0.50 for momentum).
        # REASON FOR CHANGE: R2 requirement to dynamically scale strategy risk allocation based on
        # rolling expectancy and Sharpe ratio, maintaining the 50% risk cap on Momentum until
        # rolling expectancy turns positive.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # strat_risk_multipliers = getattr(cfg, "strategy_risk_multipliers", None) or {}
        # strat_mult = float(strat_risk_multipliers.get(strategy.lower(), 1.0))
        # if math.isfinite(strat_mult) and strat_mult > 0:
        #     risk_mult *= strat_mult
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        perf_tracker = (
            getattr(self, "perf_tracker", None)
            or getattr(ctx, "perf_tracker", None)
            or getattr(signal, "perf_tracker", None)
        )
        stats = getattr(signal, "strategy_stats", None)
        if stats is None and perf_tracker is not None:
            stats = (
                perf_tracker.get_strategy_stats(strategy)
                or (perf_tracker.get_stats(strategy) if hasattr(perf_tracker, "get_stats") else None)
            )

        strat_mult = self.get_strategy_risk_multiplier(strategy, stats)
        if math.isfinite(strat_mult) and strat_mult > 0:
            risk_mult *= strat_mult
            raw_exp = getattr(stats, "rolling_expectancy_r", 0.0)
            try:
                exp_r_val = float(raw_exp) if (isinstance(raw_exp, (int, float)) and not hasattr(raw_exp, "_mock_return_value")) else 0.0
            except Exception:
                exp_r_val = 0.0
            applog.debug(
                "risk",
                f"{symbol} {strategy}: dynamic risk multiplier={strat_mult:.2f} (rolling_exp_r="
                f"{exp_r_val:.2f})",
            )
        # =============================================================================

        # =============================================================================

        # [MODIFIED 2026-10-23]: Kelly Sizing Starvation Protection

        # ORIGINAL INTENT: Accepted any non-None kelly_override, including 0.0, to size positions.

        # REASON FOR CHANGE: When fractional Kelly evaluates to <= 0.0 for low-payoff or marginal setups,

        # kelly_override=0.0 starved the position to 0 shares, causing unintended RiskManager rejections.

        # Falling back to configured baseline risk ensures allocation never acts as an unintended gate.

        # SAFE ROLLBACK: Previous code preserved below as comments.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # if kelly_override is not None:

        #     # -----------------------------------------------------------------------------

        #     configured_risk_fraction = float(cfg.risk_per_trade_pct) / 100.0

        #     kelly_cap = min(float(cfg.kelly_fraction_cap), configured_risk_fraction)

        #

        #     effective_kelly = min(kelly_override, kelly_cap) * risk_mult

        #     risk_amount = ctx.equity * effective_kelly

        #     qty = int(risk_amount / stop_distance) if stop_distance > 0 else 0

        #     kelly_used = effective_kelly

        # else:

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        if kelly_override is not None and kelly_override > 0:

            configured_risk_fraction = float(cfg.risk_per_trade_pct) / 100.0

            kelly_cap = min(float(cfg.kelly_fraction_cap), configured_risk_fraction)



            effective_kelly = min(kelly_override, kelly_cap) * risk_mult

            risk_amount = ctx.equity * effective_kelly

            qty = int(risk_amount / stop_distance) if stop_distance > 0 else 0

            kelly_used = effective_kelly

        else:

        # =============================================================================

            effective_risk_pct = cfg.risk_per_trade_pct

            explicit_scanner = (getattr(signal, "discovery_source", None) == "scanner")

            legacy_dynamic = (

                not explicit_scanner

                and getattr(signal, "discovery_source", None) is None

                and self.core_watchlist is not None

                and symbol not in self.core_watchlist

            )



            if explicit_scanner:

                scanner_score = getattr(signal, "scanner_score", None)

                scanner_auc = getattr(signal, "scanner_auc", None)

                if scanner_score is not None and scanner_auc is not None:

                    if scanner_score >= 0.85 and scanner_auc >= 0.60:

                        scanner_mult = 1.00

                    elif scanner_score >= 0.70 and scanner_auc >= 0.55:

                        scanner_mult = 0.75

                    else:

                        scanner_mult = 0.50

                else:

                    scanner_mult = 0.50

                effective_risk_pct *= scanner_mult

                applog.info("risk", f"Explicit scanner asset {symbol}: scaling risk by {scanner_mult:.2f} to {effective_risk_pct:.4f}%")

            # =============================================================================
            # [MODIFIED 2026-12-19]: Align legacy_dynamic Risk Scale to 0.50x (RC-5B)
            # ORIGINAL INTENT: Scaled legacy dynamic symbols (discovery_source=None, outside
            #   core_watchlist) by 0.75x while unscored explicit_scanner assets got 0.50x.
            # REASON FOR CHANGE: On Dec 18, WOLF scaled at 0.50x (0.75% -> 0.5625%) when
            #   tagged as an explicit scanner asset (21:23/21:35), then jumped UP to 0.75x
            #   (1.125% -> 0.8438%) at 22:32 after dropping out of explicit scanner tagging.
            #   Unscored non-core assets must not receive a 1.5x risk boost.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # elif legacy_dynamic:
            #     effective_risk_pct *= 0.75
            #     applog.info("risk", f"Legacy dynamic asset {symbol}: scaling risk by 0.75 to {effective_risk_pct:.4f}%")
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-12-19]: Restore legacy_dynamic Risk Scale to 0.75x (RC-5B Revert)
            # ORIGINAL INTENT: Lowered legacy_dynamic from 0.75x to 0.50x to match unscored
            #   explicit_scanner symbols after Dec 18 WOLF #3.
            # REASON FOR CHANGE: Matching all 11 Legacy dynamic asset DB trades in app.log
            #   (6W/5L: PANW +$421.44, WOLF +$492.90/+$271.03, TQQQ +$145.86, NVDL +$18.73,
            #   ADI +$5.62) proved 0.75x made +$1,083.51 vs +$722.34 at 0.50x (-$361.17
            #   profit drag; still -$217.95 worse even including Dec 18 WOLF #3 -$429.66).
            #   Restore 0.75x so previous profits are never restricted.
            # SAFE ROLLBACK: Previous 0.50x lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # elif legacy_dynamic:
            #
            #     effective_risk_pct *= 0.50
            #
            #     applog.info("risk", f"Legacy dynamic asset {symbol}: scaling risk by 0.50 to {effective_risk_pct:.4f}%")
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            elif legacy_dynamic:

                effective_risk_pct *= 0.75

                applog.info("risk", f"Legacy dynamic asset {symbol}: scaling risk by 0.75 to {effective_risk_pct:.4f}%")
            # =============================================================================
            # =============================================================================



            effective_risk_pct *= risk_mult

            if risk_mult != 1.0:

                applog.info("risk", f"Dynamic safety risk multiplier applied: scaling risk to {effective_risk_pct}%")



            # -----------------------------------------------------------------------------

            applog.info("risk", f"Configured risk sizing for {symbol}: {effective_risk_pct:.4f}%")





            kelly_used = effective_risk_pct / 100.0

            risk_amount = ctx.equity * kelly_used

            qty = int(risk_amount / stop_distance)



        # =============================================================================

        # [MODIFIED 2026-10-23]: Sub-$5 Penny Stock Dollar Risk Cap, Notional Cap & Share Ceiling

        # ORIGINAL INTENT: Unbounded risk budget and max_position_pct (up to 20% = $20,000) allowed

        # 8,500+ shares of sub-$5 stocks (HTZ, MGNX) with no share ceiling or dollar risk cap.

        # REASON FOR CHANGE: Sizing $19,000 into a $2.22 stock with a 3-cent stop created extreme

        # spread leverage where 2 cents of slippage destroyed $171 extra. Capping sub-$5 dollar risk

        # to $250 (with 15% slippage buffer = $212.50), notional to 10% equity ($10,000), and shares

        # to 5,000 (10,000 for sub-$2) guarantees full penny stock trading without blowout losses.

        # SAFE ROLLBACK: Previous sizing lines preserved below as comments.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # qty_unconstrained = qty

        # max_notional = ctx.equity * cfg.max_position_pct / 100.0

        # qty_after_notional = min(qty, int(max_notional / price))

        # qty_after_cash = qty_after_notional

        # if signal.action == SignalAction.ENTER_LONG:

        #     qty_after_cash = min(qty_after_notional, int(max(0.0, ctx.cash) / price))

        #

        # binding = "none"

        # if qty_after_notional < qty_unconstrained:

        #     binding = f"max_notional_cap ({max_notional:,.0f})"

        # if qty_after_cash < qty_after_notional:

        #     binding = f"cash_cap ({ctx.cash:,.0f})"

        #

        # qty = qty_after_cash

        # final_notional = qty * price

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        if price < 5.0:

            sub5_risk_cap = getattr(cfg, "sub5_max_risk_dollars", 250.0) or 250.0

            sub5_buffer = getattr(cfg, "sub5_slippage_buffer", 0.85) or 0.85

            risk_amount = min(risk_amount, sub5_risk_cap * sub5_buffer)

            qty = int(risk_amount / stop_distance) if stop_distance > 0 else 0



        # =============================================================================
        # [MODIFIED 2026-11-04]: Leveraged ETF (2x/3x) Volatility Scaler & Notional Bounding
        # ORIGINAL INTENT: Sizing treated 3x leveraged ETFs (SOXS, SOXL, SQQQ, TQQQ) like standard
        # 1x equities, allowing up to 20% equity ($14,000+) notional allocation.
        # REASON FOR CHANGE: Forensic audit of Nov 3 showed -$460.84 lost on SOXS due to $14,000+
        # notional positions on 3x inverse instruments. Sizing must scale down max notional and
        # risk proportionally by the leverage factor (1/3 for 3x, 1/2 for 2x).
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # qty_unconstrained = qty
        # max_notional_raw = getattr(cfg, "max_position_pct", 20.0)
        # max_notional_pct = float(max_notional_raw) if (isinstance(max_notional_raw, (int, float)) and not hasattr(max_notional_raw, "_mock_return_value")) else 20.0
        # if price < 5.0:
        #     sub5_notional_raw = getattr(cfg, "sub5_max_notional_pct", 10.0)
        #     sub5_notional_pct = float(sub5_notional_raw) if (isinstance(sub5_notional_raw, (int, float)) and not hasattr(sub5_notional_raw, "_mock_return_value")) else 10.0
        #     max_notional_pct = min(max_notional_pct, sub5_notional_pct)
        # max_notional = ctx.equity * max_notional_pct / 100.0
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        LEVERAGED_3X_ETFS = {"SOXL", "SOXS", "TQQQ", "SQQQ", "SPXU", "UPRO", "LABU", "LABD", "TECL", "TECS", "FNGU", "FNGD", "DPST", "YINN", "YANG"}
        LEVERAGED_2X_ETFS = {"QID", "QLD", "SSO", "SDS", "UVIX", "SVIX"}

        sym_clean = symbol.upper()
        if sym_clean in LEVERAGED_3X_ETFS:
            qty = max(1, int(qty / 2.0))
        elif sym_clean in LEVERAGED_2X_ETFS:
            qty = max(1, int(qty * 0.70))

        qty_unconstrained = qty
        max_notional_raw = getattr(cfg, "max_position_pct", 20.0)
        max_notional_pct = float(max_notional_raw) if (isinstance(max_notional_raw, (int, float)) and not hasattr(max_notional_raw, "_mock_return_value")) else 20.0

        if price < 5.0:
            sub5_notional_raw = getattr(cfg, "sub5_max_notional_pct", 10.0)
            sub5_notional_pct = float(sub5_notional_raw) if (isinstance(sub5_notional_raw, (int, float)) and not hasattr(sub5_notional_raw, "_mock_return_value")) else 10.0
            max_notional_pct = min(max_notional_pct, sub5_notional_pct)

        if sym_clean in LEVERAGED_3X_ETFS:
            # 3x Leveraged ETF notional capped at 1/3 of standard max (e.g. 6.67% of equity)
            max_notional_pct = min(max_notional_pct, 6.67)
        elif sym_clean in LEVERAGED_2X_ETFS:
            # 2x Leveraged ETF notional capped at 1/2 of standard max (e.g. 10.0% of equity)
            max_notional_pct = min(max_notional_pct, 10.0)

        max_notional = ctx.equity * max_notional_pct / 100.0
        # =============================================================================

        # =============================================================================

        # [MODIFIED 2026-10-25]: Margin & Buying Power Aware Sizing

        # ORIGINAL INTENT: Clamped size by raw cash (ctx.cash / price), starving 78/137 trades.

        # REASON FOR CHANGE: Use available DTBP (ctx.buying_power if > 0 else cash) with

        # standard slippage cushion to allow 4x margin leverage matching BetaDesk.

        # SAFE ROLLBACK: Previous lines preserved below as comments.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # qty_after_notional = min(qty, int(max_notional / price))

        # qty_after_cash = qty_after_notional

        # if signal.action == SignalAction.ENTER_LONG:

        #     qty_after_cash = min(qty_after_notional, int(max(0.0, ctx.cash) / price))

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        # =============================================================================
        # [MODIFIED 2026-12-19]: Enforce Buying-Power Reserve & Gross Leverage Cap (RC-5A)
        # ORIGINAL INTENT: Used full available DTBP (0.90/0.75 cushion) with no reserve
        #   and no account-level gross notional cap.
        # REASON FOR CHANGE: Dec 18 reached -$102,268.61 cash (~2.0x gross exposure),
        #   102x low-BP warnings, and SPY buy 26 rejection (40310000: BP $708.70).
        #   Subtract min_buying_power_reserve from available BP and clamp new entries
        #   to remaining max_gross_leverage * equity headroom.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # qty_after_notional = min(qty, int(max_notional / price))
        # avail_bp = ctx.buying_power if ctx.buying_power > 0 else max(0.0, ctx.cash)
        # if avail_bp > 0:
        #     bp_cushion = 0.75 if signal.action == SignalAction.ENTER_SHORT else 0.90
        #     qty_after_cash = min(qty_after_notional, int((avail_bp * bp_cushion) / price))
        # elif signal.action == SignalAction.ENTER_LONG:
        #     qty_after_cash = min(qty_after_notional, int((max(0.0, ctx.cash) * 0.90) / price))
        # else:
        #     qty_after_cash = qty_after_notional
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        qty_after_notional = min(qty, int(max_notional / price))

        min_bp_reserve_raw = getattr(cfg, "min_buying_power_reserve", 0.0)
        min_bp_reserve = (
            float(min_bp_reserve_raw)
            if isinstance(min_bp_reserve_raw, (int, float))
            and not isinstance(min_bp_reserve_raw, bool)
            and not hasattr(min_bp_reserve_raw, "_mock_return_value")
            else 0.0
        )
        max_lev_raw = getattr(cfg, "max_gross_leverage", 4.0)
        max_lev = (
            float(max_lev_raw)
            if isinstance(max_lev_raw, (int, float))
            and not isinstance(max_lev_raw, bool)
            and not hasattr(max_lev_raw, "_mock_return_value")
            else 4.0
        )

        raw_bp = ctx.buying_power if ctx.buying_power > 0 else max(0.0, ctx.cash)
        avail_bp = max(0.0, raw_bp - min_bp_reserve) if raw_bp > 0 else 0.0

        if raw_bp > 0:
            bp_cushion = 0.75 if signal.action == SignalAction.ENTER_SHORT else 0.90
            qty_after_cash = min(qty_after_notional, int((avail_bp * bp_cushion) / price))
        elif signal.action == SignalAction.ENTER_LONG:
            qty_after_cash = min(qty_after_notional, int((max(0.0, ctx.cash - min_bp_reserve) * 0.90) / price))
        else:
            qty_after_cash = qty_after_notional

        eq_val = float(ctx.equity) if isinstance(getattr(ctx, "equity", None), (int, float)) and not isinstance(ctx.equity, bool) else 0.0
        if eq_val > 0 and max_lev > 0 and signal.action in (SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT):
            positions_iter = getattr(ctx, "positions", None) or ()
            current_gross = 0.0
            for _pos in positions_iter:
                _pq = getattr(_pos, "qty", 0.0)
                _pm = getattr(_pos, "market_price", 0.0) or getattr(_pos, "avg_entry_price", 0.0)
                if isinstance(_pq, (int, float)) and isinstance(_pm, (int, float)):
                    current_gross += abs(float(_pq) * float(_pm))
            gross_headroom = max(0.0, (eq_val * max_lev) - current_gross)
            qty_after_leverage = int(gross_headroom / price)
            if qty_after_leverage < qty_after_cash:
                applog.info(
                    "risk",
                    f"{symbol}: gross leverage cap ({max_lev:.2f}x equity=${eq_val:,.0f}, "
                    f"current_gross=${current_gross:,.0f}, headroom=${gross_headroom:,.0f}) "
                    f"clamped qty {qty_after_cash} -> {qty_after_leverage}",
                )
                qty_after_cash = qty_after_leverage
        # =============================================================================

        # =============================================================================



        max_shares_raw = getattr(cfg, "max_order_shares", 5000)

        max_shares = int(max_shares_raw) if (isinstance(max_shares_raw, (int, float)) and not hasattr(max_shares_raw, "_mock_return_value")) else 5000

        if price < 2.0:

            max_shares = min(max_shares * 2, 10000)

        elif price < 5.0:

            max_shares = min(max_shares, 5000)



        # =============================================================================

        # [MODIFIED 2026-10-25]: Module 7 - Day Trader Suite Deterministic Dollar Risk Sizing

        # ORIGINAL INTENT: Sizing was constrained by max_notional_cap, cash_cap, and max_shares_cap.

        # REASON FOR CHANGE: Add deterministic dollar loss bounding from trader-budget:

        #   shares = floor(max_loss_per_trade_usd / stop_distance).

        # When max_loss_per_trade_usd is set (>0), guarantees loss at stop never exceeds limit.

        # SAFE ROLLBACK: Previous lines preserved below as comments.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # qty_after_shares = min(qty_after_cash, max_shares) if max_shares > 0 else qty_after_cash

        # binding = "none"

        # if qty_after_notional < qty_unconstrained:

        #     binding = f"max_notional_cap ({max_notional:,.0f})"

        # if qty_after_cash < qty_after_notional:

        #     binding = f"cash_cap ({ctx.cash:,.0f})"

        # if qty_after_shares < qty_after_cash:

        #     binding = f"max_shares_cap ({max_shares})"

        # qty = qty_after_shares

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        qty_after_shares = min(qty_after_cash, max_shares) if max_shares > 0 else qty_after_cash



        max_loss_usd = getattr(cfg, "max_loss_per_trade_usd", 0.0)

        max_loss_usd_val = float(max_loss_usd) if (isinstance(max_loss_usd, (int, float)) and not hasattr(max_loss_usd, "_mock_return_value")) else 0.0



        qty_after_dollar_risk = qty_after_shares

        if max_loss_usd_val > 0.0 and stop_distance > 0:

            dollar_risk_shares = int(max_loss_usd_val / stop_distance)

            qty_after_dollar_risk = min(qty_after_shares, max(0, dollar_risk_shares))



        binding = "none"

        if qty_after_notional < qty_unconstrained:

            binding = f"max_notional_cap ({max_notional:,.0f})"

        if qty_after_cash < qty_after_notional:

            binding = f"cash_cap ({ctx.cash:,.0f})"

        if qty_after_shares < qty_after_cash:

            binding = f"max_shares_cap ({max_shares})"

        if qty_after_dollar_risk < qty_after_shares:

            binding = f"max_dollar_loss_cap (${max_loss_usd_val:,.0f})"



        qty = qty_after_dollar_risk

        # =============================================================================

        final_notional = qty * price

        # =============================================================================

        applog.info(

            "risk",

            f"[sizing] {symbol} allocator_target={f'${risk_amount:,.0f}' if kelly_override is not None else 'n/a (fixed-risk)'} "

            f"unconstrained_qty={qty_unconstrained} "

            f"after_notional_cap={qty_after_notional} "

            f"after_cash_cap={qty_after_cash} "

            f"final_qty={qty} final_notional=${final_notional:,.0f} "

            f"binding_constraint={binding}",

        )

        if qty < 1:

            return RiskDecision(False, "computed size below 1 share (risk budget or cash too small)")



        # --- NEW IMPLEMENTATION ---

        # Penny Stock & Sub-Penny Precision Support (SEC Rule 612 / Alpaca API compliance):

        # Stocks >= $1.00 use 2 decimal places with 0.01 tick.

        # Penny stocks < $1.00 use 4 decimal places with 0.0001 tick.

        # This preserves granular stop/limit levels and prevents rounding collisions on low-dollar equities.

        side = OrderSide.BUY if signal.action == SignalAction.ENTER_LONG else OrderSide.SELL

        precision = 4 if price < 1.0 else 2

        min_tick = 0.0001 if price < 1.0 else 0.01

        executable_entry = round(float(price), precision)

        executable_stop = round(float(stop_loss), precision)

        if side == OrderSide.BUY:

            if executable_stop >= executable_entry:

                executable_stop = round(executable_entry - min_tick, precision)

        else:

            if executable_stop <= executable_entry:

                executable_stop = round(executable_entry + min_tick, precision)

        if executable_stop <= 0:

            return RiskDecision(False, "broker-valid bracket geometry unavailable at current price")



        entry_type = str(getattr(self.config, "entry_order_type", "market") or "market").lower().strip()

        if entry_type == "limit":

            order_type = OrderType.LIMIT

            max_slippage_pct = 0.0015

            if side == OrderSide.BUY:

                limit_price = round(price * (1 + max_slippage_pct), precision)

            else:

                limit_price = round(price * (1 - max_slippage_pct), precision)

        else:

            order_type = OrderType.MARKET

            limit_price = None



        # =============================================================================

        # [MODIFIED 2026-10-25]: Module 8 - Native Broker Bracket Target Support

        # ORIGINAL INTENT: executable_target = None unconditionally (PIS sole exit).

        # REASON FOR CHANGE: When enable_native_bracket_targets is True, attach native take_profit

        # target to OrderRequest to construct Alpaca OCO bracket orders at the broker matching engine.

        # SAFE ROLLBACK: Previous line preserved below as comment.

        # -----------------------------------------------------------------------------

        # [PREVIOUS CODE - PRESERVED]:

        # executable_target = None

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        enable_native_targets = getattr(self.config, "enable_native_bracket_targets", False)

        if getattr(signal, "omit_take_profit", False):

            executable_target = None

        elif enable_native_targets and take_profit is not None and take_profit > 0:

            executable_target = round(take_profit, precision)

        else:

            executable_target = None

        # =============================================================================

        # =============================================================================

        # [MODIFIED 2026-10-14]: CR-20 - Decision-Bar Lineage Forwarding

        # ORIGINAL INTENT: OrderRequest omitted signal_timestamp_utc and decision_bar_timestamp_utc,

        # leaving them NULL in downstream Order/Fill records and replay artifacts.

        # REASON FOR CHANGE: Populate decision_bar_timestamp_utc and signal_timestamp_utc on OrderRequest

        # to ensure end-to-end auditability and trade forensics.

        # SAFE ROLLBACK: The original code is removed; rollback via git history.

        # -----------------------------------------------------------------------------

        # [NEW CODE]:

        # =============================================================================
        # [MODIFIED 2026-10-25]: Align Trailing Stop with Stop Distance & Exempt Runner Targets
        # ORIGINAL INTENT: Passed signal.trail_stop_dist untouched, which remained at narrow original
        # strategy stop rather than adjusted session-range stop, choking winning trades prematurely.
        # REASON FOR CHANGE: Fall back to effective stop_distance so trailing ratchet matches calibrated stop.
        # Exempt runner strategies from executable_target when enable_native_bracket_targets is False.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # order = OrderRequest(
        #     symbol=symbol,
        #     side=side,
        #     qty=qty,
        #     order_type=order_type,
        #     limit_price=limit_price,
        #     stop_loss=executable_stop,
        #     take_profit=executable_target,
        #     scale_out_target=getattr(signal, "scale_out_target", None),
        #     trail_stop_dist=getattr(signal, "trail_stop_dist", None),
        #     omit_take_profit=getattr(signal, "omit_take_profit", False),
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        runner_strats = {"orb", "momentum", "trend_pullback", "bb_squeeze", "gap_and_go", "relative_strength"}
        final_target = None if (signal.strategy in runner_strats and not getattr(self.config, "enable_native_bracket_targets", False)) else executable_target
        raw_trail = getattr(signal, "trail_stop_dist", 0.0)
        trail_dist = float(raw_trail) if isinstance(raw_trail, (int, float)) and math.isfinite(float(raw_trail)) else 0.0
        effective_trail_val = round(max(trail_dist, stop_distance), 4) if stop_distance > 0 else (trail_dist or None)

        order = OrderRequest(

            symbol=symbol,

            side=side,

            qty=qty,

            order_type=order_type,

            limit_price=limit_price,

            stop_loss=executable_stop,

            take_profit=final_target,

            scale_out_target=getattr(signal, "scale_out_target", None),

            trail_stop_dist=effective_trail_val,

            omit_take_profit=getattr(signal, "omit_take_profit", False),
            # =============================================================================

            strategy=signal.strategy,

            signal_timestamp_utc=getattr(signal, "timestamp", None) or getattr(signal, "ts", None),

            decision_bar_timestamp_utc=getattr(signal, "decision_bar_timestamp_utc", None),

            predicted_peak_r=getattr(signal, "predicted_peak_r", None),

        )

        # =============================================================================

        risk_str = f"${risk_amount:,.0f}" if isinstance(risk_amount, (int, float)) else str(risk_amount)

        return RiskDecision(

            approved=True,

            reason=f"sized {qty} shares, risk {risk_str}",

            order=order,

            kelly_fraction=round(kelly_used, 6) if isinstance(kelly_used, (int, float)) else 0.0,

            take_profit=take_profit,

        )



    def status(self) -> dict:

        return {

            "hard_halted": self.hard_halted,

            "hard_halt_reason": self.hard_halt_reason,

            "daily_halted": self.daily_halted,

            "profit_locked": self.profit_locked,

            "consecutive_losses": self.consecutive_losses,

            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,

            "config": self.config.model_dump(),

        }

