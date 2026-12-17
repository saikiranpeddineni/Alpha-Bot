"""Regression tests for the 10-session forensic remediation fixes (2026-12-16)."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.config import RiskConfig, Settings
from app.pis.exit_planner import ExitPlanner
from app.pis.models import (
    ExitAction,
    LifecycleState,
    PISConfig,
    PositionObservation,
    ThesisDrift,
    TradeHealth,
)
from app.strategies.base import StrategyContext
from app.strategies.bb_squeeze import BollingerBandSqueeze


def test_config_quarantines_and_loss_cap():
    rc = RiskConfig()
    ac = Settings()
    assert rc.max_loss_per_trade_usd == 0.0
    assert ac.max_loss_per_trade_usd == 750.0
    assert rc.enable_pullback_rearm is True
    assert ac.strategy_config["momentum"]["enabled"] is True
    assert ac.daily_profit_lock_pct == 2.0
    assert ac.daily_profit_defend_pct == 1.25
    assert ac.intraday_peak_trail_giveback_pct == 0.75
    rc_from_settings = ac.risk_config()
    assert rc_from_settings.daily_profit_lock_pct == 2.0
    assert rc_from_settings.daily_profit_defend_pct == 1.25
    assert rc_from_settings.intraday_peak_trail_giveback_pct == 0.75
    assert rc_from_settings.max_loss_per_trade_usd == 750.0


def test_pullback_rearm_rejects_afternoon_and_red_candle_long():
    from app.strategies.pullback_rearm import PullbackRearm

    strat = PullbackRearm()
    assert strat.default_params["rearm_vol_z_min"] == 1.0
    # 18:47 UTC = 13:47 ET (after 12:00 ET cutoff)
    afternoon_utc = datetime(2026, 12, 10, 18, 47, tzinfo=UTC)
    idx = pd.date_range(end=afternoon_utc, periods=40, freq="1min", tz=UTC)
    df = pd.DataFrame(
        {
            "open": 100.0,
            "high": 100.5,
            "low": 99.5,
            "close": 100.2,
            "ema9": 100.1,
            "ema20": 100.0,
            "vwap": 99.9,
            "atr14": 0.5,
            "vol_z": 1.5,
        },
        index=idx,
    )
    ctx = StrategyContext(now=afternoon_utc, position=None, regime=MagicMock(), equity=100_000.0)
    assert strat.on_bar(ctx, "SMCI", df) is None

    # Morning 15:15 UTC = 10:15 ET, but red candle (close < open) on long reclaim
    morning_utc = datetime(2026, 12, 14, 15, 15, tzinfo=UTC)
    idx2 = pd.date_range(end=morning_utc, periods=40, freq="1min", tz=UTC)
    df2 = df.copy()
    df2.index = idx2
    df2.iloc[-2, df2.columns.get_loc("close")] = 99.9
    df2.iloc[-1, df2.columns.get_loc("open")] = 100.4
    df2.iloc[-1, df2.columns.get_loc("close")] = 100.2  # red candle
    ctx2 = StrategyContext(now=morning_utc, position=None, regime=MagicMock(), equity=100_000.0)
    assert strat.on_bar(ctx2, "AVGO", df2) is None


def test_bb_squeeze_preserves_afternoon_window_until_1600_et():
    strat = BollingerBandSqueeze()
    assert strat.default_params["end_time"] == "16:00"
    # 21:05 UTC = 16:05 ET (after 16:00 ET cutoff)
    now_utc = datetime(2026, 12, 15, 21, 5, tzinfo=UTC)
    idx = pd.date_range(end=now_utc, periods=120, freq="1min", tz=UTC)
    df = pd.DataFrame(
        {
            "open": 177.0,
            "high": 177.5,
            "low": 176.8,
            "close": 177.2,
            "volume": 10000.0,
            "bb_width": 0.01,
            "bb_upper": 177.0,
            "bb_lower": 176.0,
            "bb_mid": 176.5,
            "vol_z": 2.0,
            "atr14": 0.5,
        },
        index=idx,
    )
    ctx = StrategyContext(now=now_utc, position=None, regime=MagicMock(), equity=100_000.0)
    assert strat.on_bar(ctx, "TWLO", df) is None


def test_pis_stale_sub_080r_green_turned_red_exits():
    planner = ExitPlanner(PISConfig())
    thesis = ThesisDrift(drift_score=0.2, adverse_excursion_r=0.1, is_degraded=False, stagnation_bars=22)
    health = TradeHealth(trend_score=0.6, momentum_score=0.6, volatility_score=0.6, volume_score=0.6, overall=0.60)
    obs = PositionObservation(
        symbol="ORCL",
        strategy="bb_squeeze",
        side=1.0,
        qty=185.0,
        entry_price=109.27,
        close=109.20,
        high=109.30,
        low=109.15,
        atr=0.50,
        initial_stop=107.54,
        current_stop=107.54,
        risk_per_share=1.73,
        r_multiple=-0.04,
        timestamp=datetime(2026, 12, 15, 17, 50, tzinfo=UTC),
        current_price=109.20,
        volume=10000.0,
    )
    # Should NOT trigger before 45 bars
    early = planner.synthesize_decision(
        obs=obs,
        lifecycle=LifecycleState.VALIDATED,
        health=health,
        thesis=thesis,
        runner_score=0.2,
        is_runner=False,
        target_stop=107.54,
        peak_r=0.55,
        trough_r=-0.10,
        history_len=20,
    )
    assert early.action == ExitAction.HOLD

    # Should trigger at >=45 bars when 0.45 <= peak_r < 0.80 and r_multiple <= 0.0
    late = planner.synthesize_decision(
        obs=obs,
        lifecycle=LifecycleState.VALIDATED,
        health=health,
        thesis=thesis,
        runner_score=0.2,
        is_runner=False,
        target_stop=107.54,
        peak_r=0.55,
        trough_r=-0.10,
        history_len=50,
    )
    assert late.action == ExitAction.FULL_EXIT


@pytest.mark.asyncio
async def test_alpaca_is_shortable_ttl_cache():
    from app.brokers.alpaca import AlpacaBroker

    broker = AlpacaBroker.__new__(AlpacaBroker)
    broker._shorting_enabled = True
    broker._shortable_cache = {}
    broker._shortable_cache_ts = {}
    broker._client = MagicMock()
    broker._client.get_account = MagicMock(return_value=SimpleNamespace(shorting_enabled=True))
    broker._client.get_asset = MagicMock(return_value=SimpleNamespace(shortable=True, easy_to_borrow=False))

    res = await broker.is_shortable("NVDA")
    assert res is False
    assert broker._shortable_cache["NVDA"] is False
    assert broker._client.get_asset.call_count == 1

    # Within 60s TTL, False is served from cache without hitting Alpaca REST again
    res_cached = await broker.is_shortable("NVDA")
    assert res_cached is False
    assert broker._client.get_asset.call_count == 1

    # Simulate TTL expiration (> 60s) and easy_to_borrow flipping to True
    broker._shortable_cache_ts["NVDA"] -= 65.0
    broker._client.get_asset = MagicMock(return_value=SimpleNamespace(shortable=True, easy_to_borrow=True))
    res2 = await broker.is_shortable("NVDA")
    assert res2 is True
    assert broker._shortable_cache["NVDA"] is True


@pytest.mark.asyncio
async def test_alpaca_hardened_is_shortable_ttl_cache():
    from app.brokers.alpaca_hardened import AlpacaBroker as HardenedBroker

    broker = HardenedBroker.__new__(HardenedBroker)
    broker._shorting_enabled = True
    broker._shortable_cache = {}
    broker._shortable_cache_ts = {}
    broker._client = MagicMock()
    broker._client.get_account = MagicMock(return_value=SimpleNamespace(shorting_enabled=True))
    broker._client.get_asset = MagicMock(return_value=SimpleNamespace(shortable=True, easy_to_borrow=False))

    assert await broker.is_shortable("NVDA") is False
    assert await broker.is_shortable("NVDA") is False
    assert broker._client.get_asset.call_count == 1

    broker._shortable_cache_ts["NVDA"] -= 65.0
    broker._client.get_asset = MagicMock(return_value=SimpleNamespace(shortable=True, easy_to_borrow=True))
    assert await broker.is_shortable("NVDA") is True
    assert broker._shortable_cache["NVDA"] is True


@pytest.mark.asyncio
async def test_reconciliation_drains_fills_before_orphan_drain():
    from app.core.reconciliation import TradingEngineReconciliationMixin

    class _DummyEngine(TradingEngineReconciliationMixin):
        pass

    eng = _DummyEngine()
    eng.mode = "paper"
    eng.broker = MagicMock()
    eng.broker.positions = AsyncMock(return_value=[])
    eng.broker.open_orders = AsyncMock(return_value=[])
    eng.portfolio = MagicMock()
    eng.portfolio._lots = {"CBRS": MagicMock(qty=180.0)}
    eng._position_reconciliation_mismatch_streak = 2
    eng.orphan_reconciliation_events = []

    async def _drain(_now):
        # Simulate fill processing closing the lot normally
        eng.portfolio._lots.pop("CBRS", None)

    eng._drain_fills = AsyncMock(side_effect=_drain)
    eng._reconcile_positions = MagicMock()

    now = datetime(2026, 12, 15, 18, 54, tzinfo=UTC)
    await eng._evaluate_position_reconciliation([], eng.portfolio._lots, [], {}, now)
    eng._drain_fills.assert_awaited_once()
    # Because _drain_fills closed CBRS, _reconcile_positions must NOT be called to pop it as an orphan
    eng._reconcile_positions.assert_not_called()


def test_intraday_peak_trailing_defend_floor_calculation():
    """Verify PortfolioTracker intraday_peak_equity isolates UTC session peak from all-time peak."""
    from datetime import date

    from app.portfolio.tracker import PortfolioTracker

    pt = PortfolioTracker()
    pt.peak_equity = 104_599.96  # All-time peak from prior session
    pt.session_date = date(2026, 12, 14)
    pt.roll_session(date(2026, 12, 15), 98_592.74)
    assert pt.peak_equity == 104_599.96
    assert pt.intraday_peak_equity == 98_592.74

    # Intraday run to +3.01% ($101,564.22)
    pt.mark_equity(101_564.22, datetime(2026, 12, 15, 16, 54, tzinfo=UTC))
    assert pt.intraday_peak_equity == 101_564.22

    # Checkpoint/restore preserves intraday_peak_equity
    cp = pt.checkpoint()
    pt2 = PortfolioTracker()
    pt2.restore_checkpoint(cp)
    assert pt2.intraday_peak_equity == 101_564.22

    # Dynamic defend floor: max(1.25%, 3.01% - 0.75%) = 2.26%
    defend_pct = 1.25
    trail_giveback = 0.75
    peak_day_pct = (pt2.intraday_peak_equity - 98_592.74) / 98_592.74 * 100.0
    effective_defend_pct = max(defend_pct, peak_day_pct - trail_giveback)
    assert round(effective_defend_pct, 2) == 2.26
    assert effective_defend_pct >= 2.25



def test_per_trade_dollar_peak_lock_exits_at_50pct_of_250_plus_peak():
    """Verify opt-in MUU-style +$314.90 winner exits FULL_EXIT if it pulls back below 50% ($157.45)."""
    # =============================================================================
    # [MODIFIED 2026-12-17]: Opt In Explicitly to Dollar Peak Lock (Default Now 0.0)
    # ORIGINAL INTENT: Verified dollar_peak_lock_arm_usd=250.0 behavior using PISConfig().
    # REASON FOR CHANGE: 1,818-trade 1m-bar replay showed default dollar_peak_lock_arm_usd=250.0
    #   destroyed -$4,095.25 at 5 bps slip by choking 42 large winners; default is now 0.0
    #   while explicit opt-in remains fully supported and tested here.
    # SAFE ROLLBACK: Previous line preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # planner = ExitPlanner(PISConfig())
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    planner = ExitPlanner(PISConfig(dollar_peak_lock_arm_usd=250.0))
    # =============================================================================
    thesis = ThesisDrift(drift_score=0.1, adverse_excursion_r=0.0, is_degraded=False, stagnation_bars=3)
    health = TradeHealth(trend_score=0.7, momentum_score=0.7, volatility_score=0.7, volume_score=0.7, overall=0.70)
    # 1361 shares * $0.25 risk/sh = $340.25 risk; peak_r=0.9255 -> peak_usd = $314.90
    obs = PositionObservation(
        symbol="MUU",
        strategy="orb",
        side=1.0,
        qty=1361.0,
        entry_price=14.83,
        close=14.93,
        high=15.06,
        low=14.92,
        atr=0.20,
        initial_stop=14.58,
        current_stop=14.58,
        risk_per_share=0.25,
        r_multiple=0.40,  # curr_usd = $136.10 <= $157.45 (50% of $314.90)
        timestamp=datetime(2026, 12, 16, 15, 10, tzinfo=UTC),
        current_price=14.93,
        volume=50000.0,
    )
    decision = planner.synthesize_decision(
        obs=obs,
        lifecycle=LifecycleState.VALIDATED,
        health=health,
        thesis=thesis,
        runner_score=0.5,
        is_runner=False,
        target_stop=14.58,
        peak_r=0.9255,
        trough_r=0.0,
        history_len=10,
    )
    assert decision.action == ExitAction.FULL_EXIT
    assert decision.exit_ratio == 1.0
