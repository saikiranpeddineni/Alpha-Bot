"""Regression tests for 2026-12-23 forensic audit improvements.

Covers:
1. Reconciliation preserves partial-exit accumulators & immutable R across lot resync (AVGO race).
2. Observe-only EOD P&L drift warning fires when |drift| > $25 without halting.
3. TradeRecord telemetry populates initial_risk_per_share, hold_bars, and UTC timestamps.
4. BarCache.query() and BarCache.coverage() normalize mixed seconds/ms epochs.
5. RiskManager applies min_stop_pct floor even when ATR is missing/zero (non-restrictive).
6. ORB VWAP-fade restores baseline defaults (0.15*ATR, configurable bars) while keeping opt-out & override flags.
7. ThesisDriftEvaluator keeps early_invalidation_excluded_strategies=() by default and honors explicit exclusions.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.brokers.base import Fill
from app.core.domain import (
    AccountSnapshot,
    EngineState,
    OrderSide,
    Position,
    Regime,
    Signal,
    SignalAction,
)
from app.core.engine_halts import TradingEngineHaltsMixin
from app.core.reconciliation import TradingEngineReconciliationMixin
from app.data.store import BarCache
from app.pis.models import PISConfig, PositionObservation
from app.pis.thesis_drift import ThesisDriftEvaluator
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import AccountContext, RiskManager
from app.strategies.base import StrategyContext
from app.strategies.orb import OpeningRangeBreakout


def test_reconciliation_preserves_partial_exit_state_avgo_race() -> None:
    """Reproduces 2026-12-22 AVGO 51 -> 33 -> 15 -> 33 -> 0 sequence and verifies exact P&L."""

    class _DummyEngine(TradingEngineReconciliationMixin):
        def __init__(self) -> None:
            self.portfolio = PortfolioTracker()
            self.db = MagicMock()
            self.db.get_latest_entry_order_payload.return_value = {
                "strategy": "bb_squeeze",
                "stop_loss": 392.12,
                "submitted_at": "2026-12-21T18:49:10+00:00",
            }
            self.db.get_latest_order_payload.return_value = None
            self.broker = SimpleNamespace(_symbol_strategies={})
            self.mode = "paper"
            self._position_take_profits: dict[str, float] = {}
            self._position_peaks: dict[str, float] = {}
            self._position_troughs: dict[str, float] = {}
            self._position_initial_stops: dict[str, float] = {}
            self._pending_close_symbols: set[str] = set()
            self._flattening_symbols: set[str] = set()
            self.reconciliation_failed = False

    eng = _DummyEngine()
    t_entry = datetime(2026, 12, 21, 18, 49, 10, tzinfo=UTC)
    eng.portfolio.on_fill(
        Fill(
            order_id="entry-avgo",
            symbol="AVGO",
            side=OrderSide.BUY,
            qty=51.0,
            price=395.711569,
            ts=t_entry,
            strategy="bb_squeeze",
        ),
        initial_stop=392.12,
    )

    # Step 1: Reconciliation sees broker 33 before 18-sh partial fill drains.
    pos_33 = Position(symbol="AVGO", qty=33.0, avg_entry_price=395.711569, market_price=385.0)
    eng._reconcile_positions([pos_33])
    lot = eng.portfolio._lots["AVGO"]
    assert lot.qty == 33.0
    assert lot.initial_stop_loss == pytest.approx(392.12)
    assert lot.strategy == "bb_squeeze"

    # Step 2: Delayed 18-sh partial exit drains, shrinking lot 33 -> 15 and accumulating -$216.03.
    t_p1 = datetime(2026, 12, 22, 14, 34, 11, tzinfo=UTC)
    eng.portfolio.on_fill(
        Fill(order_id="exit-18", symbol="AVGO", side=OrderSide.SELL, qty=18.0, price=383.71, ts=t_p1, strategy="bb_squeeze")
    )
    assert eng.portfolio._lots["AVGO"].qty == 15.0
    assert eng.portfolio._lots["AVGO"].closing_qty == 18.0

    # Step 3: Reconciliation restores broker qty 15 -> 33; MUST preserve partial-exit accumulators!
    eng._reconcile_positions([pos_33])
    lot_after = eng.portfolio._lots["AVGO"]
    assert lot_after.qty == 33.0
    assert lot_after.closing_qty == 18.0
    assert lot_after.realized_pnl_accum == pytest.approx(18.0 * (383.71 - 395.711569), abs=0.01)
    assert lot_after.initial_stop_loss == pytest.approx(392.12)

    # Step 4: Remaining 32 + 1 shares exit -> emitted TradeRecord contains ALL 51 shares & -$474.93!
    t_p2 = datetime(2026, 12, 22, 14, 36, 58, tzinfo=UTC)
    t_p3 = datetime(2026, 12, 22, 14, 37, 8, tzinfo=UTC)
    assert eng.portfolio.on_fill(
        Fill(order_id="exit-32", symbol="AVGO", side=OrderSide.SELL, qty=32.0, price=387.88, ts=t_p2, strategy="bb_squeeze")
    ) is None
    closed = eng.portfolio.on_fill(
        Fill(order_id="exit-1", symbol="AVGO", side=OrderSide.SELL, qty=1.0, price=387.42, ts=t_p3, strategy="bb_squeeze")
    )
    assert closed is not None
    assert closed.qty == 51.0
    expected_pnl = (18.0 * 383.71 + 32.0 * 387.88 + 1.0 * 387.42) - (51.0 * 395.711569)
    assert closed.pnl == pytest.approx(expected_pnl, abs=0.02)
    assert closed.pnl == pytest.approx(eng.portfolio.day_realized_pnl, abs=0.02)
    assert closed.exit_reason == "stop_loss"


def test_tracker_populates_trade_telemetry_fields() -> None:
    pf = PortfolioTracker()
    t_in = datetime(2026, 12, 22, 15, 0, 0, tzinfo=UTC)
    t_sig = datetime(2026, 12, 22, 14, 59, 55, tzinfo=UTC)
    t_bar = datetime(2026, 12, 22, 14, 59, 0, tzinfo=UTC)
    t_out = datetime(2026, 12, 22, 15, 17, 30, tzinfo=UTC)

    pf.on_fill(
        Fill(
            order_id="e1",
            symbol="NVDA",
            side=OrderSide.BUY,
            qty=100.0,
            price=135.0,
            ts=t_in,
            strategy="gap_and_go",
            signal_timestamp_utc=t_sig,
            decision_bar_timestamp_utc=t_bar,
        ),
        initial_stop=133.5,
    )
    trade = pf.on_fill(
        Fill(
            order_id="x1",
            symbol="NVDA",
            side=OrderSide.SELL,
            qty=100.0,
            price=138.0,
            ts=t_out,
            strategy="gap_and_go",
            reason="take_profit",
            signal_timestamp_utc=t_sig,
            decision_bar_timestamp_utc=t_bar,
        )
    )
    assert trade is not None
    assert trade.initial_risk_per_share == pytest.approx(1.5)
    assert trade.initial_risk == pytest.approx(1.5)
    assert trade.hold_bars == 17
    assert trade.entry_fill_timestamp_utc == t_in
    assert trade.exit_fill_timestamp_utc == t_out
    assert trade.signal_timestamp_utc == t_sig
    assert trade.decision_bar_timestamp_utc == t_bar


@pytest.mark.asyncio
async def test_eod_drift_warning_emits_without_halting(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import engine_halts as eh_mod

    warnings: list[str] = []
    monkeypatch.setattr(eh_mod.applog, "warning", lambda scope, msg: warnings.append(f"[{scope}] {msg}"))

    class _DummyEOD(TradingEngineHaltsMixin):
        def __init__(self) -> None:
            self.broker = AsyncMock()
            self.broker.open_orders.return_value = []
            self.broker.positions.return_value = []
            self.broker.account.return_value = AccountSnapshot(equity=99500.0, cash=99500.0, buying_power=99500.0)
            self.portfolio = PortfolioTracker(session_start_equity=100000.0, day_realized_pnl=-500.0)
            self._flattened_sessions: set = set()
            self._eod_flatten_started_sessions: set = set()
            self.last_error = ""
            self.status_calls = 0

        def publish(self, *args, **kwargs) -> None:
            self.status_calls += 1

        def status(self) -> dict:
            return {}

    eng = _DummyEOD()
    now = datetime(2026, 12, 22, 20, 55, 0, tzinfo=UTC)
    ok = await eng._reconcile_eod_liquidation(now.date(), now)
    assert ok is True
    assert eng.last_error == ""
    assert any("EOD_PNL_DRIFT" in w for w in warnings)


def test_bar_cache_normalizes_mixed_seconds_and_ms_epochs(tmp_path: Path) -> None:
    db_path = tmp_path / "bars_mixed.db"
    cache = BarCache(db_path)
    sec_ts = int(datetime(2026, 12, 22, 15, 0, 0, tzinfo=UTC).timestamp())
    ms_ts = int(datetime(2026, 12, 22, 15, 1, 0, tzinfo=UTC).timestamp()) * 1000

    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO bars (symbol, tf, ts, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("AAPL", "1Min", sec_ts, 200.0, 201.0, 199.5, 200.5, 1000.0),
                ("AAPL", "1Min", ms_ts, 200.5, 201.5, 200.0, 201.0, 1200.0),
            ],
        )
        conn.commit()

    cov = cache.coverage("AAPL", "1Min")
    assert cov == (
        datetime(2026, 12, 22, 15, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 22, 15, 1, 0, tzinfo=UTC),
    )

    df = cache.query(
        "AAPL",
        "1Min",
        start=datetime(2026, 12, 22, 14, 59, 0, tzinfo=UTC),
        end=datetime(2026, 12, 22, 15, 5, 0, tzinfo=UTC),
    )
    assert len(df) == 2
    assert list(df.index) == [
        pd.Timestamp("2026-12-22T15:00:00Z"),
        pd.Timestamp("2026-12-22T15:01:00Z"),
    ]
    cache.close()


def test_risk_manager_min_stop_pct_applies_without_atr(risk_config, open_clock) -> None:
    risk_config.min_stop_pct = 0.5
    risk_config.min_stop_range_pct = 0.0
    rm = RiskManager(risk_config, open_clock)
    ctx = AccountContext(
        equity=100000.0,
        cash=100000.0,
        buying_power=200000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100000.0,
        peak_equity=100000.0,
        day_trades_today=0,
    )
    sig = Signal(
        symbol="TXN",
        action=SignalAction.ENTER_LONG,
        confidence=0.8,
        strategy="orb",
        reason="test tight stop without atr",
        price=200.0,
        stop_loss=199.74,  # 0.13% stop (tighter than 0.5% = $1.00)
        take_profit=202.0,
    )
    bars = pd.DataFrame(
        {"open": [200.0] * 10, "high": [200.2] * 10, "low": [199.8] * 10, "close": [200.0] * 10, "volume": [1000.0] * 10},
        index=pd.date_range("2026-12-22 15:00", periods=10, freq="1min", tz="UTC"),
    )
    now = datetime(2026, 12, 22, 15, 30, tzinfo=UTC)
    decision = rm.evaluate_entry(sig, ctx, bars, now=now)
    assert decision.approved is True
    assert decision.order is not None
    assert decision.order.stop_loss <= 199.0  # widened to at least 0.5% ($1.00)


def test_orb_vwap_fade_baseline_defaults_and_opt_out() -> None:
    test_now = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
    mock_pos = SimpleNamespace(qty=100, avg_entry_price=100.0, strategy="orb")
    ctx = StrategyContext(position=mock_pos, equity=100000.0, regime=Regime.TREND_UP, now=test_now)
    idx = [test_now + timedelta(minutes=i) for i in range(20)]
    # VWAP=100.0, ATR=2.0 -> baseline default 0.15*ATR = $0.30 buffer -> close 99.60 IS beyond buffer
    df_beyond_baseline = pd.DataFrame(
        {"open": [100.0] * 20, "high": [100.5] * 20, "low": [99.5] * 20, "close": [99.60] * 20, "volume": [5000.0] * 20, "vwap": [100.0] * 20, "atr14": [2.0] * 20},
        index=idx,
    )
    strat = OpeningRangeBreakout()
    strat.params["vwap_fade_bars"] = 2  # baseline honors explicit config value
    assert strat.on_bar(ctx, "AAA", df_beyond_baseline) is None  # bar 1
    sig2 = strat.on_bar(ctx, "AAA", df_beyond_baseline)  # bar 2 -> exits
    assert sig2 is not None and sig2.action == SignalAction.EXIT

    # Custom buffer override (0.25*ATR = $0.50) treats 99.60 as inside buffer
    strat_wide = OpeningRangeBreakout()
    strat_wide.params["vwap_fade_buffer_atr"] = 0.25
    assert strat_wide.on_bar(ctx, "CCC", df_beyond_baseline) is None
    assert strat_wide._vwap_fade_count.get("CCC", 0) == 0

    # Opt-out flag suppresses VWAP fade exit completely
    df_break = df_beyond_baseline.copy()
    df_break["close"] = 99.0
    strat2 = OpeningRangeBreakout()
    strat2.params["enable_vwap_fade_exit"] = False
    for _ in range(6):
        assert strat2.on_bar(ctx, "BBB", df_break) is None


def test_thesis_drift_default_and_explicit_strategy_exclusion() -> None:
    now = datetime(2026, 12, 22, 15, 5, tzinfo=UTC)

    def _obs(strategy: str) -> PositionObservation:
        return PositionObservation(
            timestamp=now,
            symbol="TEST",
            side=1.0,
            qty=100.0,
            entry_price=100.0,
            current_price=98.6,
            high=99.7,
            low=98.4,
            close=98.6,
            volume=5000.0,
            atr=1.0,
            initial_stop=98.0,
            risk_per_share=2.0,
            r_multiple=-0.70,
            strategy=strategy,
        )

    default_eval = ThesisDriftEvaluator(PISConfig())
    assert PISConfig().early_invalidation_excluded_strategies == ()
    assert default_eval.evaluate(_obs("orb"), trough_r=-0.70, stagnation_bars=2, peak_r=0.0, history_len=3).early_invalidation_detected is True
    assert default_eval.evaluate(_obs("gap_and_go"), trough_r=-0.70, stagnation_bars=2, peak_r=0.0, history_len=3).early_invalidation_detected is True

    opt_out_eval = ThesisDriftEvaluator(PISConfig(early_invalidation_excluded_strategies=("orb",)))
    assert opt_out_eval.evaluate(_obs("orb"), trough_r=-0.70, stagnation_bars=2, peak_r=0.0, history_len=3).early_invalidation_detected is False
    assert opt_out_eval.evaluate(_obs("pullback_rearm"), trough_r=-0.70, stagnation_bars=2, peak_r=0.0, history_len=3).early_invalidation_detected is True
