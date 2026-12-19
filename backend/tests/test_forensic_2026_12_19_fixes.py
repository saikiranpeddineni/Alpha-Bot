"""Regression tests for all 2026-12-19 fixes derived from the Dec 18 forensic audit."""
from __future__ import annotations

import ast
import importlib.util
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.brokers import alpaca as legacy
from app.brokers.alpaca_hardened import (
    AlpacaBroker,
    _compute_healed_stop_price,
    _paginate_orders,
)
from app.config import RiskConfig, Settings
from app.core.domain import (
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    Signal,
    SignalAction,
)
from app.core.engine import TradingEngine
from app.core.engine_evaluation import TradingEngineEvaluationMixin
from app.db.database import Database
from app.indicators.ta import enrich
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars


def _make_broker() -> AlpacaBroker:
    b = object.__new__(AlpacaBroker)
    b.is_paper = True
    b.account_id = "acct-test"
    b._meta = {}
    b._order_parent_ids = {}
    b._symbol_strategies = {}
    b._processed_fill_qty = {}
    b._processed_fill_notional = {}
    b._emitted_fill_qty = {}
    b._emitted_fill_notional = {}
    b._fills = []
    b._shorting_enabled = True
    b._shortable_cache = {}
    return b


# =============================================================================
# RC-1A: Flat pagination in poll_fills recovers >500 orders without truncation
# =============================================================================


@pytest.mark.asyncio
async def test_rc1a_poll_fills_uses_flat_pagination_and_recovers_beyond_500_rows(tmp_path):
    db = Database(tmp_path / "rc1a.db")
    base_ts = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
    db.save_order(
        Order(
            id="wolf-parent-535",
            client_order_id="wolf-cid",
            symbol="WOLF",
            side=OrderSide.BUY,
            qty=651.0,
            order_type=OrderType.MARKET,
            strategy="orb",
            reason="entry",
            status=OrderStatus.FILLED,
            filled_qty=651.0,
            filled_avg_price=31.0,
            leg="entry",
            submitted_at=base_ts,
        ),
        "paper",
    )

    flat_orders = []
    for i in range(747):
        ts = base_ts + timedelta(seconds=i)
        is_target = i == 535
        flat_orders.append(
            SimpleNamespace(
                id="720bc4c5-target" if is_target else f"ord-{i}",
                client_order_id=f"cid-{i}",
                symbol="WOLF" if is_target else "SPY",
                side="sell" if is_target else "buy",
                qty="651" if is_target else "1",
                filled_qty="651" if is_target else "0",
                filled_avg_price="30.89" if is_target else None,
                order_type="stop" if is_target else "market",
                type="stop" if is_target else "market",
                position_intent="sell_to_close" if is_target else "buy_to_open",
                status="filled" if is_target else "canceled",
                submitted_at=ts,
                filled_at=ts if is_target else None,
                updated_at=ts,
                legs=None,
                related_orders=None,
            )
        )

    seen_reqs = []

    def fake_get_orders(req):
        seen_reqs.append(req)
        after = getattr(req, "after", None)
        limit = getattr(req, "limit", 500)
        eligible = [o for o in flat_orders if after is None or o.submitted_at > after]
        return eligible[:limit]

    broker = _make_broker()
    broker._client = SimpleNamespace(get_orders=fake_get_orders)

    with patch("app.db.database.Database.active", return_value=db):
        await broker.poll_fills(since=base_ts - timedelta(hours=1))

    assert len(seen_reqs) == 2
    assert all(getattr(r, "nested", None) is False for r in seen_reqs)
    matched = [f for f in broker._fills if f.order_id == "720bc4c5-target"]
    assert len(matched) == 1
    assert matched[0].symbol == "WOLF"
    assert matched[0].reason == "stop_loss"
    assert matched[0].strategy == "orb"


@pytest.mark.asyncio
async def test_rc1a_paginate_orders_warns_when_nested_partial_page(monkeypatch):
    req = SimpleNamespace(
        status="all", after=None, limit=500, symbols=None, side=None, nested=True, until=None
    )
    page1 = [SimpleNamespace(id="p1", submitted_at=datetime(2026, 12, 18, 15, 0, tzinfo=UTC))]

    async def fake_call(_fn, _request, **_kwargs):
        assert _request.nested is True
        return page1

    monkeypatch.setattr(legacy, "_call", fake_call)
    with patch("app.brokers.alpaca_hardened.applog.warning") as mock_warn:
        result = await _paginate_orders(SimpleNamespace(get_orders=AsyncMock()), req, label="test_nested")
    assert len(result) == 1
    assert any("nested=True returned 1 < 500" in call.args[1] for call in mock_warn.call_args_list)


