"""TradingEngineReconciliationMixin.

Service boundary extracting position reconciliation, ambiguous order resolution,
and bi-directional orphan auto-adopt/drain latch from TradingEngine.
"""

from __future__ import annotations

import asyncio
import inspect
# [MODIFIED 2026-12-17]: Import timedelta for Pre-Reconcile Deep Poll Lookback (RC-2B)
# ORIGINAL INTENT: reconciliation.py imported only UTC and datetime.
# REASON FOR CHANGE: _evaluate_position_reconciliation computes `earliest_entry - timedelta(hours=1)`
#   when invoking poll_fills(since=...). Missing import caused NameError inside try/except.
# SAFE ROLLBACK: Previous import line preserved below as comment.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# from datetime import UTC, datetime
# -----------------------------------------------------------------------------
# [NEW CODE]:
from datetime import UTC, datetime, timedelta
# =============================================================================
from typing import Any

from app.core.applog import applog
from app.core.domain import (
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    utcnow,
)


class TradingEngineReconciliationMixin:
    """Position and order reconciliation mixin for TradingEngine."""

    async def _reconcile_pending_closes(self, now: datetime) -> None:
        """Per-tick reconciliation of pending close latches.

        The legacy release path only ran when a NEW fill arrived for the same
        symbol. After a partial scale-out the residual lot generates no further
        fills until EOD, so a guard whose tracked order could not be resolved
        stayed latched for the rest of the session and silently swallowed every
        PIS exit (2026-08-24 CRWV/V/AMZN). Re-check liveness every tick from
        three sources: tracked-order terminal state, fill-truth completion, and
        a staleness deadline.
        """
        pending = getattr(self, "_pending_close_symbols", None)
        if not pending:
            return

        stale_after = 90.0  # seconds; ~2 evaluation ticks even under degraded data
        for symbol in list(pending):
            tracked_id = self._get_pending_close_order_ids().get(symbol)

            # 1) Tracked order reached a terminal state?
            if tracked_id:
                resolved = next(
                    (o for o in self.recent_orders if str(o.id) == tracked_id or o.client_order_id == tracked_id),
                    None,
                )
                if resolved is not None:
                    status = getattr(resolved.status, "value", resolved.status)
                    if str(status).upper() in {"FILLED", "CANCELED", "REJECTED"}:
                        self._release_pending_close(symbol, f"order terminal: {status}")
                        continue

            # 2) Latch older than the staleness deadline? Force-release; PIS
            #    re-evaluates on the next bar and will re-close if still needed.
            submitted_at = getattr(self, "_pending_close_submitted_at", {}).get(symbol)
            if submitted_at is not None and (now - submitted_at).total_seconds() > stale_after:
                applog.warning(
                    "engine",
                    f"{symbol}: close-guard force-released after {stale_after:.0f}s staleness — "
                    "prior close never confirmed; PIS may retry",
                )
                self._release_pending_close(symbol, "stale latch")

    # =============================================================================
    # [MODIFIED 2026-12-17]: Scope _reconcile_positions & Guard In-Flight Closes (RC-2B)
    # ORIGINAL INTENT: _reconcile_positions(positions) always swept every local symbol absent
    #   from `positions` and popped its lot/peaks/stops unconditionally.
    # REASON FOR CHANGE: When Case 3 orphan adoption (e.g. NVDA) called _reconcile_positions,
    #   an unrelated in-flight close (e.g. AG) was popped without a fill/trade record.
    #   Add optional target_symbols and prune_absent parameters and protect pending/flattening symbols.
    # SAFE ROLLBACK: Previous signature & loop preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def _reconcile_positions(self, positions: list[Position]) -> None:
    #     _QTY_TOL = 1e-4
    #     broker_symbols = {p.symbol for p in positions if abs(float(p.qty)) > _QTY_TOL}
    #     for local_symbol in list(self.portfolio._lots):
    #         if local_symbol not in broker_symbols:
    #             self.portfolio._lots.pop(local_symbol, None)
    #             self._position_take_profits.pop(local_symbol, None)
    #             self._position_peaks.pop(local_symbol, None)
    #             self._position_troughs.pop(local_symbol, None)
    #             self._position_initial_stops.pop(local_symbol, None)
    #     for p in positions:
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def _reconcile_positions(
        self,
        positions: list[Position],
        *,
        target_symbols: set[str] | None = None,
        prune_absent: bool = True,
    ) -> None:
        """Reconcile local lots to authoritative broker positions without erasing matching lot state."""
        _QTY_TOL = 1e-4  # fractional-share/rounding tolerance; 1e-9 caused permanent mismatch thrash
        broker_symbols = {p.symbol for p in positions if abs(float(p.qty)) > _QTY_TOL}
        pending_close = set(getattr(self, "_pending_close_symbols", ()) or ())
        flattening = set(getattr(self, "_flattening_symbols", ()) or ())

        for local_symbol in list(self.portfolio._lots):
            if local_symbol not in broker_symbols:
                if not prune_absent:
                    continue
                if target_symbols is not None and local_symbol not in target_symbols:
                    continue
                if local_symbol in pending_close or local_symbol in flattening:
                    applog.debug(
                        "engine.reconciliation",
                        f"{local_symbol}: skipping orphan prune while close/flatten is in-flight",
                    )
                    continue
                self.portfolio._lots.pop(local_symbol, None)
                self._position_take_profits.pop(local_symbol, None)
                self._position_peaks.pop(local_symbol, None)
                self._position_troughs.pop(local_symbol, None)
                self._position_initial_stops.pop(local_symbol, None)

        for p in positions:
            if target_symbols is not None and p.symbol not in target_symbols:
                continue
    # =============================================================================
            existing_lot = self.portfolio._lots.get(p.symbol)
            if existing_lot is not None:
                qty_matches = abs(float(existing_lot.qty) - float(p.qty)) <= _QTY_TOL
                price_scale = max(1.0, abs(float(p.avg_entry_price)))
                avg_matches = abs(float(existing_lot.avg_price) - float(p.avg_entry_price)) <= 1e-8 * price_scale
                if qty_matches and avg_matches:
                    # Fill processing already established the same economic lot. Keep
                    # its original/current stop, initial R, strategy and entry timestamp.
                    p.strategy = existing_lot.strategy
                    continue

            # =============================================================================
            # [MODIFIED 2026-12-19]: Pass expected_side & Skip Exit Fallback Payloads (RC-3)
            # ORIGINAL INTENT: Called get_latest_entry_order_payload(p.symbol, self.mode)
            #   without side filter and accepted any latest order as fallback_payload.
            # REASON FOR CHANGE: Prevent mis-tagged SELL close orders (e.g. Dec 18 QQQ
            #   69002028) from hijacking owning strategy or injecting exit-order metadata.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # strat = "manual"
            # if hasattr(self.broker, "_symbol_strategies"):
            #     db_strat = self.db.get_latest_entry_order_strategy(p.symbol, self.mode)
            #     if db_strat:
            #         self.broker._symbol_strategies[p.symbol] = db_strat
            #         strat = db_strat
            #         applog.info("engine", f"Restored strategy '{db_strat}' for active position {p.symbol}")
            # entry_payload = self.db.get_latest_entry_order_payload(p.symbol, self.mode)
            # if not isinstance(entry_payload, dict):
            #     entry_payload = None
            # fallback_payload = self.db.get_latest_order_payload(p.symbol, self.mode)
            # if not isinstance(fallback_payload, dict):
            #     fallback_payload = None
            # order_payload = entry_payload or fallback_payload
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            expected_side = "buy" if float(p.qty) > 0 else "sell"
            try:
                entry_sig_params = inspect.signature(self.db.get_latest_entry_order_payload).parameters
            except (TypeError, ValueError):
                entry_sig_params = {}
            if "expected_side" in entry_sig_params:
                entry_payload = self.db.get_latest_entry_order_payload(
                    p.symbol, self.mode, expected_side=expected_side
                )
            else:
                entry_payload = self.db.get_latest_entry_order_payload(p.symbol, self.mode)
            if not isinstance(entry_payload, dict):
                entry_payload = None

            strat = "manual"
            if entry_payload and entry_payload.get("strategy"):
                db_strat = str(entry_payload["strategy"])
                strat = db_strat
                if hasattr(self.broker, "_symbol_strategies"):
                    self.broker._symbol_strategies[p.symbol] = db_strat
                applog.info("engine", f"Restored strategy '{db_strat}' for active position {p.symbol}")
            elif hasattr(self.broker, "_symbol_strategies"):
                db_strat = self.db.get_latest_entry_order_strategy(p.symbol, self.mode)
                if db_strat and not str(db_strat).lower().startswith((
                    "pisdiscretionaryexit", "pis exit", "pis_protection",
                    "emergency_protection", "manual_close", "eod",
                    "orphan_broker_reconciliation", "broker fill",
                )):
                    self.broker._symbol_strategies[p.symbol] = db_strat
                    strat = db_strat
                    applog.info("engine", f"Restored strategy '{db_strat}' for active position {p.symbol}")

            fallback_payload = self.db.get_latest_order_payload(p.symbol, self.mode)
            if not isinstance(fallback_payload, dict):
                fallback_payload = None
            elif str(fallback_payload.get("leg") or "").lower() == "exit" or str(
                fallback_payload.get("client_order_id") or ""
            ).lower().startswith(("ad-close-", "close-", "eod-", "flatten-")):
                fallback_payload = None
            order_payload = entry_payload or fallback_payload
            # =============================================================================
            if entry_payload and entry_payload.get("strategy"):
                strat = str(entry_payload["strategy"])
                p.strategy = strat
                if hasattr(self.broker, "_symbol_strategies"):
                    self.broker._symbol_strategies[p.symbol] = strat
            stop_loss = None
            take_profit = None
            initial_risk = None
            opened_at = p.opened_at if hasattr(p, "opened_at") and p.opened_at else datetime.now(UTC)
            if order_payload:
                stop_loss_val = order_payload.get("stop_loss")
                take_profit = order_payload.get("take_profit")
                take_profit_val = take_profit
                try:
                    stop_loss = float(stop_loss_val) if stop_loss_val is not None else None
                except (TypeError, ValueError):
                    stop_loss = None
                try:
                    take_profit = float(take_profit_val) if take_profit_val is not None else None
                except (TypeError, ValueError):
                    take_profit = None
                if stop_loss and stop_loss > 0:
                    initial_risk = abs(p.avg_entry_price - stop_loss)

                # Exempt runner strategies from DB take-profit injection
                runner_strats = {"orb", "momentum", "trend_pullback", "bb_squeeze", "gap_and_go", "relative_strength"}
                if strat not in runner_strats and take_profit is not None and float(take_profit) > 0:
                    self._position_take_profits[p.symbol] = float(take_profit)
                    p.take_profit = float(take_profit)
                elif strat in runner_strats:
                    p.take_profit = None
                    self._position_take_profits.pop(p.symbol, None)

                submitted_at_str = order_payload.get("submitted_at")
                if submitted_at_str:
                    try:
                        opened_at = datetime.fromisoformat(submitted_at_str)
                    except Exception:
                        pass

            # Restore local stop/risk metadata for lot tracking and PIS. This
            # fallback does not submit or verify a protective broker order.
            if stop_loss is None or stop_loss <= 0:
                stop_pct = 0.015  # 1.5% conservative protective fallback
                if p.qty > 0:
                    stop_loss = round(p.avg_entry_price * (1.0 - stop_pct), 4)
                else:
                    stop_loss = round(p.avg_entry_price * (1.0 + stop_pct), 4)
                initial_risk = abs(p.avg_entry_price - stop_loss)

            from app.portfolio.tracker import _OpenLot

            # =============================================================================
            # [MODIFIED 2026-12-23]: Preserve Partial-Exit Accumulators & Immutable R Across Lot Resync
            # ORIGINAL INTENT: Reconstructed a brand-new _OpenLot whenever broker qty or avg_price
            #   diverged from existing_lot (e.g. partial fill timing race or split resync).
            # REASON FOR CHANGE: On 2026-12-22 AVGO (14:35:57-14:36:04 UTC), resyncing lot qty
            #   51 -> 33 -> 15 -> 33 wiped closing_qty=18, closing_notional, realized_pnl_accum=-216.03,
            #   initial_stop_loss, and initial_risk_dollars, permanently dropping the 18-sh partial exit
            #   from the trades table and losing stop attribution (unspecified_exit:bb_squeeze).
            #   Same-direction resyncs must preserve realized accumulators and original R geometry.
            # SAFE ROLLBACK: The original code is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self.portfolio._lots[p.symbol] = _OpenLot(
            #     qty=p.qty,
            #     avg_price=p.avg_entry_price,
            #     entry_ts=opened_at,
            #     strategy=strat,
            #     stop_loss=stop_loss,
            #     initial_risk_per_share=initial_risk,
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            same_direction_existing = (
                existing_lot is not None
                and float(getattr(existing_lot, "qty", 0.0) or 0.0) * float(p.qty) > 0.0
            )
            if same_direction_existing:
                prev_strat = str(getattr(existing_lot, "strategy", "") or "").strip()
                use_strat = (
                    prev_strat
                    if prev_strat and prev_strat.lower() not in {"manual", "reconciled", "alpaca", "unknown"}
                    else strat
                )
                prev_entry_ts = getattr(existing_lot, "entry_ts", None) or opened_at
                prev_stop = getattr(existing_lot, "stop_loss", None)
                use_stop = prev_stop if (isinstance(prev_stop, (int, float)) and prev_stop > 0) else stop_loss
                prev_init_stop = getattr(existing_lot, "initial_stop_loss", None)
                use_init_stop = (
                    prev_init_stop
                    if (isinstance(prev_init_stop, (int, float)) and prev_init_stop > 0)
                    else (stop_loss if (isinstance(stop_loss, (int, float)) and stop_loss > 0) else None)
                )
                prev_init_rps = getattr(existing_lot, "initial_risk_per_share", None)
                use_init_rps = (
                    prev_init_rps
                    if (isinstance(prev_init_rps, (int, float)) and prev_init_rps > 0)
                    else initial_risk
                )
                prev_init_rd = float(getattr(existing_lot, "initial_risk_dollars", 0.0) or 0.0)
                use_init_rd = (
                    prev_init_rd
                    if prev_init_rd > 0.0
                    else (abs(float(p.qty)) * float(use_init_rps) if (use_init_rps and use_init_rps > 0) else 0.0)
                )
                preserved_closing_qty = float(getattr(existing_lot, "closing_qty", 0.0) or 0.0)
                preserved_closing_notional = float(getattr(existing_lot, "closing_notional", 0.0) or 0.0)
                preserved_pnl_accum = float(getattr(existing_lot, "realized_pnl_accum", 0.0) or 0.0)
                preserved_comm_basis = float(getattr(existing_lot, "commission_basis", 0.0) or 0.0)
                if preserved_closing_qty > 0.0 or abs(preserved_pnl_accum) > 1e-6:
                    applog.warning(
                        "engine.reconciliation",
                        f"{p.symbol}: preserved partial-exit state across lot resync "
                        f"(qty {existing_lot.qty} -> {p.qty}, closing_qty={preserved_closing_qty:g}, "
                        f"realized_pnl_accum=${preserved_pnl_accum:+.2f})",
                    )
                p.strategy = use_strat
                self.portfolio._lots[p.symbol] = _OpenLot(
                    qty=p.qty,
                    avg_price=p.avg_entry_price,
                    entry_ts=prev_entry_ts,
                    strategy=use_strat,
                    stop_loss=use_stop,
                    initial_stop_loss=use_init_stop,
                    initial_risk_per_share=use_init_rps,
                    initial_risk_dollars=use_init_rd,
                    commission_basis=preserved_comm_basis,
                    closing_qty=preserved_closing_qty,
                    closing_notional=preserved_closing_notional,
                    realized_pnl_accum=preserved_pnl_accum,
                )
                strat = use_strat
                stop_loss = use_stop
            else:
                new_init_rd = (
                    abs(float(p.qty)) * float(initial_risk)
                    if (isinstance(initial_risk, (int, float)) and initial_risk > 0)
                    else 0.0
                )
                self.portfolio._lots[p.symbol] = _OpenLot(
                    qty=p.qty,
                    avg_price=p.avg_entry_price,
                    entry_ts=opened_at,
                    strategy=strat,
                    stop_loss=stop_loss,
                    initial_stop_loss=stop_loss if (isinstance(stop_loss, (int, float)) and stop_loss > 0) else None,
                    initial_risk_per_share=initial_risk,
                    initial_risk_dollars=new_init_rd,
                )
            # =============================================================================
            applog.info(
                "engine",
                f"Reconstructed portfolio lot for {p.symbol}: qty={p.qty}, "
                f"avg_price={p.avg_entry_price}, strategy={strat}, stop_loss={stop_loss}",
            )

        self.reconciliation_failed = False

    async def _reconcile_pending_submissions(self, now: datetime | None = None) -> None:
        """Resolve ambiguous submits without releasing duplicate/exposure guards early."""
        if not self.pending_reconciliation_orders:
            return

        now = now or utcnow()
        min_absence_age_seconds = 60.0
        required_not_found_observations = 3
        client_ids = list(self.pending_reconciliation_orders.keys())
        applog.info("engine", f"Checking status of {len(client_ids)} ambiguous order submissions: {client_ids}")
        changed = False

        for cid in client_ids:
            order_info = self.pending_reconciliation_orders.get(cid)
            if not isinstance(order_info, dict):
                continue
            symbol = str(order_info.get("symbol", "")).upper()
            try:
                order = await self.broker.get_order_by_client_id(cid)
            except Exception as exc:
                applog.warning("engine", f"Reconciliation query failed for client ID {cid}: {exc}. Retaining guard.")
                continue

            if order is not None:
                applog.info("engine", f"Ambiguous order resolved from broker truth: {symbol} ({cid}) status={order.status}.")
                self.pending_reconciliation_orders.pop(cid, None)
                recovered_target = order_info.get("take_profit")
                if recovered_target is not None:
                    try:
                        recovered_target = float(recovered_target)
                    except (TypeError, ValueError):
                        recovered_target = None
                if recovered_target is not None and recovered_target > 0:
                    self._position_take_profits[symbol] = recovered_target
                    order = order.model_copy(update={"take_profit": recovered_target})
                await asyncio.to_thread(self.db.save_order, order, self.mode)
                changed = True
                continue

            submitted_at = order_info.get("submitted_at")
            try:
                submitted_dt = datetime.fromisoformat(str(submitted_at).replace("Z", "+00:00"))
                if submitted_dt.tzinfo is None:
                    submitted_dt = submitted_dt.replace(tzinfo=UTC)
                age_seconds = max(0.0, (now - submitted_dt.astimezone(UTC)).total_seconds())
            except (TypeError, ValueError):
                age_seconds = 0.0

            count = int(order_info.get("reconcile_not_found_count", 0) or 0) + 1
            order_info["reconcile_not_found_count"] = count
            order_info["last_reconcile_not_found_at"] = now.isoformat()
            if not order_info.get("first_reconcile_not_found_at"):
                order_info["first_reconcile_not_found_at"] = now.isoformat()
            changed = True

            if count < required_not_found_observations or age_seconds < min_absence_age_seconds:
                applog.warning("engine", f"Ambiguous order still unresolved: {symbol} ({cid}) broker_not_found observation={count}/{required_not_found_observations} age={age_seconds:.1f}s; retaining guard.")
                continue

            applog.warning("engine", f"Ambiguous order resolved absent after bounded reconciliation: {symbol} ({cid}) not_found_observations={count} age={age_seconds:.1f}s. Treating as REJECTED.")
            self.pending_reconciliation_orders.pop(cid, None)
            rejected_order = Order(
                id=cid,
                client_order_id=cid,
                symbol=symbol,
                side=OrderSide.BUY if str(order_info.get("side", "")).lower() == "buy" else OrderSide.SELL,
                qty=float(order_info.get("qty", 0.0) or 0.0),
                order_type=OrderType.LIMIT if str(order_info.get("order_type", "")).lower() == "limit" else OrderType.MARKET,
                limit_price=order_info.get("limit_price"),
                status=OrderStatus.REJECTED,
                reason=f"Ambiguous submit resolved absent after repeated broker not-found observations ({count}) and {age_seconds:.1f}s age.",
            )
            await asyncio.to_thread(self.db.save_order, rejected_order, self.mode)

        if changed:
            await asyncio.to_thread(self.db.set_setting, "pending_reconciliation_orders", self.pending_reconciliation_orders)

    async def _evaluate_position_reconciliation(
        self,
        broker_positions: list[Position],
        lots: dict[str, Any],
        open_orders: list[Any],
        diagnostics: dict[str, Any],
        now: datetime,
    ) -> bool:
        """Evaluate broker vs portfolio lots, track mismatch streaks, and trigger bi-directional orphan adopt/drain."""
        broker_syms = {
            p.symbol: float(p.qty)
            for p in broker_positions
            if hasattr(p, "symbol") and abs(float(p.qty)) > 1e-9
        }
        db_syms = (
            {
                sym: float(lot.qty)
                for sym, lot in lots.items()
                if hasattr(lot, "qty") and abs(float(lot.qty)) > 1e-9
            }
            if isinstance(lots, dict)
            else {}
        )

        position_bad = broker_syms != db_syms
        if position_bad:
            diagnostics["positions_reconciled"] = False
            mismatched_syms = {
                s for s in set(broker_syms) | set(db_syms)
                if abs(broker_syms.get(s, 0.0) - db_syms.get(s, 0.0)) > 1e-6
            }
            in_flight_syms = {
                getattr(o, "symbol", "").upper()
                for o in open_orders
                if getattr(o, "symbol", "")
            }
            unexplained_mismatches = mismatched_syms - in_flight_syms

            if unexplained_mismatches:
                self._position_reconciliation_mismatch_streak += 1
                applog.warning(
                    "engine.heartbeat",
                    f"Position reconciliation mismatch confirmation {self._position_reconciliation_mismatch_streak}/2. "
                    f"Broker: {broker_syms}, DB lots: {db_syms} (unexplained: {unexplained_mismatches})",
                )

                if self._position_reconciliation_mismatch_streak >= 3:
                    # =============================================================================
                    # [MODIFIED 2026-12-17]: Deep Poll + Drain Across Cases 1/2/3 & Scoped Reconcile (RC-2B)
                    # ORIGINAL INTENT: Only Case 1 called _drain_fills, poll_fills() used default cursor
                    #   window, and Cases 1/2/3 all invoked unscoped self._reconcile_positions(broker_positions).
                    # REASON FOR CHANGE: Case 2/3 also missed pending fills (e.g. NVDA qty mismatch / AG
                    #   in-flight wipe), and default cursor skipped older bracket/OTO parent orders.
                    #   Poll from earliest local lot entry_time (-1h), drain fills ONCE before all 3 cases,
                    #   recompute mismatches from updated lots, and pass scoped target_symbols/prune_absent.
                    # SAFE ROLLBACK: Previous Case 1/2/3 block preserved below as comments.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if hasattr(self.broker, "poll_fills"):
                    #     try:
                    #         await self.broker.poll_fills()
                    #     except Exception:
                    #         pass
                    # absent_at_broker = {s for s in unexplained_mismatches if s in db_syms and s not in broker_syms}
                    # if absent_at_broker:
                    #     drain_fn = getattr(self, "_drain_fills", None)
                    #     if drain_fn is not None: ...
                    #     if absent_at_broker:
                    #         self._reconcile_positions(broker_positions)
                    # ...
                    # qty_mismatch = {s for s in unexplained_mismatches if s in broker_syms and s in db_syms}
                    # if qty_mismatch:
                    #     self._reconcile_positions(broker_positions)
                    # ...
                    # orphan_at_broker = {s for s in unexplained_mismatches if s in broker_syms and s not in db_syms}
                    # if orphan_at_broker:
                    #     self._reconcile_positions(broker_positions)
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    if hasattr(self.broker, "poll_fills"):
                        try:
                            earliest_entry = None
                            for _lot in (lots.values() if isinstance(lots, dict) else ()):
                                # Preserve fallback to entry_time for mocks while supporting PortfolioTracker._OpenLot.entry_ts
                                _ts = getattr(_lot, "entry_ts", None) or getattr(_lot, "entry_time", None)
                                if isinstance(_ts, datetime):
                                    _ts_utc = _ts if _ts.tzinfo is not None else _ts.replace(tzinfo=UTC)
                                    if earliest_entry is None or _ts_utc < earliest_entry:
                                        earliest_entry = _ts_utc
                            poll_params = inspect.signature(self.broker.poll_fills).parameters
                            if earliest_entry is not None and "since" in poll_params:
                                await self.broker.poll_fills(since=earliest_entry - timedelta(hours=1))
                            else:
                                await self.broker.poll_fills()
                        except Exception as exc:
                            applog.warning("engine.reconciliation", f"Pre-reconcile poll_fills failed: {exc}")

                    drain_fn = getattr(self, "_drain_fills", None)
                    if drain_fn is not None:
                        try:
                            drain_res = drain_fn(now)
                            if inspect.isawaitable(drain_res):
                                await drain_res
                        except Exception as exc:
                            applog.warning("engine.reconciliation", f"Pre-reconcile fill drain failed: {exc}")

                    current_lots = getattr(self.portfolio, "_lots", {}) if self.portfolio else lots
                    db_syms = (
                        {
                            sym: float(lot.qty)
                            for sym, lot in current_lots.items()
                            if hasattr(lot, "qty") and abs(float(lot.qty)) > 1e-9
                        }
                        if isinstance(current_lots, dict)
                        else db_syms
                    )
                    mismatched_syms = {
                        s for s in set(broker_syms) | set(db_syms)
                        if abs(broker_syms.get(s, 0.0) - db_syms.get(s, 0.0)) > 1e-6
                    }
                    in_flight_syms = (
                        {
                            getattr(o, "symbol", "").upper()
                            for o in open_orders
                            if getattr(o, "symbol", "")
                        }
                        | set(getattr(self, "_pending_close_symbols", ()) or ())
                        | set(getattr(self, "_flattening_symbols", ()) or ())
                    )
                    unexplained_mismatches = mismatched_syms - in_flight_syms

                    def _call_scoped_reconcile(target_syms: set[str], *, prune_absent: bool) -> None:
                        try:
                            rec_params = inspect.signature(self._reconcile_positions).parameters
                        except (TypeError, ValueError):
                            rec_params = {}
                        if "target_symbols" in rec_params and "prune_absent" in rec_params:
                            self._reconcile_positions(
                                broker_positions,
                                target_symbols=target_syms,
                                prune_absent=prune_absent,
                            )
                        else:
                            self._reconcile_positions(broker_positions)

                    # Case 1: Ghost DB lots (closed at broker, but lingered locally after fill drain)
                    absent_at_broker = {s for s in unexplained_mismatches if s in db_syms and s not in broker_syms}
                    if absent_at_broker:
                        _call_scoped_reconcile(absent_at_broker, prune_absent=True)
                        for sym in absent_at_broker:
                            applog.warning(
                                "engine.reconciliation",
                                f"WARN_ORPHAN_DRAINED: Local ghost lot {sym} drained from portfolio lots; broker confirmed 0 position.",
                            )
                            if hasattr(self, "orphan_reconciliation_events") and isinstance(self.orphan_reconciliation_events, list):
                                self.orphan_reconciliation_events.append({
                                    "timestamp": now.isoformat(),
                                    "event": "WARN_ORPHAN_DRAINED",
                                    "symbol": sym,
                                    "details": "Local ghost lot drained from portfolio lots; broker confirmed 0 position.",
                                })
                        applog.info("engine.heartbeat", f"Broker truth position reconciliation restored for {absent_at_broker}; clearing stale local lots.")

                    # Case 2: Quantity mismatch on active positions (e.g. stock split or partial fill divergence)
                    qty_mismatch = {s for s in unexplained_mismatches if s in broker_syms and s in db_syms}
                    if qty_mismatch:
                        _call_scoped_reconcile(qty_mismatch, prune_absent=False)
                        applog.warning(
                            "engine.heartbeat",
                            f"Broker truth quantity resynchronized for {qty_mismatch}: "
                            f"broker={[broker_syms[s] for s in qty_mismatch]}, DB lots={[db_syms[s] for s in qty_mismatch]}.",
                        )

                    # Case 3: Orphan positions held at broker with NO local lot (e.g. split remnants or external trades)
                    orphan_at_broker = {s for s in unexplained_mismatches if s in broker_syms and s not in db_syms}
                    if orphan_at_broker:
                        import math as _math
                        _call_scoped_reconcile(orphan_at_broker, prune_absent=False)
                        for orphan_sym in orphan_at_broker:
                            lot = getattr(self.portfolio, "_lots", {}).get(orphan_sym) if self.portfolio else None
                            stop_val = getattr(lot, "stop_loss", None) if lot else None
                            broker_qty = float(broker_syms.get(orphan_sym, 0.0) or 0.0)
                            entry_px = float(getattr(lot, "avg_price", 0.0) or 0.0) if lot else 0.0
                            has_valid_stop = (
                                lot is not None
                                and isinstance(stop_val, (int, float))
                                and not isinstance(stop_val, bool)
                                and _math.isfinite(float(stop_val))
                                and float(stop_val) > 0.0
                                and (
                                    entry_px <= 0.0
                                    or (broker_qty > 0 and float(stop_val) < entry_px)
                                    or (broker_qty < 0 and float(stop_val) > entry_px)
                                )
                            )
                            if has_valid_stop:
                                applog.warning(
                                    "engine.reconciliation",
                                    f"WARN_ORPHAN_ADOPTED: Broker orphan {orphan_sym} (qty={broker_syms.get(orphan_sym)}) adopted into active portfolio lots with protective stop {stop_val}.",
                                )
                                if hasattr(self, "orphan_reconciliation_events") and isinstance(self.orphan_reconciliation_events, list):
                                    self.orphan_reconciliation_events.append({
                                        "timestamp": now.isoformat(),
                                        "event": "WARN_ORPHAN_ADOPTED",
                                        "symbol": orphan_sym,
                                        "qty": broker_syms.get(orphan_sym),
                                        "stop_loss": stop_val,
                                        "details": f"Broker orphan adopted into active portfolio lots with protective stop {stop_val}.",
                                    })
                                continue
                            # =============================================================================
                            # [MODIFIED 2026-12-19]: Gate Case 3 Emergency Liquidation on Adoption/Stop Failure (RC-2)
                            # ORIGINAL INTENT: Unconditionally liquidated every Case 3 orphan right after
                            #   adopting it (from 2026-11-06 SOXX 3:1 split incident).
                            # REASON FOR CHANGE: Falling straight through from WARN_ORPHAN_ADOPTED into
                            #   _close_position_guarded immediately dumped legitimately adopted, stop-protected
                            #   positions. Now only liquidate when adoption failed or protective stop geometry
                            #   is missing/invalid.
                            # SAFE ROLLBACK: Previous unconditional fallthrough lines preserved below as comments.
                            # -----------------------------------------------------------------------------
                            # [PREVIOUS CODE - PRESERVED]:
                            # applog.warning("engine.reconciliation", f"WARN_ORPHAN_ADOPTED: Broker orphan {orphan_sym} ...")
                            # # fell straight through unconditionally to:
                            # applog.error("engine.heartbeat", f"CRITICAL: Orphan position at broker detected for {orphan_sym} ...")
                            # await self._close_position_guarded(orphan_sym, reason="orphan_broker_reconciliation_liquidation")
                            # -----------------------------------------------------------------------------
                            # [NEW CODE]:
                            applog.error(
                                "engine.heartbeat",
                                f"CRITICAL: Orphan position at broker detected for {orphan_sym} (broker holds {broker_syms.get(orphan_sym)} with no valid adopted lot/stop; stop={stop_val}). "
                                f"Initiating immediate emergency guarded liquidation to prevent unmanaged exposure."
                            )
                            try:
                                await self._close_position_guarded(orphan_sym, reason="orphan_broker_reconciliation_liquidation")
                                applog.warning(
                                    "engine.reconciliation",
                                    f"WARN_ORPHAN_DRAINED: Unprotected broker orphan {orphan_sym} drained via emergency guarded liquidation.",
                                )
                                if hasattr(self, "orphan_reconciliation_events") and isinstance(self.orphan_reconciliation_events, list):
                                    self.orphan_reconciliation_events.append({
                                        "timestamp": now.isoformat(),
                                        "event": "WARN_ORPHAN_DRAINED",
                                        "symbol": orphan_sym,
                                        "details": "Unprotected broker orphan drained via emergency guarded liquidation.",
                                    })
                            except Exception as exc:
                                applog.error("engine.heartbeat", f"Failed to liquidate orphan position {orphan_sym}: {exc}")
                            # =============================================================================
            else:
                applog.info(
                    "engine.heartbeat",
                    f"Transient position delta for {mismatched_syms} accounted for by in-flight open orders; awaiting fill completion",
                )
        else:
            self._position_reconciliation_mismatch_streak = 0

        return position_bad
