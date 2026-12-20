"""Regression tests for Option B: Watchdog open grace/churn sync, warm anchor skip,
non-replay IEX cache tolerance, and Stage 3 batched multi_history + thread offload.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.core.domain import EngineState
from app.core.engine import TradingEngine
from app.core.scanner import MarketScanner, ScannerOutcome
from app.data.base import CachePolicy, HistoricalDataCoverageError
from app.data.manager import DataManager
from app.data.session_coverage import _expected_sessions
from app.portfolio.tracker import PortfolioTracker

ET = ZoneInfo("America/New_York")


def _make_1min_df(index: pd.DatetimeIndex, base_price: float = 100.0) -> pd.DataFrame:
    n = len(index)
    closes = base_price + np.sin(np.linspace(0, 12, n)) * 2.0 + np.linspace(0, 1.5, n)
    return pd.DataFrame(
        {
            "open": closes - 0.1,
            "high": closes + 0.3,
            "low": closes - 0.3,
            "close": closes,
            "volume": np.full(n, 2500.0),
        },
        index=index,
    )


def _make_sparse_iex_history(end_utc: datetime, days: int = 20, keep_every_nth_drop: int = 4) -> pd.DataFrame:
    """Build ~75% completeness IEX-like 1Min history over XNYS sessions ending near end_utc."""
    start_utc = end_utc - timedelta(days=days)
    sessions = _expected_sessions(start_utc, end_utc)
    frames = []
    for _, expected_et in sessions:
        expected_utc = expected_et.tz_convert(UTC)
        # Drop ~25% of interior minutes so strict 95% completeness fails.
        mask = np.ones(len(expected_utc), dtype=bool)
        if len(expected_utc) > 10:
            for i in range(2, len(expected_utc) - 2, keep_every_nth_drop):
                mask[i] = False
        kept = expected_utc[mask]
        frames.append(_make_1min_df(kept))
    return pd.concat(frames).sort_index()


def _build_minimal_engine(clock_now: datetime) -> TradingEngine:
    engine = object.__new__(TradingEngine)
    engine.state = EngineState.RUNNING
    engine.watchlist = ["AAPL", "MSFT", "INTC"]
    engine.user_watchlist = []
    engine.scanned_watchlist = ["AAPL", "MSFT", "INTC"]
    engine.scanned_watchlist_ttl = {}
    engine.scanned_watchlist_expires_at = {}
    engine.scanner_context = {}
    engine.scanner_status = {}
    engine._scanner_forensics = []
    engine._scanner = None
    engine._scanner_data = None
    engine._scanner_lock = None
    engine._scanner_task = None
    engine._event_monitor_task = None
    engine._trainer_task = None
    engine.trainer = None
    engine._cached_raw_regime = None
    engine.last_safety_decision = None
    engine._last_scan_date = None
    engine._last_intraday_scan_min = None
    engine.portfolio = PortfolioTracker()
    engine.risk_config = SimpleNamespace(
        data_gap_threshold_secs=180.0,
        scanner_watchlist_ttl=30,
        min_price=5.0,
        enable_autonomous_scanner=False,
        regime_ml_thresholds={},
        ml_confidence_threshold=0.5,
        stress_ml_confidence_threshold=0.52,
    )
    engine._data_gap_symbols = set()
    engine._last_data_bar_ts = {}
    engine.last_bar_received_at = {}
    engine.feed_staleness_status = {}
    engine.system_health = "NORMAL"
    engine.allow_new_entries = True
    engine.reconciliation_mismatch = False
    engine.reconciliation_failed = False
    engine.vix_unavailable = False
    engine._flatten_at_open = False
    engine._tick_count = 0
    engine._engine_started_at = clock_now - timedelta(minutes=30)
    engine._last_event_monitor_min = None
    engine._last_scan_min = None
    engine._last_premarket_scan_completed_at = None
    engine._scanner_retry_after = None
    engine.replay_fast_path = False
    engine.pipeline = MagicMock()
    engine.pipeline.ml_threshold = 0.5
    engine.risk = MagicMock()
    engine.risk.evaluate = MagicMock()
    engine.broker = MagicMock()
    engine.broker.positions = AsyncMock(return_value=[])
    engine.broker.open_orders = AsyncMock(return_value=[])
    engine.broker.poll_fills = AsyncMock(return_value=[])
    engine.db = MagicMock()
    engine.publish = MagicMock()
    engine.status = MagicMock(return_value={})
    engine.quotes_payload = MagicMock(return_value={})
    engine._reconcile_pending_submissions = AsyncMock()
    engine._check_system_heartbeat = AsyncMock()
    engine._drain_fills = AsyncMock()
    engine._record_scanner_forensics = MagicMock()
    engine._manage_positions = AsyncMock()
    engine._evaluate_symbol = AsyncMock()

    class _Clock:
        def __init__(self, dt: datetime):
            self.dt = dt

        def now(self) -> datetime:
            return self.dt

        def now_utc(self) -> datetime:
            return self.dt

        def is_open(self) -> bool:
            return True

    engine.clock = _Clock(clock_now)
    return engine


@pytest.mark.asyncio
async def test_per_symbol_watchdog_open_grace_and_post_0933_detection():
    """Per-symbol 180s DATA_STALE must NOT fire before 09:33 ET, and MUST fire at/after 09:33 ET."""
    open_plus_27s = datetime(2026, 12, 18, 9, 30, 27, tzinfo=ET).astimezone(UTC)
    engine = _build_minimal_engine(open_plus_27s)
    engine.data = MagicMock()
    engine.data.poll = AsyncMock(return_value={})
    engine._last_scan_date = open_plus_27s.astimezone(ET).date()
    engine.last_bar_received_at["INTC"] = open_plus_27s - timedelta(seconds=435)
    engine._last_data_bar_ts["INTC"] = open_plus_27s - timedelta(seconds=5)
    engine.feed_staleness_status["INTC"] = "OK"

    # Stop cleanly right after watchdog runs (at poll_fills) so we never swallow pre-watchdog errors.
    class _PostWatchdogStop(RuntimeError):
        pass

    engine.broker.poll_fills = AsyncMock(side_effect=_PostWatchdogStop("reached post-watchdog"))

    with pytest.raises(_PostWatchdogStop):
        await engine._tick(now=open_plus_27s)

    assert engine.feed_staleness_status.get("INTC") != "DATA_STALE"
    assert "INTC" not in engine._data_gap_symbols

    # Now advance to 09:33:10 ET -> genuine stale feed MUST mark DATA_STALE and block via _data_gap_symbols
    after_grace = datetime(2026, 12, 18, 9, 33, 10, tzinfo=ET).astimezone(UTC)
    engine.clock.dt = after_grace
    engine.last_bar_received_at["INTC"] = after_grace - timedelta(seconds=220)
    with pytest.raises(_PostWatchdogStop):
        await engine._tick(now=after_grace)

    assert engine.feed_staleness_status.get("INTC") == "DATA_STALE"
    assert "INTC" in engine._data_gap_symbols


@pytest.mark.asyncio
async def test_outside_regular_session_clears_last_bar_received_at():
    """Pre-market ticks must clear last_bar_received_at so stale pre-market timestamps cannot bleed."""
    premarket = datetime(2026, 12, 18, 9, 15, 0, tzinfo=ET).astimezone(UTC)
    engine = _build_minimal_engine(premarket)
    engine.data = MagicMock()
    engine.data.poll = AsyncMock(return_value={})
    engine.last_bar_received_at["NVDA"] = premarket - timedelta(seconds=1200)
    engine.feed_staleness_status["NVDA"] = "DATA_STALE"
    engine._data_gap_symbols.add("NVDA")
    engine._last_data_bar_ts["NVDA"] = premarket - timedelta(seconds=1200)

    class _PostWatchdogStop(RuntimeError):
        pass

    engine.broker.poll_fills = AsyncMock(side_effect=_PostWatchdogStop("reached post-watchdog"))

    with pytest.raises(_PostWatchdogStop):
        await engine._tick(now=premarket)

    assert engine.last_bar_received_at == {}
    assert engine.feed_staleness_status == {}
    assert engine._data_gap_symbols == set()
    assert engine._last_data_bar_ts == {}


@pytest.mark.asyncio
async def test_intraday_watchlist_refresh_syncs_watchdog_state_with_post_warmup_clock():
    """Re-added symbols get fresh post-warmup watchdog timestamps; removed symbols are popped."""
    pre_scan = datetime(2026, 12, 18, 10, 0, 0, tzinfo=ET).astimezone(UTC)
    post_warmup = pre_scan + timedelta(seconds=250)
    engine = _build_minimal_engine(pre_scan)
    engine.scanned_watchlist = ["NVDL", "MSFT"]
    engine.watchlist = ["NVDL", "MSFT"]
    # Simulate stale timestamps from earlier in session
    stale_ts = pre_scan - timedelta(seconds=782)
    engine.last_bar_received_at["NVDL"] = stale_ts
    engine.last_bar_received_at["CRWV"] = stale_ts
    engine.feed_staleness_status["NVDL"] = "DATA_STALE"
    engine.feed_staleness_status["CRWV"] = "DATA_STALE"
    engine._last_data_bar_ts["NVDL"] = stale_ts
    engine._last_data_bar_ts["CRWV"] = stale_ts
    engine._data_gap_symbols.update({"NVDL", "CRWV"})

    async def _advance_clock_on_warmup(_symbols):
        engine.clock.dt = post_warmup

    engine.data = MagicMock()
    engine.data.warmup = AsyncMock(side_effect=_advance_clock_on_warmup)

    fake_scanner = MagicMock()
    fake_scanner._gap_scanner = SimpleNamespace(min_price=5.0)
    fake_scanner.run = AsyncMock(return_value=(ScannerOutcome.SUCCESS_NONEMPTY, ["MSFT", "CRWV"]))
    fake_scanner.get_last_scans = MagicMock(return_value=[])
    fake_scanner._last_discovery_telemetry = None

    with patch("app.core.scanner.MarketScanner", return_value=fake_scanner):
        await engine.run_market_scanner(is_intraday=True)

    # CRWV was re-added -> must hold post-warmup timestamp, OK status, and cleared gap flag
    assert engine.last_bar_received_at["CRWV"] == post_warmup
    assert engine._last_data_bar_ts["CRWV"] == post_warmup
    assert engine.feed_staleness_status["CRWV"] == "OK"
    assert "CRWV" not in engine._data_gap_symbols

    # NVDL was removed -> all watchdog entries must be popped
    assert "NVDL" not in engine.last_bar_received_at
    assert "NVDL" not in engine._last_data_bar_ts
    assert "NVDL" not in engine.feed_staleness_status
    assert "NVDL" not in engine._data_gap_symbols


@pytest.mark.asyncio
async def test_warmup_skips_fresh_core_anchors_but_warms_cold_stale_or_explicit(tmp_path: Path):
    """DataManager.warmup skips already-warm fresh ^VIX/SPY/QQQ unless cold, stale, or requested."""
    fetched: list[str] = []

    class _Provider:
        name = "mock_alpaca"

        async def get_bars(self, symbol, timeframe, limit=None, start=None, end=None):
            fetched.append(symbol.upper())
            now = datetime.now(UTC)
            idx = pd.date_range(end=now - timedelta(minutes=2), periods=5, freq="1min", tz=UTC)
            return _make_1min_df(idx)

        async def close(self):
            return None

    dm = DataManager(_Provider(), tmp_path / "cache.db")
    fresh_now = datetime.now(UTC)
    fresh_idx = pd.date_range(end=fresh_now - timedelta(minutes=2), periods=5, freq="1min", tz=UTC)
    fresh_df = _make_1min_df(fresh_idx)

    with patch("app.data.yahoo.YahooProvider", _Provider):
        # Cold boot: warms AAPL + ^VIX, SPY, QQQ
        await dm.warmup(["AAPL"])
        assert set(fetched) == {"AAPL", "^VIX", "SPY", "QQQ"}

        # Incremental warmup while anchors are fresh: skips ^VIX, SPY, QQQ
        fetched.clear()
        await dm.warmup(["MSFT"])
        assert fetched == ["MSFT"]

        # Explicit request for SPY: must still warm SPY
        fetched.clear()
        await dm.warmup(["SPY"])
        assert fetched == ["SPY"]

        # Stale anchor (>600s old): must re-warm QQQ
        fetched.clear()
        dm._frames["QQQ"] = fresh_df
        dm._last_closed_ts["QQQ"] = pd.Timestamp(fresh_now - timedelta(seconds=900))
        await dm.warmup(["NVDA"])
        assert set(fetched) == {"NVDA", "QQQ"}

    await dm.close()


@pytest.mark.asyncio
async def test_multi_history_relaxed_iex_vs_strict_immutable_replay(tmp_path: Path):
    """relaxed_iex_cache hits sparse-but-fresh IEX cache; default & IMMUTABLE stay strict."""
    end_utc = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)  # 10:00 ET
    start_utc = end_utc - timedelta(days=20)
    sparse_df = _make_sparse_iex_history(end_utc, days=20)

    provider = MagicMock()
    provider.name = "mock_alpaca"
    provider.get_bars = AsyncMock(return_value=sparse_df)
    provider.get_multi_bars = AsyncMock(return_value={"WOLF": sparse_df})
    provider.close = AsyncMock()

    dm = DataManager(provider, tmp_path / "bars.db")
    dm.cache.upsert("WOLF", "1Min", sparse_df)

    # 1. Default strict mode MUST miss cache (completeness < 95%) and hit provider
    res_strict = await dm.multi_history(["WOLF"], "1Min", start_utc, end_utc, prefer_cache=True)
    assert len(res_strict["WOLF"]) == len(sparse_df)
    assert provider.get_multi_bars.call_count == 1

    # 2. Relaxed non-replay live mode MUST hit cache without calling provider
    provider.get_multi_bars.reset_mock()
    res_relaxed = await dm.multi_history(
        ["WOLF"], "1Min", start_utc, end_utc, prefer_cache=True, relaxed_iex_cache=True
    )
    assert len(res_relaxed["WOLF"]) == len(sparse_df)
    provider.get_multi_bars.assert_not_called()

    # 3. Stale cache (>2h behind end) MUST miss even with relaxed_iex_cache=True
    later_end = end_utc + timedelta(hours=3)
    res_stale = await dm.multi_history(
        ["WOLF"], "1Min", start_utc, later_end, prefer_cache=True, relaxed_iex_cache=True
    )
    assert len(res_stale["WOLF"]) > 0
    assert provider.get_multi_bars.call_count == 1

    # 4. IMMUTABLE_CACHE_ONLY (Replay) MUST remain strict even if relaxed_iex_cache=True is passed
    provider.get_multi_bars.reset_mock()
    with pytest.raises(HistoricalDataCoverageError):
        await dm.multi_history(
            ["WOLF"],
            "1Min",
            start_utc,
            end_utc,
            prefer_cache=True,
            cache_policy=CachePolicy.IMMUTABLE_CACHE_ONLY,
            relaxed_iex_cache=True,
        )
    provider.get_multi_bars.assert_not_called()

    await dm.close()


@pytest.mark.asyncio
async def test_stage3_batches_multi_history_offloads_features_and_respects_replay():
    """Live Stage 3 uses multi_history(relaxed_iex_cache=True) and runs build_training_set off loop."""
    end_utc = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
    idx = pd.date_range(end=end_utc, periods=650, freq="1min", tz=UTC)
    df_a = _make_1min_df(idx, 100.0)
    df_b = _make_1min_df(idx, 200.0)

    captured_kwargs: list[dict] = []

    async def _fake_multi_history(
        symbols, timeframe, start, end, prefer_cache=True, cache_policy=None, relaxed_iex_cache=False
    ):
        captured_kwargs.append(
            {"symbols": list(symbols), "prefer_cache": prefer_cache, "relaxed_iex_cache": relaxed_iex_cache}
        )
        return {"AAA": df_a, "BBB": df_b}

    dm = MagicMock()
    dm.multi_history = AsyncMock(side_effect=_fake_multi_history)
    dm.history = AsyncMock(side_effect=AssertionError("Should use batched multi_history"))

    scanner = MarketScanner(dm, ["SPY"])
    main_thread_id = threading.get_ident()
    worker_thread_ids: list[int] = []

    from app.ai.features import build_training_set as real_bts

    def _spy_bts(frame):
        worker_thread_ids.append(threading.get_ident())
        return real_bts(frame)

    with patch("app.core.scanner.build_training_set", side_effect=_spy_bts):
        res_live = await scanner._stage3_ml_validate([{"symbol": "AAA"}, {"symbol": "BBB"}], as_of=None)

    assert len(res_live) == 2
    assert captured_kwargs == [
        {"symbols": ["AAA", "BBB"], "prefer_cache": True, "relaxed_iex_cache": True}
    ]
    assert worker_thread_ids and all(tid != main_thread_id for tid in worker_thread_ids)

    # Replay mode (as_of provided): MUST NOT pass relaxed_iex_cache=True
    captured_kwargs.clear()
    await scanner._stage3_ml_validate([{"symbol": "AAA"}, {"symbol": "BBB"}], as_of=end_utc)
    assert captured_kwargs == [
        {"symbols": ["AAA", "BBB"], "prefer_cache": True, "relaxed_iex_cache": False}
    ]


@pytest.mark.asyncio
async def test_stage3_handles_legacy_mock_multi_history_without_relaxed_kwarg():
    """Tests mocking multi_history without relaxed_iex_cache parameter continue to work cleanly."""
    end_utc = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
    idx = pd.date_range(end=end_utc, periods=600, freq="1min", tz=UTC)
    df_a = _make_1min_df(idx, 50.0)

    async def _legacy_mh(symbols, timeframe, start, end, prefer_cache=True):
        return {s: df_a for s in symbols}

    dm = MagicMock()
    dm.multi_history = AsyncMock(side_effect=_legacy_mh)
    dm.history = AsyncMock(return_value=df_a)

    scanner = MarketScanner(dm, ["SPY"])
    res = await scanner._stage3_ml_validate([{"symbol": "AAA"}], as_of=None)
    assert len(res) == 1
    assert isinstance(res[0]["auc"], float)
