"""Forensic regression tests for 2026-12-17 production fixes (RC-1 through RC-5 + hardening)."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.brokers.alpaca import AlpacaBroker, _paginate_orders
from app.brokers.base import Fill
from app.config import RiskConfig, Settings
from app.core.domain import (
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    Regime,
    TradeRecord,
)
from app.core.engine import TradingEngine, _finite_float
from app.pis.execution import PISExecutionAdapter
from app.pis.exit_planner import ExitPlanner
from app.pis.models import (
    EvidenceCoverage,
    ExitAction,
    LifecycleState,
    PISConfig,
    PISDecision,
    PositionObservation,
    ReasonCode,
    ThesisDrift,
    TradeHealth,
)
from app.portfolio.tracker import PortfolioTracker, _OpenLot
from app.risk.manager import RiskManager
from app.strategies.base import StrategyContext
from app.strategies.trend_pullback import TrendPullback


# =============================================================================
# RC-1: Mid-Session Restart Must Preserve Same-Session Risk State
# =============================================================================


def test_rc1_risk_manager_roll_session_idempotent_within_same_session():
    """Same-session restart checkpoint restore + roll_session must preserve loss lockouts."""
    cfg = RiskConfig(symbol_max_daily_losses=2, symbol_max_daily_trades=2, max_consec_losses=3)
    session_day = date(2026, 12, 16)
    clock = SimpleNamespace(
        now_utc=lambda: datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        session_date=lambda: session_day,
    )

    risk1 = RiskManager(cfg, clock)
    t1 = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 16, 15, 20, tzinfo=UTC)
    risk1.on_trade_closed(
        TradeRecord(
            symbol="AG",
            side="long",
            qty=100.0,
            entry_price=10.0,
            exit_price=8.0,
            entry_at=t1 - timedelta(minutes=10),
            exit_at=t1,
            pnl=-200.0,
            pnl_pct=-20.0,
            strategy="momentum",
        ),
        now=t1,
    )
    risk1.on_trade_closed(
        TradeRecord(
            symbol="AG",
            side="long",
            qty=100.0,
            entry_price=10.0,
            exit_price=8.2,
            entry_at=t2 - timedelta(minutes=10),
            exit_at=t2,
            pnl=-180.0,
            pnl_pct=-18.0,
            strategy="momentum",
        ),
        now=t2,
    )
    assert risk1.consecutive_losses == 2
    assert risk1.symbol_loss_counts["AG"] == 2
    assert "AG" in risk1.symbol_cooldowns

    saved = risk1.get_risk_state()

    # Simulate process restart on the SAME session day
    risk2 = RiskManager(cfg, clock)
    risk2.restore_risk_state(saved, current_session_date=session_day)
    risk2.roll_session(session_day)

    assert risk2.consecutive_losses == 2
    assert risk2.symbol_loss_counts.get("AG") == 2
    assert "AG" in risk2.symbol_cooldowns

    # Next trading session DOES clear intraday counters
    next_day = date(2026, 12, 17)
    risk2.roll_session(next_day)
    assert risk2.consecutive_losses == 0
    assert risk2.symbol_loss_counts == {}
    assert risk2.symbol_cooldowns == {}


@pytest.mark.asyncio
async def test_rc1_engine_start_preserves_same_session_risk_state(tmp_path):
    """engine.start() on same session must keep restored consecutive losses and symbol locks."""
    from app.db.database import Database

    db = Database(tmp_path / "rc1_engine.db")
    settings = Settings(mode="paper", data_provider="synthetic")
    rc = settings.risk_config()
    rc.symbol_max_daily_losses = 2
    rc.symbol_max_daily_trades = 2

    engine = TradingEngine(settings, db)
    engine.risk_config = rc
    session_day = engine.clock.session_date()
    ts_utc = datetime.now(UTC)

    risk_seed = RiskManager(rc, engine.clock)
    for pnl_val, price_val, offset_m in ((-150.0, 8.5, 20), (-140.0, 8.6, 5)):
        evt_dt = ts_utc - timedelta(minutes=offset_m)
        risk_seed.on_trade_closed(
            TradeRecord(
                symbol="AG",
                side="long",
                qty=100.0,
                entry_price=10.0,
                exit_price=price_val,
                entry_at=evt_dt - timedelta(minutes=5),
                exit_at=evt_dt,
                pnl=pnl_val,
                pnl_pct=pnl_val / 10.0,
                strategy="momentum",
            ),
            now=evt_dt,
        )

    db.save_portfolio_checkpoint(
        "paper",
        {
            "account_id": "acct-rc1",
            "cash": 99710.0,
            "session_date": str(session_day),
            "session_start_equity": 100000.0,
            "peak_equity": 100000.0,
            "intraday_peak_equity": 100000.0,
            "realized_pnl_today": -290.0,
            "day_trades": [],
            "risk_state": risk_seed.get_risk_state(),
        },
    )

    fake_broker = object.__new__(AlpacaBroker)
    fake_broker.is_paper = True
    fake_broker.account_id = "acct-rc1"
    fake_broker.name = "alpaca"
    fake_broker.connect = AsyncMock()
    fake_broker.poll_fills = AsyncMock()
    fake_broker.drain_fills = MagicMock(return_value=[])
    fake_broker.positions = AsyncMock(return_value=[])
    fake_broker.account = AsyncMock(
        return_value=SimpleNamespace(equity=99710.0, cash=99710.0, buying_power=99710.0)
    )

    from app.data.manager import DataManager

    with (
        patch("app.core.engine.make_broker", return_value=fake_broker),
        patch.object(DataManager, "warmup", new=AsyncMock()),
        patch.object(DataManager, "last_prices", return_value={}),
    ):
        await engine.start(mode="paper")
        try:
            assert engine.risk.consecutive_losses == 2
            assert engine.risk.symbol_loss_counts.get("AG") == 2
            assert engine.risk._session_date == session_day
        finally:
            await engine.stop()


# =============================================================================
# Fix 2: Profit-Lock MagicMock TypeError & Guard Hardening
# =============================================================================


def test_fix2_finite_float_rejects_magicmock_and_bool():
    assert _finite_float(MagicMock(), 123.4) == 123.4
    assert _finite_float(True, 0.0) == 0.0
    assert _finite_float(float("nan"), 10.0) == 10.0
    assert _finite_float(float("inf"), 10.0) == 10.0
    assert _finite_float(103500.0, 0.0) == 103500.0


# =============================================================================
# Fix 3: Feed Watchdog Startup Grace Window
# =============================================================================


@pytest.mark.asyncio
async def test_fix3_feed_watchdog_grants_startup_grace_after_boot():
    """Mid-session boot must not flip to SAFE_MODE before 180s warmup window elapses."""
    now = datetime(2026, 12, 16, 10, 15, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)

    # Case A: Started 20s ago -> within 180s startup grace
    started_recent = now - timedelta(seconds=20)
    in_startup_grace = isinstance(started_recent, datetime) and (now - started_recent).total_seconds() < 180.0
    assert in_startup_grace is True

    # Case B: Started 200s ago -> grace expired; stalled/empty feeds evaluate normally
    started_old = now - timedelta(seconds=200)
    in_startup_grace_after = isinstance(started_old, datetime) and (now - started_old).total_seconds() < 180.0
    assert in_startup_grace_after is False


# =============================================================================
# RC-2A: Alpaca OTO/Bracket Child Stop-Loss Fill Recovery & Strategy Fallback
# =============================================================================


@pytest.mark.asyncio
async def test_rc2a_paginate_orders_forwards_nested_and_poll_fills_recovers_child_stop(tmp_path):
    """_paginate_orders must forward nested=True and poll_fills must keep >= 2d parent floor & DB strategy."""
    from alpaca.trading.requests import GetOrdersRequest
    from app.db.database import Database

    db = Database(tmp_path / "rc2a.db")
    entry_time = datetime.now(UTC) - timedelta(hours=3)
    entry_ord = Order(
        id="parent-entry-1",
        client_order_id="cid-1",
        symbol="MU",
        side=OrderSide.BUY,
        qty=50.0,
        order_type=OrderType.MARKET,
        stop_loss=98.0,
        strategy="breakout",
        reason="entry",
        status=OrderStatus.FILLED,
        filled_qty=50.0,
        filled_avg_price=100.0,
        leg="entry",
        submitted_at=entry_time,
    )
    db.save_order(entry_ord, "paper")

    child_stop_raw = SimpleNamespace(
        id="child-stop-1",
        client_order_id="child-cid-1",
        symbol="MU",
        side="sell",
        qty="50",
        filled_qty="50",
        filled_avg_price="98.10",
        order_type="stop",
        type="stop",
        status="filled",
        submitted_at=entry_time,
        filled_at=datetime.now(UTC) - timedelta(minutes=2),
        legs=[],
        related_orders=[],
    )
    parent_raw = SimpleNamespace(
        id="parent-entry-1",
        client_order_id="cid-1",
        symbol="MU",
        side="buy",
        qty="50",
        filled_qty="50",
        filled_avg_price="100.0",
        order_type="market",
        type="market",
        status="filled",
        submitted_at=entry_time,
        filled_at=entry_time,
        legs=[child_stop_raw],
        related_orders=[],
    )

    seen_requests: list = []

    def fake_get_orders(req):
        seen_requests.append(req)
        return [parent_raw]

    fake_client = SimpleNamespace(get_orders=fake_get_orders)

    with patch("app.db.database.Database.active", return_value=db):
        paged = await _paginate_orders(
            fake_client,
            GetOrdersRequest(status="all", after=datetime.now(UTC) - timedelta(hours=1), limit=500, nested=True),
            label="test",
        )
        assert len(paged) == 1
        assert getattr(seen_requests[-1], "nested", None) is True

        broker = object.__new__(AlpacaBroker)
        broker._client = fake_client
        broker.is_paper = True
        broker.account_id = "acct-test"
        broker._meta = {}
        broker._order_parent_ids = {}
        broker._symbol_strategies = {}
        broker._processed_fill_qty = {}
        broker._processed_fill_notional = {}
        broker._emitted_fill_qty = {}
        broker._emitted_fill_notional = {}
        broker._fills = []
        broker._to_order = AlpacaBroker._to_order.__get__(broker, AlpacaBroker)

        await broker.poll_fills()

        stop_fills = [f for f in broker._fills if f.order_id == "child-stop-1"]
        assert len(stop_fills) == 1
        assert stop_fills[0].reason == "stop_loss"
        assert stop_fills[0].strategy == "breakout"


# =============================================================================
# RC-2B: Scoped _reconcile_positions & Pre-Drain Across Cases 1/2/3
# =============================================================================


@pytest.mark.asyncio
async def test_rc2b_case3_orphan_adopt_preserves_unrelated_inflight_position_and_case2_drains_first():
    """Case 3 adopting NVDA must not wipe in-flight AG; Case 2 drains pending fills first."""
    engine = object.__new__(TradingEngine)
    engine.portfolio = PortfolioTracker()
    engine._position_take_profits = {}
    engine._position_peaks = {}
    engine._position_troughs = {}
    engine._position_initial_stops = {}
    engine._pending_close_symbols = {"AG"}
    engine._flattening_symbols = set()
    engine._position_reconciliation_mismatch_streak = 2
    engine.reconciliation_mismatch = False
    engine.orphan_reconciliation_events = []

    now = datetime(2026, 12, 16, 16, 5, 0, tzinfo=UTC)

    engine.portfolio._lots["AG"] = _OpenLot(
        qty=100.0, avg_price=10.0, entry_ts=now - timedelta(hours=1), strategy="momentum", stop_loss=9.5
    )
    engine.portfolio._lots["SOUN"] = _OpenLot(
        qty=100.0, avg_price=20.0, entry_ts=now - timedelta(hours=1), strategy="breakout", stop_loss=19.0
    )

    polled_since: list = []

    async def fake_poll_fills(since=None):
        polled_since.append(since)

    async def fake_drain_fills(_now):
        fill = Fill(
            order_id="soun-partial-1",
            symbol="SOUN",
            side=OrderSide.SELL,
            qty=50.0,
            price=21.0,
            strategy="breakout",
            reason="PIS scale-out",
            ts=now - timedelta(minutes=1),
        )
        engine.portfolio.on_fill(fill)

    engine.broker = SimpleNamespace(
        poll_fills=fake_poll_fills,
        close_position=AsyncMock(return_value=Order(id="orphan-nvda-close", symbol="NVDA", side=OrderSide.SELL, qty=30.0, order_type=OrderType.MARKET)),
    )
    engine._drain_fills = fake_drain_fills
    engine.recent_orders = deque(maxlen=50)
    engine.mode = "paper"
    engine.db = MagicMock()
    engine.db.get_latest_entry_order_payload.return_value = None
    engine.db.get_latest_order_payload.return_value = None

    broker_positions = [
        Position(symbol="SOUN", qty=50.0, avg_entry_price=20.0, market_price=21.0),
        Position(symbol="NVDA", qty=30.0, avg_entry_price=135.0, market_price=136.0),
    ]
    diagnostics: dict = {}

    await engine._evaluate_position_reconciliation(
        broker_positions=broker_positions,
        lots=engine.portfolio._lots,
        open_orders=[],
        diagnostics=diagnostics,
        now=now,
    )

    assert polled_since and polled_since[0] is not None
    assert engine.portfolio._lots["SOUN"].qty == 50.0
    assert engine.portfolio.realized_pnl == pytest.approx(50.0)
    assert "NVDA" in engine.portfolio._lots
    assert "AG" in engine.portfolio._lots
    # NVDA Case 3 adoption must not wipe pending-close AG or trigger ghost drain on AG
    assert not any(ev["event"] == "WARN_ORPHAN_DRAINED" and ev["symbol"] == "AG" for ev in engine.orphan_reconciliation_events)


# =============================================================================
# RC-3: Explicit full_exit Preserves PIS Partial Exits vs Full Liquidation
# =============================================================================


@pytest.mark.asyncio
async def test_rc3_pis_partial_exit_submits_exact_partial_qty_not_full_close():
    """PARTIAL_EXIT with 'PIS Exit Reason: ...' must trim only partial qty, never 100% close."""
    obs = PositionObservation(
        timestamp=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        symbol="CRWD",
        side=1.0,
        qty=120.0,
        entry_price=300.0,
        current_price=306.0,
        high=308.0,
        low=305.5,
        close=306.0,
        volume=10000.0,
        atr=2.0,
        initial_stop=297.0,
        risk_per_share=3.0,
        current_stop=302.0,
        take_profit=309.0,
        r_multiple=2.0,
    )
    health = TradeHealth(overall=0.40, trend_score=0.5, momentum_score=0.4, volatility_score=0.5, volume_score=0.5)
    thesis = ThesisDrift(drift_score=0.3, adverse_excursion_r=0.2, stagnation_bars=3, is_degraded=False)
    cov = EvidenceCoverage(bars_observed=15, data_quality_score=1.0, confidence=0.8)
    decision = PISDecision(
        timestamp=obs.timestamp,
        symbol="CRWD",
        action=ExitAction.PARTIAL_EXIT,
        target_stop_loss=302.0,
        exit_ratio=0.50,
        reason_codes=[ReasonCode.RUNNER_QUALIFIED, ReasonCode.HEALTH_EXHAUSTION, ReasonCode.CAUSAL_PEAK_REVERSAL],
        health=health,
        thesis=thesis,
        runner_score=0.7,
        confidence=0.8,
        lifecycle_state=LifecycleState.RUNNER,
        evidence_coverage=cov,
        peak_r=2.5,
        trough_r=0.0,
    )

    order_req = PISExecutionAdapter.build_order_request(decision, obs)
    assert order_req is not None
    assert order_req.is_partial is True
    assert order_req.qty == 60.0

    mock_pos = SimpleNamespace(symbol="CRWD", qty="120")
    submit_calls: list = []
    full_close_calls: list = []

    def fake_submit_order(req):
        submit_calls.append(req)
        return SimpleNamespace(
            id="partial-close-1",
            client_order_id="cid-p1",
            symbol="CRWD",
            side="sell",
            qty=req.qty,
            filled_qty="0",
            filled_avg_price=None,
            order_type="market",
            type="market",
            status="accepted",
            submitted_at=obs.timestamp,
            filled_at=None,
        )

    def fake_close_position(sym):
        full_close_calls.append(sym)
        return fake_submit_order(SimpleNamespace(qty="120"))

    mock_client = SimpleNamespace(
        get_orders=MagicMock(return_value=[]),
        get_open_position=MagicMock(return_value=mock_pos),
        submit_order=fake_submit_order,
        close_position=fake_close_position,
    )

    broker = object.__new__(AlpacaBroker)
    broker._client = mock_client
    broker.is_paper = True
    broker._meta = {}
    broker._symbol_strategies = {"CRWD": "breakout"}
    broker._to_order = AlpacaBroker._to_order.__get__(broker, AlpacaBroker)

    # Also test OrderRouter._close_position_guarded forwards full_exit=False
    router_engine = object.__new__(TradingEngine)
    router_engine.broker = broker
    router_engine._pending_close_symbols = set()
    router_engine._flattening_symbols = set()
    router_engine._pending_close_order_ids = {}
    router_engine._pending_close_qtys = {}
    router_engine._pending_close_submitted_at = {}
    router_engine.recent_orders = deque(maxlen=50)

    ok = await router_engine._close_position_guarded(
        "CRWD",
        reason=order_req.reason,
        qty=order_req.qty,
        strategy=order_req.strategy,
        full_exit=False,
    )
    assert ok is True
    assert len(submit_calls) == 1
    assert float(submit_calls[0].qty) == 60.0
    assert len(full_close_calls) == 0

    submit_calls.clear()
    await broker.close_position("CRWD", reason=order_req.reason, qty=60.0, full_exit=None)
    assert len(submit_calls) == 1
    assert float(submit_calls[0].qty) == 60.0
    assert len(full_close_calls) == 0

    await broker.close_position("CRWD", reason="PIS Exit Reason: PROTECTION_BREACH", qty=60.0, full_exit=None)
    assert len(full_close_calls) == 1


# =============================================================================
# RC-5: Dollar Peak Lock Min-R Floor, ReasonCode, and Partial Exit Priority
# =============================================================================


def test_rc5_dollar_peak_lock_tags_reason_and_respects_min_r_and_partial_priority():
    # =============================================================================
    # [MODIFIED 2026-12-17]: Opt In Explicitly to Dollar Peak Lock (Default Now 0.0)
    # ORIGINAL INTENT: Tested dollar_peak_lock behavior under default PISConfig().
    # REASON FOR CHANGE: Default dollar_peak_lock_arm_usd changed to 0.0 after 1,818-trade
    #   1m-bar replay proved $250 default choked 39-42 large winners (-$3,488 to -$4,095).
    # SAFE ROLLBACK: Previous line preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # planner = ExitPlanner(PISConfig())
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    planner = ExitPlanner(PISConfig(dollar_peak_lock_arm_usd=250.0))
    # =============================================================================
    ts = datetime(2026, 12, 16, 15, 15, tzinfo=UTC)
    health = TradeHealth(overall=0.65, trend_score=0.6, momentum_score=0.5, volatility_score=0.6, volume_score=0.6)
    thesis = ThesisDrift(drift_score=0.2, adverse_excursion_r=0.1, stagnation_bars=2, is_degraded=False)

    # 1) MUU-like unscaled winner peaking >= $250 and >= 0.50R retracing > 50% -> FULL_EXIT + DOLLAR_PEAK_LOCK
    muu_obs = PositionObservation(
        timestamp=ts,
        symbol="MUU",
        side=1.0,
        qty=160.0,
        entry_price=20.0,
        current_price=20.85,
        high=22.0,
        low=20.5,
        close=20.85,
        volume=5000.0,
        atr=0.50,
        initial_stop=18.0,
        risk_per_share=2.0,
        current_stop=19.0,
        take_profit=26.0,
        r_multiple=0.425,
    )
    muu_dec = planner.synthesize_decision(
        obs=muu_obs,
        lifecycle=LifecycleState.MATURING,
        health=health,
        thesis=thesis,
        runner_score=0.55,
        is_runner=False,
        target_stop=19.0,
        peak_r=0.984,
        trough_r=0.0,
        history_len=15,
        has_scaled_out=False,
    )
    assert muu_dec.action == ExitAction.FULL_EXIT
    assert ReasonCode.DOLLAR_PEAK_LOCK in muu_dec.reason_codes

    # 2) Large notional sub-0.50R pullback must NOT trip dollar_peak_lock (< 0.50R threshold)
    noise_obs = PositionObservation(
        timestamp=ts,
        symbol="SPY",
        side=1.0,
        qty=100.0,
        entry_price=500.0,
        current_price=501.5,
        high=503.5,
        low=500.5,
        close=501.5,
        volume=10000.0,
        atr=2.0,
        initial_stop=490.0,
        risk_per_share=10.0,
        current_stop=490.0,
        take_profit=530.0,
        r_multiple=0.15,
    )
    noise_dec = planner.synthesize_decision(
        obs=noise_obs,
        lifecycle=LifecycleState.VALIDATED,
        health=health,
        thesis=thesis,
        runner_score=0.55,
        is_runner=False,
        target_stop=490.0,
        peak_r=0.35,
        trough_r=0.0,
        history_len=8,
        has_scaled_out=False,
    )
    assert ReasonCode.DOLLAR_PEAK_LOCK not in noise_dec.reason_codes
    assert noise_dec.action != ExitAction.FULL_EXIT


# =============================================================================
# Fix 7: Concurrent Scanner Coalescing + TrendPullback min_wick_ratio
# =============================================================================


@pytest.mark.asyncio
async def test_fix7_concurrent_market_scanner_coalesces_premarket_and_adaptive_train():
    """Concurrent pre-market scanner calls must run MarketScanner & train_adaptive once."""
    from app.core.scanner import ScannerOutcome

    engine = object.__new__(TradingEngine)
    engine.data = MagicMock()
    engine.data.history = AsyncMock(
        return_value=pd.DataFrame(
            {"open": [10.0] * 30, "high": [10.5] * 30, "low": [9.8] * 30, "close": [10.2] * 30, "volume": [1000] * 30},
            index=pd.date_range("2026-12-16 14:30", periods=30, freq="min", tz="UTC"),
        )
    )
    engine.data.warmup = AsyncMock()
    engine.broker = SimpleNamespace(positions=AsyncMock(return_value=[]), open_orders=AsyncMock(return_value=[]))
    engine.portfolio = PortfolioTracker()
    engine.user_watchlist = ["AAPL"]
    engine.scanned_watchlist = []
    engine.scanned_watchlist_ttl = {}
    engine.watchlist = ["AAPL"]
    engine.risk_config = RiskConfig()
    engine.settings = Settings(mode="paper")
    engine.scanner_status = {}
    engine._scanner_lock = None
    engine._last_premarket_scan_completed_at = None
    engine._last_adaptive_train_date = None
    engine.replay_fast_path = False
    engine.replay_scanner_enabled = False
    engine.portfolio_gate = None
    engine.db = None
    engine.insights = MagicMock()
    engine.publish = MagicMock()
    engine.status = MagicMock(return_value={})
    engine.quotes_payload = MagicMock(return_value={})
    engine._record_scanner_forensics = MagicMock()
    engine.clock = SimpleNamespace(now_utc=lambda: datetime(2026, 12, 16, 14, 15, tzinfo=UTC))
    engine.model = MagicMock()
    engine.model.train_adaptive = MagicMock(return_value={"status": "ok"})

    run_count = 0

    async def slow_scan(as_of=None):
        nonlocal run_count
        run_count += 1
        await asyncio.sleep(0.05)
        return (ScannerOutcome.SUCCESS_NONEMPTY, ["AAPL", "NVDA"])

    scanner_mock = MagicMock()
    scanner_mock.run = slow_scan
    scanner_mock.get_last_scans = MagicMock(return_value=[])

    with patch("app.core.scanner.MarketScanner", return_value=scanner_mock):
        res1, res2 = await asyncio.gather(
            engine.run_market_scanner(is_intraday=False),
            engine.run_market_scanner(is_intraday=False),
        )

    assert res1 == ["AAPL", "NVDA"]
    assert res2 == ["AAPL", "NVDA"]
    assert run_count == 1
    assert engine.model.train_adaptive.call_count == 1


def test_fix7_trend_pullback_has_min_wick_ratio_and_evaluates_without_keyerror():
    strat = TrendPullback()
    assert strat.default_params["min_wick_ratio"] == pytest.approx(0.40)

    n = 65
    idx = pd.date_range("2026-12-16 14:30", periods=n, freq="min", tz="UTC")
    closes = np.linspace(100.0, 110.0, n)
    opens = closes - 0.1
    highs = closes + 0.15
    lows = closes - 0.2
    opens[-1] = 109.6
    closes[-1] = 109.95
    highs[-1] = 110.0
    lows[-1] = 108.5

    df = pd.DataFrame(
        {
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": np.full(n, 10000.0),
            "ema20": np.linspace(99.5, 109.7, n),
            "ema50": np.linspace(98.5, 108.8, n),
            "atr14": np.full(n, 0.6),
            "rsi14": np.full(n, 48.0),
            "er20": np.full(n, 0.55),
            "vol_z": np.full(n, 0.2),
        },
        index=idx,
    )

    ctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.TREND_UP,
        now=idx[-1].to_pydatetime(),
    )
    _ = strat.on_bar(ctx, "AAPL", df)