# =============================================================================
# RC-1B & RC-2: Heartbeat delegates to reconciliation.py; Case 3 keeps valid stops
# =============================================================================


def test_rc1b_heartbeat_delegates_to_evaluate_position_reconciliation():
    engine_path = Path(__file__).parents[1] / "app" / "core" / "engine.py"
    src = engine_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    hb_fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "_check_system_heartbeat"
    )
    eval_calls = [
        n for n in ast.walk(hb_fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "_evaluate_position_reconciliation"
    ]
    inline_poll_calls = [
        n for n in ast.walk(hb_fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "poll_fills"
    ]
    assert len(eval_calls) == 1
    assert len(inline_poll_calls) == 0


def _make_recon_engine(broker_pos, *, valid_stop: bool):
    engine = object.__new__(TradingEngine)
    engine.mode = "paper"
    engine.portfolio = PortfolioTracker()
    engine._position_reconciliation_mismatch_streak = 2
    engine.reconciliation_mismatch = False
    engine.reconciliation_failed = False
    engine.orphan_reconciliation_events = []
    engine._position_take_profits = {}
    engine._position_peaks = {}
    engine._position_troughs = {}
    engine._position_initial_stops = {}
    engine.recent_orders = SimpleNamespace(appendleft=MagicMock())
    engine._flattening_symbols = set()
    engine._pending_close_symbols = set()
    engine._pending_close_order_ids = {}
    engine._pending_close_qtys = {}
    engine._pending_close_submitted_at = {}
    engine.publish = MagicMock()
    engine.db = SimpleNamespace(
        get_latest_entry_order_payload=lambda *a, **kw: None,
        get_latest_order_payload=lambda *a, **kw: None,
        get_latest_entry_order_strategy=lambda *a, **kw: "orb",
        save_order=lambda *a, **kw: None,
    )
    engine._close_position_guarded = AsyncMock()
    engine.broker = SimpleNamespace(
        positions=AsyncMock(return_value=broker_pos),
        open_orders=AsyncMock(return_value=[]),
        poll_fills=AsyncMock(),
    )
    if not valid_stop:
        # Simulate adoption failure leaving no lot in portfolio._lots
        engine._reconcile_positions = MagicMock()
    return engine


@pytest.mark.asyncio
async def test_rc2_case3_orphan_adopted_with_valid_stop_not_liquidated():
    pos = [Position(symbol="NVDA", qty=25.0, avg_entry_price=120.0, market_price=120.0)]
    engine = _make_recon_engine(pos, valid_stop=True)
    await engine._evaluate_position_reconciliation(
        broker_positions=pos,
        lots=engine.portfolio._lots,
        open_orders=[],
        diagnostics={},
        now=datetime.now(UTC),
    )
    assert "NVDA" in engine.portfolio._lots
    assert engine.portfolio._lots["NVDA"].stop_loss < 120.0
    engine._close_position_guarded.assert_not_awaited()
    assert any(e["event"] == "WARN_ORPHAN_ADOPTED" and e["symbol"] == "NVDA" for e in engine.orphan_reconciliation_events)


@pytest.mark.asyncio
async def test_rc2_case3_orphan_without_valid_stop_is_liquidated():
    pos = [Position(symbol="SOXX", qty=-216.0, avg_entry_price=200.0, market_price=200.0)]
    engine = _make_recon_engine(pos, valid_stop=False)
    await engine._evaluate_position_reconciliation(
        broker_positions=pos,
        lots=engine.portfolio._lots,
        open_orders=[],
        diagnostics={},
        now=datetime.now(UTC),
    )
    engine._close_position_guarded.assert_awaited_once_with(
        "SOXX", reason="orphan_broker_reconciliation_liquidation"
    )
    assert any(e["event"] == "WARN_ORPHAN_DRAINED" and e["symbol"] == "SOXX" for e in engine.orphan_reconciliation_events)


# =============================================================================
# RC-3: Simple SELL close orders never hijack strategy ownership
# =============================================================================


def test_rc3_to_order_tags_simple_sell_closes_as_exit_and_preserves_short_entry():
    broker = _make_broker()
    now = datetime(2026, 12, 18, 15, 32, tzinfo=UTC)
    close_raw = SimpleNamespace(
        id="69002028",
        client_order_id="ad-close-QQQ-6ab6d42b88ae",
        symbol="QQQ",
        side="sell",
        qty="15",
        order_type="market",
        type="market",
        position_intent="sell_to_close",
        limit_price=None,
        stop_price=None,
        status="filled",
        filled_qty="15",
        filled_avg_price="668.22",
        submitted_at=now,
        filled_at=now,
        legs=None,
    )
    broker._meta["69002028"] = ("PISDiscretionaryExit[VALIDATED]", "exit")
    assert broker._to_order(close_raw).leg == "exit"

    short_raw = SimpleNamespace(
        id="short-entry-1",
        client_order_id="ad-entry-SPY-1",
        symbol="SPY",
        side="sell",
        qty="10",
        order_type="market",
        type="market",
        position_intent="sell_to_open",
        limit_price=None,
        stop_price=None,
        status="filled",
        filled_qty="10",
        filled_avg_price="600.0",
        submitted_at=now,
        filled_at=now,
        legs=None,
    )
    broker._meta["short-entry-1"] = ("pullback_rearm", "short_entry")
    assert broker._to_order(short_raw).leg == "entry"


def test_rc3_get_latest_entry_order_payload_ignores_mistagged_sell_close(tmp_path):
    db = Database(tmp_path / "rc3.db")
    t0 = datetime(2026, 12, 18, 14, 50, tzinfo=UTC)
    db.save_order(
        Order(
            id="qqq-buy-entry",
            client_order_id="ad-entry-QQQ-1",
            symbol="QQQ",
            side=OrderSide.BUY,
            qty=30.0,
            order_type=OrderType.MARKET,
            stop_loss=660.0,
            strategy="orb",
            leg="entry",
            status=OrderStatus.FILLED,
            filled_qty=30.0,
            filled_avg_price=667.0,
            submitted_at=t0,
        ),
        "paper",
    )
    db.save_order(
        Order(
            id="69002028-mistagged",
            client_order_id="ad-close-QQQ-6ab6d42b88ae",
            symbol="QQQ",
            side=OrderSide.SELL,
            qty=15.0,
            order_type=OrderType.MARKET,
            strategy="PISDiscretionaryExit[VALIDATED]",
            leg="entry",  # deliberately mis-tagged like Dec 18 row
            status=OrderStatus.FILLED,
            filled_qty=15.0,
            filled_avg_price=668.22,
            submitted_at=t0 + timedelta(minutes=42),
        ),
        "paper",
    )
    payload_long = db.get_latest_entry_order_payload("QQQ", "paper", expected_side="buy")
    assert payload_long is not None and payload_long["strategy"] == "orb"
    assert db.get_latest_entry_order_strategy("QQQ", "paper") == "orb"


# =============================================================================
# RC-4: FILLED replacement, widening 42210000 auto-heal, flat stop sync, cancel_all
# =============================================================================


@pytest.mark.asyncio
async def test_rc4_replace_exit_leg_returns_filled_order_without_failure(monkeypatch):
    broker = _make_broker()
    now = datetime(2026, 12, 18, 16, 16, tzinfo=UTC)
    filled_raw = SimpleNamespace(
        id="c3a4d97a",
        client_order_id="cid-nke",
        symbol="NKE",
        side="sell",
        qty="614",
        order_type="stop",
        type="stop",
        status="filled",
        filled_qty="614",
        filled_avg_price="32.15",
        stop_price="32.16",
        limit_price=None,
        submitted_at=now,
        filled_at=now,
        legs=None,
    )
    broker._client = SimpleNamespace(
        replace_order_by_id=lambda *_a, **_kw: None,
        get_order_by_id=lambda *_a, **_kw: None,
    )
    responses = iter([SimpleNamespace(id="c3a4d97a"), filled_raw])

    async def fake_call(*_a, **_kw):
        return next(responses)

    monkeypatch.setattr(legacy, "_call", fake_call)
    res = await broker.replace_exit_leg("old-nke-stop", stop_price=32.16)
    assert res is not None
    assert res.status == OrderStatus.FILLED
    assert res.id == "c3a4d97a"


@pytest.mark.asyncio
async def test_rc4_sync_broker_protective_stop_handles_filled_replace_and_flat_pos():
    class _EvalEngine(TradingEngineEvaluationMixin):
        pass

    eng = _EvalEngine()
    eng.broker = MagicMock()
    eng.broker.poll_fills = AsyncMock()
    eng._drain_fills = AsyncMock()

    # Case 1: replace_exit_leg returns FILLED order -> True + poll_fills
    open_stop = SimpleNamespace(id="s1", symbol="NKE", side="sell", leg="stop", stop_price=32.14, status=OrderStatus.SUBMITTED)
    eng.broker.open_orders = AsyncMock(return_value=[open_stop])
    eng.broker.replace_exit_leg = AsyncMock(
        return_value=Order(id="s2", symbol="NKE", side=OrderSide.SELL, qty=614.0, order_type=OrderType.STOP, status=OrderStatus.FILLED)
    )
    assert await eng._sync_broker_protective_stop("NKE", 32.20) is True
    eng.broker.poll_fills.assert_awaited()

    # Case 2: No open stop leg and broker position already flat -> True + poll_fills
    eng.broker.poll_fills.reset_mock()
    eng.broker.open_orders = AsyncMock(return_value=[])
    eng.broker.positions = AsyncMock(return_value=[])
    assert await eng._sync_broker_protective_stop("NVDA", 138.76) is True
    eng.broker.poll_fills.assert_awaited()


@pytest.mark.asyncio
async def test_rc4_42210000_multi_attempt_widening_auto_heal(monkeypatch):
    assert _compute_healed_stop_price(668.0, False, 1) > _compute_healed_stop_price(668.0, False, 2)
    assert _compute_healed_stop_price(668.0, False, 2) > _compute_healed_stop_price(668.0, False, 3)

    broker = _make_broker()
    now = datetime(2026, 12, 18, 15, 32, tzinfo=UTC)
    attempted_stops = []

    async def fake_call(_fn, *args, **_kw):
        if _kw.get("label", "").startswith("submit_order"):
            req = args[0]
            attempted_stops.append(float(req.stop_price))
            if len(attempted_stops) == 1:
                raise RuntimeError('{"code":42210000,"market_price":"668","message":"stop price must be less than current price"}')
            if len(attempted_stops) == 2:
                raise RuntimeError('{"code":42210000,"market_price":"667.9","message":"stop price must be less than current price"}')
            return SimpleNamespace(
                id="qqq-healed-ok",
                client_order_id="cid-qqq",
                symbol="QQQ",
                side="sell",
                qty="15",
                order_type="stop",
                type="stop",
                status="new",
                filled_qty="0",
                filled_avg_price=None,
                stop_price=req.stop_price,
                limit_price=None,
                submitted_at=now,
                filled_at=None,
                legs=None,
            )
        raise AssertionError(f"Unexpected call {_kw}")

    broker._client = SimpleNamespace(submit_order=lambda *_a, **_kw: None)
    monkeypatch.setattr(legacy, "_call", fake_call)
    order = await broker.submit(
        OrderRequest(
            symbol="QQQ",
            side=OrderSide.SELL,
            qty=15.0,
            order_type=OrderType.STOP,
            stop_price=669.17,
            strategy="pis_protection",
            reason="repair",
        )
    )
    assert order.status == OrderStatus.SUBMITTED
    assert len(attempted_stops) == 3
    assert attempted_stops[2] < 667.9


@pytest.mark.asyncio
async def test_rc4_cancel_all_polls_pending_cancel_until_empty(monkeypatch):
    broker = _make_broker()
    broker._client = SimpleNamespace(cancel_orders=lambda: [], get_orders=lambda _r: [])
    poll_results = iter([[SimpleNamespace(id="pending-1")], []])

    async def fake_call(_fn, *_args, **kwargs):
        if kwargs.get("label") == "cancel_all_orders":
            return []
        return next(poll_results)

    monkeypatch.setattr(legacy, "_call", fake_call)
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    with patch("app.brokers.alpaca_hardened.applog.error") as mock_err:
        await broker.cancel_all()
    mock_err.assert_not_called()


# =============================================================================
# RC-5: Gross leverage cap, BP reserve, legacy_dynamic 0.50x, DB reconcile tool
# =============================================================================


def test_rc5_gross_leverage_cap_and_bp_reserve_prevent_overextension(open_clock):
    settings = Settings(mode="paper")
    rc = settings.risk_config()
    assert rc.max_gross_leverage == 2.0
    assert rc.min_buying_power_reserve == 1000.0

    bars = enrich(make_bars(120, price=500.0))
    px = float(bars["close"].iloc[-1])
    rm = RiskManager(
        RiskConfig(
            risk_per_trade_pct=2.0,
            max_gross_leverage=2.0,
            min_buying_power_reserve=1000.0,
            max_position_pct=25.0,
            enable_monte_carlo_gate=False,
        ),
        open_clock,
    )
    # Already $190k gross on $100k equity -> $10k headroom under 2.0x cap (preserves [1.5x, 2.0x) winners!)
    ctx = AccountContext(
        equity=100_000.0,
        cash=-90_000.0,
        buying_power=40_000.0,
        positions=[Position(symbol="AAPL", qty=950.0, avg_entry_price=200.0, market_price=200.0)],
        day_pnl=0.0,
        session_start_equity=100_000.0,
        peak_equity=100_000.0,
        day_trades_today=0,
        rolling_day_trades=0,
        is_paper=True,
    )
    sig = Signal(
        symbol="SPY",
        action=SignalAction.ENTER_LONG,
        price=px,
        stop_loss=px - 5.0,
        take_profit=px + 15.0,
        strategy="orb",
        confidence=0.8,
        reason="test",
    )
    decision = rm.evaluate_entry(sig, ctx, bars, now=MID_SESSION)
    # Only $10k gross headroom remains ($200k - $190k)
    assert decision.approved, decision.reason
    assert decision.order is not None
    assert decision.order.qty <= int(10_000.0 / px)


def test_rc5_legacy_dynamic_preserves_profit_075x_scaling(open_clock):
    cfg = RiskConfig(
        risk_per_trade_pct=1.5,
        max_position_pct=50.0,
        max_gross_leverage=4.0,
        min_buying_power_reserve=0.0,
        enable_monte_carlo_gate=False,
    )
    bars = enrich(make_bars(120, price=30.0))
    px = float(bars["close"].iloc[-1])
    rm = RiskManager(cfg, open_clock)
    rm.core_watchlist = {"AAPL"}
    ctx = AccountContext(
        equity=100_000.0,
        cash=100_000.0,
        buying_power=200_000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100_000.0,
        peak_equity=100_000.0,
        day_trades_today=0,
        rolling_day_trades=0,
        is_paper=True,
    )
    sig_legacy = Signal(
        symbol="WOLF",
        action=SignalAction.ENTER_LONG,
        price=px,
        stop_loss=px - 1.0,
        take_profit=px + 3.0,
        strategy="orb",
        confidence=0.8,
        reason="test",
        discovery_source=None,
    )
    decision = rm.evaluate_entry(sig_legacy, ctx, bars, now=MID_SESSION)
    assert decision.approved, decision.reason
    assert decision.order is not None
    # 1.5% * 0.75 = 1.125% of $100k = $1,125 / $1 stop = 1,125 shares (preserves prior winners!)
    assert decision.order.qty == 1125


def test_rc5_reconcile_dec18_db_dry_run_and_apply_on_temp_db(tmp_path):
    script_path = Path(__file__).parents[1] / "scripts" / "reconcile_dec18_db.py"
    spec = importlib.util.spec_from_file_location("reconcile_dec18_db", script_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(mod)

    db_file = tmp_path / "test_recon.db"
    Database(db_file)
    now = datetime(2026, 12, 18, 18, 10, 34, tzinfo=UTC)
    fills = [
        SimpleNamespace(
            id="fill-buy-1", client_order_id="c1", symbol="WOLF", side="buy",
            qty="100", filled_qty="100", filled_avg_price="30.00",
            order_type="market", limit_price=None, stop_price=None,
            position_intent="buy_to_open", submitted_at=now - timedelta(minutes=5), filled_at=now - timedelta(minutes=5),
        ),
        SimpleNamespace(
            id="720bc4c5-sell", client_order_id="c2", symbol="WOLF", side="sell",
            qty="100", filled_qty="100", filled_avg_price="30.89",
            order_type="stop", limit_price=None, stop_price="30.89",
            position_intent="sell_to_close", submitted_at=now - timedelta(minutes=4), filled_at=now,
        ),
    ]
    dry = mod.reconcile_db(db_file, "2026-12-18", "paper", "PA3KYO0RO", fills, apply=False)
    assert dry["applied"] is False
    assert dry["alpaca_fifo_pnl"] == 89.0
    assert "720bc4c5-sell" in dry["missing_order_ids"]

    applied = mod.reconcile_db(db_file, "2026-12-18", "paper", "PA3KYO0RO", fills, apply=True)
    assert applied["applied"] is True
    assert applied["backup_path"] is not None and Path(applied["backup_path"]).exists()

    second = mod.reconcile_db(db_file, "2026-12-18", "paper", "PA3KYO0RO", fills, apply=False)
    assert second["missing_order_ids"] == []
    assert second["missing_fill_progress_ids"] == []
