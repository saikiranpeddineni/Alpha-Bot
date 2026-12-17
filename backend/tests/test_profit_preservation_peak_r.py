"""Regression tests guaranteeing profitable trades are preserved and peak R is harvested."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.brokers.base import Fill
from app.core.domain import OrderSide, Regime
from app.pis.exit_planner import ExitPlanner
from app.pis.models import (
    ExitAction,
    LifecycleState,
    PISConfig,
    PositionObservation,
    ReasonCode,
    ThesisDrift,
    TradeHealth,
)
from app.pis.protection import AdaptiveProtectionPlanner
from app.portfolio.tracker import PortfolioTracker
from app.strategies.base import StrategyContext
from app.strategies.bb_squeeze import BollingerBandSqueeze
from app.strategies.pullback_rearm import PullbackRearm

ET = ZoneInfo("America/New_York")


def _make_obs(
    symbol: str,
    side: float,
    qty: float,
    entry: float,
    curr: float,
    init_stop: float,
    r_mult: float,
    atr: float = 0.50,
    ts: datetime | None = None,
) -> PositionObservation:
    risk = abs(entry - init_stop)
    return PositionObservation(
        timestamp=ts or datetime(2026, 12, 17, 15, 30, tzinfo=UTC),
        symbol=symbol,
        side=side,
        qty=qty,
        entry_price=entry,
        current_price=curr,
        high=max(entry, curr) + 0.05,
        low=min(entry, curr) - 0.05,
        close=curr,
        volume=50000.0,
        atr=atr,
        initial_stop=init_stop,
        risk_per_share=risk,
        current_stop=init_stop,
        r_multiple=r_mult,
    )


def test_default_pis_config_disables_destructive_dollar_lock_and_enables_peak_r_harvest():
    cfg = PISConfig()
    cfg.validate()
    assert cfg.dollar_peak_lock_arm_usd == 0.0
    assert cfg.enable_peak_r_harvest is True
    assert cfg.peak_r_harvest_arm_r == pytest.approx(1.00)
    assert cfg.peak_r_harvest_start_frac == pytest.approx(0.65)
    assert cfg.peak_r_harvest_end_frac == pytest.approx(0.75)
    # =============================================================================
    # [MODIFIED 2026-12-17]: Align Default giveback_pct_runner Expectation to 0.30
    # ORIGINAL INTENT: Asserted giveback_pct_runner == 0.25 from 7e35290.
    # REASON FOR CHANGE: 0.25 collapsed 2-bar causal peak capture at 2.0R into a 1-bar
    #   floor breach (breaking test_303_pis_causal_peak_capture.py). Calibrated to 0.30.
    # SAFE ROLLBACK: Previous line preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # assert cfg.giveback_pct_runner == pytest.approx(0.25)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    assert cfg.giveback_pct_runner == pytest.approx(0.30)
    # =============================================================================
    # Existing contracts remain untouched
    assert cfg.breakeven_trigger_r == pytest.approx(0.80)
    assert cfg.progressive_lock_trail_atr_mult >= 1.50
    assert cfg.min_locked_r == pytest.approx(0.25)


def test_high_notional_sub_1r_winner_not_choked_by_default_dollar_lock():
    """NBIZ/IREN-style +$300 peak at 0.79R pulling back to 0.35R must NOT trigger DOLLAR_PEAK_LOCK."""
    planner = ExitPlanner(PISConfig())
    health = TradeHealth(trend_score=0.7, momentum_score=0.7, volatility_score=0.7, volume_score=0.7, overall=0.70)
    thesis = ThesisDrift(drift_score=0.1, adverse_excursion_r=0.0, stagnation_bars=3, is_degraded=False)
    obs = _make_obs(
        symbol="NBIZ",
        side=1.0,
        qty=400.0,
        entry=50.0,
        curr=50.35,
        init_stop=49.0,  # $400 risk; peak 0.79R = +$316 > $250
        r_mult=0.35,
    )
    dec = planner.synthesize_decision(
        obs=obs,
        lifecycle=LifecycleState.VALIDATED,
        health=health,
        thesis=thesis,
        runner_score=0.6,
        is_runner=False,
        target_stop=49.0,
        peak_r=0.79,
        trough_r=0.0,
        history_len=10,
    )
    assert ReasonCode.DOLLAR_PEAK_LOCK not in dec.reason_codes
    assert dec.action != ExitAction.FULL_EXIT


def test_h3_peak_r_harvest_retains_65_to_75_pct_above_1r_for_long_and_short():
    """Peak >= 1.00R harvests >= 65% ramping to 75% at 1.50R+, preserving 0.80R-0.99R breathing room."""
    cfg = PISConfig()
    prot = AdaptiveProtectionPlanner(cfg)
    health = TradeHealth(trend_score=0.8, momentum_score=0.8, volatility_score=0.8, volume_score=0.8, overall=0.80)

    # 1) Long at 1.00R peak (entry=100, stop=98, risk=2.0) -> >= 100 + 2 * 0.65 = 101.30
    obs_long = _make_obs("AAPL", 1.0, 100.0, 100.0, 102.0, 98.0, r_mult=1.00, atr=0.50)
    f_1r = prot.compute_protection_floor(obs_long, peak_r=1.00, health=health)
    assert f_1r >= 101.30 - 1e-4

    # 2) Long at 1.25R peak -> harvest frac = 0.70 -> >= 100 + 2 * 1.25 * 0.70 = 101.75
    f_125 = prot.compute_protection_floor(obs_long, peak_r=1.25, health=health, previous_floor=f_1r)
    assert f_125 >= 101.75 - 1e-4

    # 3) Long at 2.00R peak -> harvest frac = 0.75 -> >= 100 + 2 * 2.00 * 0.75 = 103.00
    obs_2r = _make_obs("AAPL", 1.0, 100.0, 100.0, 104.0, 98.0, r_mult=2.00, atr=0.50)
    f_2r = prot.compute_protection_floor(obs_2r, peak_r=2.00, health=health, previous_floor=f_125)
    assert f_2r >= 103.00 - 1e-4

    # 4) Short at 1.50R peak (entry=100, stop=102, risk=2.0) -> <= 100 - 2 * 1.50 * 0.75 = 97.75
    obs_short = _make_obs("NVDA", -1.0, 100.0, 100.0, 97.0, 102.0, r_mult=1.50, atr=0.50)
    f_short = prot.compute_protection_floor(obs_short, peak_r=1.50, health=health)
    assert f_short <= 97.75 + 1e-4

    # 5) Sub-1.0R peak (0.90R) does NOT trigger 65% harvest lock (keeps noise breathing room)
    f_sub = prot.compute_protection_floor(obs_long, peak_r=0.90, health=health)
    assert f_sub < 100.0 + 2.0 * 0.90 * 0.65


def test_bb_squeeze_custom_params_without_end_time_keeps_afternoon_window():
    """Custom params lacking end_time must default to 16:00 ET, never silently 14:00 ET."""
    strat = BollingerBandSqueeze(params={"width_percentile_lookback": 100})
    assert strat.params["end_time"] == "16:00"

    # Build a synthetic afternoon frame at 14:35 ET (inside >14:00 ET high-PF window)
    # Remove end_time explicitly from params to verify fallback path too
    strat.params.pop("end_time", None)
    idx = pd.date_range("2026-12-16 12:30", periods=130, freq="min", tz=ET)
    closes = np.linspace(100.0, 102.0, 130)
    df = pd.DataFrame(
        {
            "open": closes - 0.05,
            "high": closes + 0.1,
            "low": closes - 0.1,
            "close": closes,
            "volume": np.full(130, 10000.0),
            "bb_width": np.full(130, 0.005),
            "bb_upper": closes + 0.05,
            "bb_lower": closes - 0.05,
            "atr14": np.full(130, 0.2),
            "vol_z": np.full(130, 2.0),
            "vwap": closes - 0.5,
            "ema20": closes - 0.2,
            "ema50": closes - 0.6,
        },
        index=idx,
    )
    ctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.TREND_UP,
        now=idx[-1].to_pydatetime().astimezone(UTC),
    )
    # Verify fallback doesn't block 14:35 ET via end_time cutoff (source check + call safety)
    import inspect
    src = inspect.getsource(BollingerBandSqueeze.on_bar)
    assert 'p.get("end_time", "16:00")' in src
    _ = strat.on_bar(ctx, "AVGO", df)


def test_pullback_rearm_preserves_short_vwap_slack_and_keeps_strict_long_filter():
    import inspect
    src = inspect.getsource(PullbackRearm.on_bar)
    assert "long_aligned = ema20 > vwap and close > vwap and close > open_px" in src
    assert "short_aligned = ema20 <= (vwap + 0.2 * atr) and close < vwap" in src


def test_portfolio_tracker_persists_peak_r_on_closed_trades():
    pt = PortfolioTracker()
    t0 = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)
    pt.on_fill(
        Fill(order_id="e1", symbol="MU", side=OrderSide.BUY, qty=100.0, price=100.0, strategy="orb", ts=t0),
        initial_stop=98.0,
    )
    trade = pt.on_fill(
        Fill(order_id="x1", symbol="MU", side=OrderSide.SELL, qty=100.0, price=102.0, strategy="orb", reason="stop_loss", ts=t0 + timedelta(minutes=15)),
        peak_price=103.50,
        trough_price=99.50,
        initial_stop=98.0,
    )
    assert trade is not None
    # risk = $2.00/sh, mfe = $3.50/sh -> peak_r = 1.75R
    assert trade.peak_r == pytest.approx(1.75)
    assert trade.r_multiple == pytest.approx(1.0)


def test_h3_peak_r_harvest_skips_scale_out_runner_threshold():
    """H3 protects unscaled 1.00R-1.99R positions without overriding >= scale_out_target_r runners."""
    cfg = PISConfig(enable_scale_out=True, scale_out_target_r=1.0, giveback_pct_runner=0.30)
    prot = AdaptiveProtectionPlanner(cfg)
    health = TradeHealth(trend_score=0.8, momentum_score=0.8, volatility_score=0.8, volume_score=0.8, overall=0.80)
    obs = _make_obs("AAPL", 1.0, 100.0, 100.0, 105.0, 95.0, r_mult=1.00, atr=2.0)
    floor_at_scale_out = prot.compute_protection_floor(obs, peak_r=1.00, health=health)
    # Without H3 override, progressive lock at 1.00R stays well below 0.65R (103.25)
    assert floor_at_scale_out < 103.25

    cfg_no_scale = PISConfig(enable_scale_out=False, scale_out_target_r=1.0, giveback_pct_runner=0.30)
    floor_no_scale = AdaptiveProtectionPlanner(cfg_no_scale).compute_protection_floor(obs, peak_r=1.00, health=health)
    assert floor_no_scale >= 103.25 - 1e-4


def test_inverse_etf_regime_matrix_polarity_allows_trend_down_long_and_blocks_trend_up_long():
    """INVERSE_ETFS map ENTER_LONG to posture.allow_short and ENTER_SHORT to posture.allow_long."""
    from app.core.domain import Signal, SignalAction
    from app.strategies.pipeline import SignalPipeline

    idx = pd.date_range("2026-12-16 14:30", periods=60, freq="min", tz=UTC)
    closes = np.linspace(50.0, 51.0, 60)
    df = pd.DataFrame(
        {
            "open": closes - 0.05,
            "high": closes + 0.1,
            "low": closes - 0.1,
            "close": closes,
            "volume": np.full(60, 50_000.0),
            "atr14": np.full(60, 0.5),
            "vwap": closes - 0.1,
            "ema20": closes - 0.05,
            "ema50": closes - 0.15,
            "rsi14": np.full(60, 55.0),
            "adx14": np.full(60, 25.0),
            "vol_z": np.full(60, 1.5),
        },
        index=idx,
    )
    # =============================================================================
    # [MODIFIED 2026-12-17]: Pass Required model Argument to SignalPipeline
    # ORIGINAL INTENT: Verified INVERSE_ETFS + RegimeMatrix polarity in SignalPipeline.
    # REASON FOR CHANGE: SignalPipeline.__init__ requires model=SignalModel(...).
    # SAFE ROLLBACK: Previous line preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # pipe = SignalPipeline()
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    from app.ai.model import SignalModel
    from app.config import MODELS_DIR, get_settings
    _settings = get_settings()
    pipe = SignalPipeline(model=SignalModel(models_dir=MODELS_DIR), risk_config=_settings.risk_config(), settings=_settings)
    # =============================================================================
    long_sig = Signal(
        symbol="SOXS",
        action=SignalAction.ENTER_LONG,
        confidence=0.80,
        strategy="test",
        reason="inverse long polarity test",
        price=51.0,
        stop_loss=50.0,
        take_profit=53.0,
    )
    short_sig = Signal(
        symbol="SOXS",
        action=SignalAction.ENTER_SHORT,
        confidence=0.80,
        strategy="test",
        reason="inverse short polarity test",
        price=51.0,
        stop_loss=52.0,
        take_profit=49.0,
    )

    _, rej_down_long = pipe.process("SOXS", df, [long_sig], Regime.TREND_DOWN)
    assert not any("RegimeMatrix:" in r for _, r in rej_down_long)

    _, rej_up_long = pipe.process("SOXS", df, [long_sig], Regime.TREND_UP)
    assert any("Inverse ETF long prohibited" in r or "RegimeMatrix:" in r for _, r in rej_up_long)

    _, rej_up_short = pipe.process("SOXS", df, [short_sig], Regime.TREND_UP)
    assert not any("RegimeMatrix:" in r for _, r in rej_up_short)

    _, rej_down_short = pipe.process("SOXS", df, [short_sig], Regime.TREND_DOWN)
    assert any("RegimeMatrix: short entries suppressed" in r for _, r in rej_down_short)


@pytest.mark.asyncio
async def test_scanner_honors_higher_min_price_during_market_hours():
    """Stage 1 enforces at least $5.00 default AND honors stricter cfg.min_price (e.g. $10)."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from app.config import RiskConfig
    from app.core.scanner import MarketScanner

    now_rth = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)  # 10:00 AM ET
    idx = pd.date_range(end=now_rth, periods=15, freq="D", tz="UTC")
    df8 = pd.DataFrame({
        "open": np.full(15, 8.0), "high": np.full(15, 8.5), "low": np.full(15, 7.5),
        "close": np.full(15, 8.0), "volume": np.full(15, 5_000_000.0),
    }, index=idx)
    dm = MagicMock()
    dm.multi_history = AsyncMock(return_value={})
    dm.history = AsyncMock(return_value=df8)
    dm.provider = SimpleNamespace(__class__=SimpleNamespace(__name__="AlpacaDataProvider"))

    scanner = MarketScanner(dm, ["SPY"], risk_config=RiskConfig(min_price=10.0, min_avg_dollar_volume=1_000_000.0))
    cands = await scanner._stage1_prefilter_parallel(as_of=now_rth, symbols=["MSFT"])
    assert len(cands) == 0
    assert scanner._last_stage1_rejections.get("PRICE_FILTER", 0) == 1
