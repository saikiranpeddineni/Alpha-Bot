"""DataManager -- the engine's single window onto market data.

Wraps the active provider with rolling in-memory frames, closed-bar
detection, timeframe resampling, quote fallbacks and the SQLite history
cache used by backtests and ML training.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd

from app.core.applog import applog
from app.core.domain import Quote
from app.data.base import (
    CachePolicy,
    DataProvider,
    HistoricalDataCoverageError,
    empty_bars,
    resample_bars,
)
# =============================================================================
# [MODIFIED 2026-12-20]: Import _expected_sessions for Non-Replay IEX Cache Check
# ORIGINAL INTENT: Only imported validate_requested_session_coverage for strict 95% checks.
# REASON FOR CHANGE: Live non-replay Stage 3 ML validation over DataFeed.IEX uses session
#   awareness without weakening strict validate_requested_session_coverage for Replay/training.
# SAFE ROLLBACK: Previous import preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# from app.data.session_coverage import validate_requested_session_coverage
# -----------------------------------------------------------------------------
# [NEW CODE]:
from app.data.session_coverage import _expected_sessions, validate_requested_session_coverage
# =============================================================================
from app.data.store import BarCache
from app.data.synthetic import SyntheticProvider

CLOSED_BAR_GRACE_SEC = 3.0


def make_provider(name: str, settings) -> DataProvider:  # noqa: ANN001
    """Data provider factory. Register new providers here."""
    if name == "synthetic":
        return SyntheticProvider()
    if name == "yahoo":
        from app.data.yahoo import YahooProvider

        return YahooProvider()
    if name == "alpaca":
        from app.data.alpaca_data import AlpacaDataProvider

        return AlpacaDataProvider(settings.alpaca_api_key, settings.alpaca_api_secret)
    raise ValueError(f"Unknown data provider {name!r}")


class DataManager:
    # VIX is a slow-moving risk input polled via Yahoo (unofficial API, no rate
    # limit headroom). A short TTL cache keeps the engine tick from hammering
    # Yahoo once per poll while staying fresh enough for regime gating.
    VIX_POLL_TTL_SEC = 60.0

    def __init__(self, provider: DataProvider, cache_path: Path, max_rows: int = 3000) -> None:
        self.provider = provider
        self.cache = BarCache(cache_path)
        self.max_rows = max_rows
        self._frames: dict[str, pd.DataFrame] = {}
        self._last_closed_ts: dict[str, pd.Timestamp] = {}
        self.provenance: dict[str, dict] = {}
        self.cache_policy: str = "default"
        self._vix_last_poll: dict[str, datetime] = {}

    @property
    def is_synthetic(self) -> bool:
        return isinstance(self.provider, SyntheticProvider)

    # ---- live rolling frames ----

    async def warmup(self, symbols: list[str], lookback_bars: int = 800) -> None:
        # =============================================================================
        # [MODIFIED 2026-12-20]: Skip Already-Warm Core Anchors (^VIX, SPY, QQQ) on Incremental Warmup
        # ORIGINAL INTENT: Always appended ^VIX, SPY, QQQ so market regime context was populated
        #   regardless of which watchlist symbols were passed.
        # REASON FOR CHANGE: On every intraday watchlist churn, warmup() re-fetched 2000 bars each
        #   for ^VIX, SPY, and QQQ even when already warm and fresh (~4-6s + 3 calls per refresh).
        #   Now skips anchors not explicitly requested when their cached frame is non-empty and
        #   fresh (< 600s since last closed bar).
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # extended = list(symbols)
        # if not self.is_synthetic:
        #     for v in ["^VIX", "SPY", "QQQ"]:
        #         if v not in extended:
        #             extended.append(v)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        requested_upper = {s.upper() for s in symbols}
        extended = list(symbols)
        if not self.is_synthetic:
            now_utc = datetime.now(UTC)
            for v in ["^VIX", "SPY", "QQQ"]:
                if v in requested_upper:
                    continue
                existing_df = self._frames.get(v)
                last_ts = self._last_closed_ts.get(v)
                if existing_df is not None and not existing_df.empty and last_ts is not None:
                    last_dt = last_ts.to_pydatetime() if hasattr(last_ts, "to_pydatetime") else last_ts
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=UTC)
                    if (now_utc - last_dt).total_seconds() < 600.0:
                        continue
                if v not in extended:
                    extended.append(v)
        # =============================================================================
        for symbol in extended:
            symbol = symbol.upper()
            try:
                provider = self.provider
                if symbol in ("VIX", "^VIX") and not self.is_synthetic:
                    from app.data.yahoo import YahooProvider
                    provider = YahooProvider()

                # Market regime needs 20 hourly bars (approx 1300 1-min bars) for SPY/QQQ
                fetch_limit = 2000 if symbol in ("SPY", "QQQ", "VIX", "^VIX") else lookback_bars
                df = await provider.get_bars(symbol, "1Min", limit=fetch_limit)
            except Exception as exc:  # noqa: BLE001
                applog.error("data", f"{symbol}: warmup failed: {exc}")
                df = empty_bars()
            self._frames[symbol] = df
            closed = self._closed_slice(df)
            if not closed.empty:
                self._last_closed_ts[symbol] = closed.index[-1]
            applog.info("data", f"{symbol}: warmed up with {len(df)} bars ({provider.name})")

    def _closed_slice(self, df: pd.DataFrame) -> pd.DataFrame:
        """Bars whose 1-minute window has fully elapsed (synthetic bars are always closed)."""
        if df.empty or self.is_synthetic:
            return df
        cutoff = pd.Timestamp(datetime.now(UTC) - timedelta(seconds=60 + CLOSED_BAR_GRACE_SEC))
        return df[df.index <= cutoff]

    async def poll(self, symbols: list[str]) -> dict[str, pd.DataFrame]:
        """Fetch newest bars; return {symbol: frame_of_newly_closed_bars}."""
        extended = list(symbols)
        if not self.is_synthetic:
            for v in ["^VIX"]:
                if v not in extended:
                    extended.append(v)

        if self.is_synthetic:
            for symbol in extended:
                self.provider._ensure(symbol)  # type: ignore[attr-defined]
            self.provider.advance()  # type: ignore[attr-defined]

        new_closed: dict[str, pd.DataFrame] = {}

        # Split symbols by provider
        yahoo_symbols = []
        default_symbols = []
        for symbol in extended:
            symbol = symbol.upper()
            if symbol in ("VIX", "^VIX") and not self.is_synthetic:
                yahoo_symbols.append(symbol)
            else:
                default_symbols.append(symbol)

        # Batch fetch from default provider if supported
        tails = {}
        multi_supported = hasattr(self.provider, "get_multi_bars")
        if multi_supported and default_symbols:
            try:
                tails.update(await self.provider.get_multi_bars(default_symbols, "1Min", limit=30))
            except Exception as exc:
                applog.warning("data", f"Batched poll failed: {exc}")
                # Do NOT fall back to sequential loop; it will spam the API and cause massive async latency.

        # Fetch sequentially only if batching is NOT supported.
        # If batching is supported, any missing symbol simply has no data right now.
        if not multi_supported:
            for symbol in default_symbols:
                if symbol not in tails:
                    try:
                        tails[symbol] = await self.provider.get_bars(symbol, "1Min", limit=30)
                    except Exception as exc:
                        applog.warning("data", f"{symbol}: poll failed: {exc}")

        for symbol in yahoo_symbols:
            try:
                now = datetime.now(UTC)
                last = self._vix_last_poll.get(symbol)
                if last is not None and (now - last).total_seconds() < self.VIX_POLL_TTL_SEC:
                    continue  # serve the cached rolling frame; VIX is a slow risk input
                from app.data.yahoo import YahooProvider
                tails[symbol] = await YahooProvider().get_bars(symbol, "1Min", limit=30)
                self._vix_last_poll[symbol] = datetime.now(UTC)
            except Exception as exc:
                applog.warning("data", f"{symbol}: poll failed: {exc}")

        for symbol, tail in tails.items():
            if tail.empty:
                continue
            current = self._frames.get(symbol, empty_bars())
            merged = pd.concat([current, tail])
            merged = merged[~merged.index.duplicated(keep="last")].sort_index()
            if len(merged) > self.max_rows:
                merged = merged.iloc[-self.max_rows :]
            self._frames[symbol] = merged

            closed = self._closed_slice(merged)
            if closed.empty:
                continue
            last_seen = self._last_closed_ts.get(symbol)
            fresh = closed if last_seen is None else closed[closed.index > last_seen]
            if not fresh.empty:
                self._last_closed_ts[symbol] = closed.index[-1]
                new_closed[symbol] = fresh
                # =============================================================================
                # [ADDED 2026-10-14]: CR-20 — Live stream -> bars_cache.db persistence
                # ORIGINAL INTENT: Stream bars stayed purely in-memory in self._frames.
                # REASON FOR CHANGE: Gaps in bars_cache.db hindered offline forensics and forced
                #   heavy on-demand repair from provider. Persisting newly closed bars guarantees
                #   historical continuity without network overhead.
                # [NEW CODE]:
                if not self.is_synthetic:
                    try:
                        self.cache.upsert(symbol, "1Min", fresh)
                    except Exception as exc:
                        applog.warning("data", f"{symbol}: failed persisting fresh bars to cache: {exc}")
                # =============================================================================
        return new_closed

    def frame(self, symbol: str, timeframe: str = "1Min", limit: int | None = None) -> pd.DataFrame:
        df = self._frames.get(symbol.upper(), empty_bars())
        if timeframe != "1Min":
            df = resample_bars(df, timeframe)
        if limit:
            df = df.iloc[-limit:]
        return df

    async def backfill(self, symbol: str, bars: int | None = None) -> bool:
        """Deepen a thin rolling frame with the provider's most recent history.

        Scanner-discovered symbols start with only live-stream bars; until
        enough accumulate, every candidate hard-rejects with 'feature row
        unavailable (warmup)' (20 such rejections on 2026-08-24 alone).
        Caller throttles attempts; this is idempotent and never raises.
        """
        symbol = symbol.upper()
        try:
            n = int(bars or int(os.environ.get("ALPHADESK_WARMUP_BACKFILL_BARS", "800")))
        except ValueError:
            n = 800
        try:
            df = await self.provider.get_bars(symbol, "1Min", limit=n)
        except Exception as exc:  # noqa: BLE001
            applog.warning("data", f"{symbol}: warmup backfill fetch failed: {exc}")
            return False
        if getattr(df, "empty", True):
            applog.info("data", f"{symbol}: warmup backfill returned no bars")
            return False
        current = self._frames.get(symbol, empty_bars())
        merged = pd.concat([current, df])
        merged = merged[~merged.index.duplicated(keep="last")].sort_index()
        if len(merged) > self.max_rows:
            merged = merged.iloc[-self.max_rows :]
        self._frames[symbol] = merged
        closed = self._closed_slice(merged)
        if not closed.empty:
            self._last_closed_ts[symbol] = closed.index[-1]
        applog.info("data", f"{symbol}: warmup backfilled +{len(df)} bars (rolling {len(merged)})")
        return True

    def last_price(self, symbol: str) -> float | None:
        df = self._frames.get(symbol.upper())
        if df is None or df.empty:
            return None
        return float(df["close"].iloc[-1])

    def last_prices(self, symbols: list[str]) -> dict[str, float]:
        out: dict[str, float] = {}
        for symbol in symbols:
            price = self.last_price(symbol)
            if price is not None:
                out[symbol.upper()] = price
        return out

    async def quotes(self, symbols: list[str]) -> dict[str, Quote]:
        try:
            quotes = await self.provider.get_quotes(symbols)
        except Exception as exc:  # noqa: BLE001
            applog.warning("data", f"quotes failed: {exc}")
            quotes = {}
        # Fall back to the rolling frame for anything the provider missed.
        # The quote timestamp carries the underlying BAR time, not fetch time —
        # downstream consumers can therefore detect a stale fallback price.
        for symbol in symbols:
            symbol = symbol.upper()
            if symbol not in quotes:
                df = self._frames.get(symbol)
                if df is not None and not df.empty:
                    bar_ts = df.index[-1].to_pydatetime()
                    if bar_ts.tzinfo is None:
                        bar_ts = bar_ts.replace(tzinfo=UTC)
                    quotes[symbol] = Quote(
                        symbol=symbol,
                        price=round(float(df["close"].iloc[-1]), 2),
                        ts=bar_ts,
                    )
        return quotes

    def validate_cache_coverage(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        cached_df: pd.DataFrame,
    ) -> None:
        """Fail closed when requested immutable history is materially incomplete."""
        validate_requested_session_coverage(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            cached_df=cached_df,
        )

    # =============================================================================
    # [MODIFIED 2026-12-20]: Non-Replay IEX Cache Usability Helper for Live Scanner ML
    # ORIGINAL INTENT: All prefer_cache reads used strict 95% XNYS completeness / 5-min gap checks
    #   built for immutable backtest replay integrity.
    # REASON FOR CHANGE: Live DataFeed.IEX 1Min bars routinely print below 95% per day (WOLF 58.5%,
    #   HUT 77.2%, ZS 81.3%, BABA 84.6%, CSCO 90.0%, COIN 90.5%), causing every 15-min Stage 3 scan
    #   to re-download 20 days of 1Min history for ~46-57 symbols (242s bottleneck). This helper is
    #   ONLY consulted when relaxed_iex_cache=True under default (non-immutable, non-synthetic) policy,
    #   keeping Replay/training strict.
    # SAFE ROLLBACK: Remove helper and set relaxed_iex_cache=False default behavior only.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # (No relaxed IEX helper existed; every caller ran validate_cache_coverage unconditionally.)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def _is_relaxed_iex_cache_usable(
        self,
        symbol: str,  # noqa: ARG002
        timeframe: str,
        start: datetime,
        end: datetime,
        cached_df: pd.DataFrame,
        *,
        min_bars: int = 500,
        min_session_presence_ratio: float = 0.75,
        min_total_bar_ratio: float = 0.40,
        max_tail_lag_secs: float = 7200.0,
    ) -> bool:
        """Accept recent IEX-sparse 1Min cache for non-replay live scanner ML lookbacks."""
        if timeframe != "1Min" or cached_df.empty or len(cached_df) < min_bars:
            return False
        sessions = _expected_sessions(start, end)
        if not sessions:
            return True
        from zoneinfo import ZoneInfo

        et_index = cached_df.index.tz_convert(ZoneInfo("America/New_York"))
        cached_dates = set(et_index.date)
        present_sessions = sum(1 for session_date, _ in sessions if session_date in cached_dates)
        required_sessions = max(1, int(len(sessions) * min_session_presence_ratio))
        if present_sessions < required_sessions:
            return False
        total_expected = sum(len(expected) for _, expected in sessions)
        if total_expected > 0:
            expected_all = sessions[0][1]
            if len(sessions) > 1:
                expected_all = expected_all.append([exp for _, exp in sessions[1:]])
            actual_in_expected = len(et_index.unique().intersection(expected_all))
            if actual_in_expected < min_total_bar_ratio * total_expected:
                return False
        latest_expected_utc = sessions[-1][1][-1].tz_convert("UTC")
        latest_cached_utc = cached_df.index[-1].tz_convert("UTC")
        if (latest_expected_utc - latest_cached_utc).total_seconds() > max_tail_lag_secs:
            return False
        return True
    # =============================================================================

    def _record_provenance(
        self,
        symbol: str,
        source: str,
        provider_name: str | None,
        df: pd.DataFrame,
    ) -> None:
        if df.empty:
            self.provenance[symbol] = {
                "symbol": symbol,
                "source": source,
                "provider": provider_name,
                "bar_count": 0,
                "first_bar": None,
                "last_bar": None,
                "regular_session_count": 0,
            }
            return

        from zoneinfo import ZoneInfo
        ET = ZoneInfo("America/New_York")
        et_idx = df.index.tz_convert(ET)
        minutes = et_idx.hour * 60 + et_idx.minute
        reg_session_dates = set(et_idx[(minutes >= 9 * 60 + 30) & (minutes < 16 * 60)].date)

        self.provenance[symbol] = {
            "symbol": symbol,
            "source": source,
            "provider": provider_name,
            "bar_count": len(df),
            "first_bar": df.index[0].to_pydatetime(),
            "last_bar": df.index[-1].to_pydatetime(),
            "regular_session_count": len(reg_session_dates),
        }

    # ---- deep history (backtests / ML training) ----

    async def history(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        prefer_cache: bool = True,
        cache_policy: str | None = None,
        relaxed_iex_cache: bool = False,
    ) -> pd.DataFrame:
        """Range fetch with cache-first reads and automatic cache writes.

        Synthetic data is regenerated deterministically instead of cached.
        """
        symbol = symbol.upper()
        policy = cache_policy or self.cache_policy
        if self.is_synthetic:
            df = await self.provider.get_bars(symbol, timeframe, start=start, end=end)
            self._record_provenance(symbol, "network", self.provider.name, df)
            return df

        if policy == CachePolicy.IMMUTABLE_CACHE_ONLY:
            cached = self.cache.query(symbol, timeframe, start, end)
            self.validate_cache_coverage(symbol, timeframe, start, end, cached)
            self._record_provenance(symbol, "cache", None, cached)
            return cached

        # Non-immutable (default) policy
        if prefer_cache:
            cached = self.cache.query(symbol, timeframe, start, end)
            if not cached.empty:
                try:
                    self.validate_cache_coverage(symbol, timeframe, start, end, cached)
                    span_ok = True
                except HistoricalDataCoverageError:
                    # =============================================================================
                    # [MODIFIED 2026-12-20]: Optional Relaxed IEX Cache Check (Live Non-Replay Only)
                    # ORIGINAL INTENT: Any strict 95% coverage miss triggered a full live network download.
                    # REASON FOR CHANGE: Live Stage 3 ML lookbacks tolerate IEX sparsity when fresh.
                    # SAFE ROLLBACK: Default relaxed_iex_cache=False preserves original strict behavior.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # span_ok = False
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    span_ok = bool(
                        relaxed_iex_cache
                        and self._is_relaxed_iex_cache_usable(symbol, timeframe, start, end, cached)
                    )
                    # =============================================================================
                if span_ok:
                    self._record_provenance(symbol, "cache", None, cached)
                    return cached

        # Cache miss or coverage failure -> live network fetch
        provider = self.provider
        if symbol in ("VIX", "^VIX") and not self.is_synthetic:
            from app.data.yahoo import YahooProvider
            provider = YahooProvider()
        df = await provider.get_bars(symbol, timeframe, start=start, end=end)
        source = "network"
        provider_name = provider.name
        if df.empty:
            cached = self.cache.query(symbol, timeframe, start, end)
            if not cached.empty:
                # Outage masking guard: only serve the cache when it actually
                # covers the requested window. Unvalidated fallback previously
                # served hours-old partial data as if it were fresh history.
                try:
                    self.validate_cache_coverage(symbol, timeframe, start, end, cached)
                except HistoricalDataCoverageError as cov_exc:
                    applog.error(
                        "data",
                        f"{symbol}: provider empty AND cached bars fail coverage validation "
                        f"({cov_exc}); returning empty frame instead of stale data",
                    )
                    self._record_provenance(symbol, "network", provider_name, empty_bars())
                    return empty_bars()
                applog.warning("data", f"{symbol}: provider empty; serving {len(cached)} validated cached bars")
                df = cached
                source = "cache"
                provider_name = None
        else:
            self.cache.upsert(symbol, timeframe, df)

        self._record_provenance(symbol, source, provider_name, df)
        return df

    async def multi_history(
        self,
        symbols: list[str],
        timeframe: str,
        start: datetime,
        end: datetime,
        prefer_cache: bool = True,
        cache_policy: str | None = None,
        relaxed_iex_cache: bool = False,
    ) -> dict[str, pd.DataFrame]:
        """Batched range fetch with cache-first reads and automatic cache writes."""
        out: dict[str, pd.DataFrame] = {}
        policy = cache_policy or self.cache_policy

        yahoo_symbols = []
        default_symbols = []

        for sym in symbols:
            s = sym.upper()
            if s in ("VIX", "^VIX") and not self.is_synthetic:
                yahoo_symbols.append(s)
            else:
                default_symbols.append(s)

        missing_symbols = []

        if self.is_synthetic or policy == CachePolicy.IMMUTABLE_CACHE_ONLY:
            for s in default_symbols:
                out[s] = await self.history(s, timeframe, start, end, prefer_cache, policy)
        else:
            # =============================================================================
            # [MODIFIED 2026-12-20]: Offload BarCache I/O to Thread Pool + Optional IEX Tolerance
            # ORIGINAL INTENT: Queried and upserted SQLite BarCache synchronously on the event loop
            #   and required strict 95% XNYS completeness on every batched cache read.
            # REASON FOR CHANGE: Dec 18 Stage 3 missed ~46-57 IEX symbols per scan, running ~3.5s+
            #   of synchronous SQLite I/O on the event loop alongside rate-limit contention.
            #   Offloading query/upsert keeps poll/watchdog ticks responsive, while relaxed_iex_cache
            #   (default False) prevents re-fetching already-cached fresh IEX bars in live Stage 3.
            # SAFE ROLLBACK: The original code is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # for s in default_symbols:
            #     if prefer_cache:
            #         cached = self.cache.query(s, timeframe, start, end)
            #         if not cached.empty:
            #             try:
            #                 self.validate_cache_coverage(s, timeframe, start, end, cached)
            #                 out[s] = cached
            #                 self._record_provenance(s, "cache", None, cached)
            #             except HistoricalDataCoverageError:
            #                 missing_symbols.append(s)
            #         else:
            #             missing_symbols.append(s)
            #     else:
            #         missing_symbols.append(s)
            #
            # if missing_symbols:
            #     if hasattr(self.provider, "get_multi_bars"):
            #         try:
            #             network_data = await self.provider.get_multi_bars(missing_symbols, timeframe, start=start, end=end)
            #             for s in missing_symbols:
            #                 df = network_data.get(s, empty_bars())
            #                 if df.empty:
            #                     cached = self.cache.query(s, timeframe, start, end)
            #                     if not cached.empty:
            #                         out[s] = cached
            #                         self._record_provenance(s, "cache", None, cached)
            #                     else:
            #                         out[s] = empty_bars()
            #                         self._record_provenance(s, "network", self.provider.name, empty_bars())
            #                 else:
            #                     self.cache.upsert(s, timeframe, df)
            #                     out[s] = df
            #                     self._record_provenance(s, "network", self.provider.name, df)
            #         except Exception as exc:
            #             applog.error("data", f"Batched history fetch failed: {exc}. Falling back to sequential.")
            #             for s in missing_symbols:
            #                 out[s] = await self.history(s, timeframe, start, end, prefer_cache, policy)
            #     else:
            #         for s in missing_symbols:
            #             out[s] = await self.history(s, timeframe, start, end, prefer_cache, policy)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            for s in default_symbols:
                if prefer_cache:
                    cached = await asyncio.to_thread(self.cache.query, s, timeframe, start, end)
                    if not cached.empty:
                        try:
                            self.validate_cache_coverage(s, timeframe, start, end, cached)
                            out[s] = cached
                            self._record_provenance(s, "cache", None, cached)
                        except HistoricalDataCoverageError:
                            if relaxed_iex_cache and self._is_relaxed_iex_cache_usable(
                                s, timeframe, start, end, cached
                            ):
                                out[s] = cached
                                self._record_provenance(s, "cache", None, cached)
                            else:
                                missing_symbols.append(s)
                    else:
                        missing_symbols.append(s)
                else:
                    missing_symbols.append(s)

            if missing_symbols:
                if hasattr(self.provider, "get_multi_bars"):
                    try:
                        network_data = await self.provider.get_multi_bars(missing_symbols, timeframe, start=start, end=end)
                        for s in missing_symbols:
                            df = network_data.get(s, empty_bars())
                            if df.empty:
                                cached = await asyncio.to_thread(self.cache.query, s, timeframe, start, end)
                                if not cached.empty:
                                    out[s] = cached
                                    self._record_provenance(s, "cache", None, cached)
                                else:
                                    out[s] = empty_bars()
                                    self._record_provenance(s, "network", self.provider.name, empty_bars())
                            else:
                                await asyncio.to_thread(self.cache.upsert, s, timeframe, df)
                                out[s] = df
                                self._record_provenance(s, "network", self.provider.name, df)
                    except Exception as exc:
                        applog.error("data", f"Batched history fetch failed: {exc}. Falling back to sequential.")
                        for s in missing_symbols:
                            out[s] = await self.history(
                                s, timeframe, start, end, prefer_cache, policy, relaxed_iex_cache=relaxed_iex_cache
                            )
                else:
                    for s in missing_symbols:
                        out[s] = await self.history(
                            s, timeframe, start, end, prefer_cache, policy, relaxed_iex_cache=relaxed_iex_cache
                        )
            # =============================================================================

        for s in yahoo_symbols:
            out[s] = await self.history(
                s, timeframe, start, end, prefer_cache, policy, relaxed_iex_cache=relaxed_iex_cache
            )

        return out

    async def close(self) -> None:
        await self.provider.close()
        self.cache.close()
