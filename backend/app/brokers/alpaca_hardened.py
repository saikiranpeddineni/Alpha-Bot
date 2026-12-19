"""Hardened Alpaca production adapter.

This layer keeps the legacy adapter API stable while correcting Alpaca-specific
pagination, lifecycle, borrow, precision, fractional-order, and cancellation
semantics. The broker factory routes production Alpaca instances here.
"""
from __future__ import annotations

from app.brokers import alpaca as legacy
from app.brokers.alpaca_hardening import (
    asset_is_immediately_shortable,
    normalize_order_status,
    normalize_stock_price,
    normalized_qty,
)
from app.brokers.base import BrokerTimeoutError
from app.core.applog import applog
from app.core.domain import Order, OrderRequest, OrderSide, OrderStatus, OrderType


# =============================================================================
# [MODIFIED 2026-12-19]: Shared 42210000 Geometry Auto-Heal Helpers (RC-4)
# ORIGINAL INTENT: submit, replace_exit_leg, and update_stop_loss each duplicated
#   a single-shot +/-0.05 clamp on 42210000 stop geometry rejections.
# REASON FOR CHANGE: On Dec 18 QQQ ($668), market dipped $0.10 to $667.90 during
#   the retry, rejecting the single +/-0.05 attempt ($667.95) and leaving the
#   residual runner without broker protection for 90s. Centralizing a widening,
#   price-proportional 3-attempt helper prevents duplicate logic and handles
#   both low- and high-priced tickers cleanly.
# SAFE ROLLBACK: Remove helpers and restore single-shot blocks preserved below.
# -----------------------------------------------------------------------------
# [NEW CODE]:
_MAX_STOP_HEAL_ATTEMPTS = 3


def _parse_market_price_from_error(err_s: str) -> float | None:
    import re
    m_px = re.search(r'"market_price":\s*"([0-9]+(?:\.[0-9]+)?)"', err_s)
    if not m_px:
        return None
    try:
        px = float(m_px.group(1))
        return px if px > 0 else None
    except (TypeError, ValueError):
        return None


def _is_stop_geometry_error(err_s: str) -> bool:
    return "42210000" in err_s and (
        "greater than current price" in err_s or "less than current price" in err_s
    )


def _compute_healed_stop_price(live_mkt: float, is_buy_stop: bool, attempt: int) -> float:
    # Widening buffer: attempt 1 -> max($0.05, 5 bps), attempt 2 -> max($0.12, 12 bps),
    # attempt 3 -> max($0.25, 25 bps).
    floor_cents = (0.05, 0.12, 0.25)[min(max(attempt - 1, 0), 2)]
    bps_frac = (0.0005, 0.0012, 0.0025)[min(max(attempt - 1, 0), 2)]
    buffer = max(floor_cents, round(live_mkt * bps_frac, 2))
    raw_px = live_mkt + buffer if is_buy_stop else max(0.01, live_mkt - buffer)
    return round(raw_px, 2)
# =============================================================================


async def _paginate_orders(client: object, request: object, label: str = "get_orders") -> list:
    """Page Alpaca orders in ascending submission-time order.

    Alpaca's after/until filters are exclusive and based on submitted_at. The API
    exposes no order-id page cursor, so a pathological page containing 500+
    orders with the exact same submitted_at cannot be losslessly advanced. We
    fail visibly if the cursor cannot advance rather than loop or invent a
    filled/updated timestamp cursor.
    """
    from alpaca.common.enums import Sort
    from alpaca.trading.requests import GetOrdersRequest

    page_size = min(getattr(request, "limit", 500) or 500, 500)
    current_after = getattr(request, "after", None)
    before = getattr(request, "until", None)
    status = getattr(request, "status", "all")
    symbols = getattr(request, "symbols", None)
    side = getattr(request, "side", None)
    nested = getattr(request, "nested", None)
    all_orders: list = []
    seen_ids: set[str] = set()

    while True:
        kwargs = {
            "status": status,
            "after": current_after,
            "limit": page_size,
            "direction": Sort.ASC,
        }
        if before is not None:
            kwargs["until"] = before
        if symbols is not None:
            kwargs["symbols"] = symbols
        if side is not None:
            kwargs["side"] = side
        if nested is not None:
            kwargs["nested"] = nested

        page = await legacy._call(
            client.get_orders,
            GetOrdersRequest(**kwargs),
            label=f"{label}/page{len(all_orders) // page_size + 1}",
        )
        if not page:
            break

        new_count = 0
        for order in page:
            oid = str(getattr(order, "id", ""))
            if oid and oid not in seen_ids:
                seen_ids.add(oid)
                all_orders.append(order)
                new_count += 1

        # =============================================================================
        # [MODIFIED 2026-12-19]: Warn on Potential nested=True Truncation (RC-1A)
        # ORIGINAL INTENT: Broke immediately whenever len(page) < page_size.
        # REASON FOR CHANGE: Alpaca applies limit=500 on flat rows BEFORE nesting
        #   child legs (and hides replaced/canceled children), so nested=True returns
        #   145-183 parents (<500) even when 500+ flat orders exist, truncating Page 1.
        #   poll_fills now uses nested=False; warn loudly if any caller passes nested=True.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if len(page) < page_size:
        #     break
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if len(page) < page_size:
            if nested:
                applog.warning(
                    "broker.alpaca",
                    f"{label}: nested=True returned {len(page)} < {page_size} parent rows; "
                    "Alpaca applies limit on flat rows before nesting, so results may be truncated",
                )
            break
        # =============================================================================
        if new_count == 0:
            applog.error("broker.alpaca", f"{label}: pagination returned no new order IDs")
            break

        submitted_at = getattr(page[-1], "submitted_at", None)
        if submitted_at is None or submitted_at == current_after:
            applog.error("broker.alpaca", f"{label}: submitted_at pagination cursor did not advance")
            break
        current_after = submitted_at

    return all_orders


# Inherited bootstrap/fill reconciliation resolve this module global at runtime.
legacy._paginate_orders = _paginate_orders


class AlpacaBroker(legacy.AlpacaBroker):
    """Production Alpaca adapter with conservative broker-side safety semantics."""

    def _to_order(self, raw) -> Order:  # noqa: ANN001
        # Conversion is also used during recovery/tests where an adapter can be
        # instantiated without running the network-owning constructor. Strategy
        # attribution is optional metadata, so absence must fall back to Alpaca
        # rather than make otherwise valid broker order state unparseable.
        if not hasattr(self, "_meta"):
            self._meta = {}
        if not hasattr(self, "_symbol_strategies"):
            self._symbol_strategies = {}
        order = super()._to_order(raw)
        order.status = normalize_order_status(getattr(raw, "status", None))
        return order

    async def submit(self, req: OrderRequest) -> Order:
        from alpaca.trading.enums import OrderClass, TimeInForce
        from alpaca.trading.enums import OrderSide as ASide
        from alpaca.trading.requests import (
            LimitOrderRequest,
            MarketOrderRequest,
            StopLimitOrderRequest,
            StopLossRequest,
            StopOrderRequest,
            TakeProfitRequest,
        )

        side = ASide.BUY if req.side == OrderSide.BUY else ASide.SELL
        has_stop = req.stop_loss is not None
        has_target = req.take_profit is not None
        has_advanced_legs = has_stop or has_target

        qty = normalized_qty(
            req.qty,
            allow_fractional=req.order_type == OrderType.MARKET and not has_advanced_legs,
        )
        kwargs: dict = {
            "symbol": req.symbol.upper(),
            "qty": qty,
            "side": side,
            "time_in_force": TimeInForce.DAY,
            "client_order_id": req.client_order_id,
        }

        if has_advanced_legs:
            if has_stop and has_target:
                kwargs["order_class"] = OrderClass.BRACKET
                kwargs["stop_loss"] = StopLossRequest(stop_price=normalize_stock_price(req.stop_loss))
                kwargs["take_profit"] = TakeProfitRequest(limit_price=normalize_stock_price(req.take_profit))
            elif has_stop:
                kwargs["order_class"] = OrderClass.OTO
                kwargs["stop_loss"] = StopLossRequest(stop_price=normalize_stock_price(req.stop_loss))
            elif has_target:
                kwargs["order_class"] = OrderClass.OTO
                kwargs["take_profit"] = TakeProfitRequest(limit_price=normalize_stock_price(req.take_profit))

        if req.order_type == OrderType.MARKET:
            request = MarketOrderRequest(**kwargs)
        elif req.order_type == OrderType.LIMIT:
            if req.limit_price is None:
                raise ValueError("LIMIT orders require limit_price")
            request = LimitOrderRequest(
                limit_price=normalize_stock_price(req.limit_price), **kwargs
            )
        elif req.order_type == OrderType.STOP:
            if req.stop_price is None:
                raise ValueError("STOP orders require stop_price")
            request = StopOrderRequest(
                stop_price=normalize_stock_price(req.stop_price), **kwargs
            )
        elif req.order_type == OrderType.STOP_LIMIT:
            if req.stop_price is None or req.limit_price is None:
                raise ValueError("STOP_LIMIT orders require stop_price and limit_price")
            request = StopLimitOrderRequest(
                stop_price=normalize_stock_price(req.stop_price),
                limit_price=normalize_stock_price(req.limit_price),
                **kwargs,
            )
        else:
            raise ValueError(f"Unsupported Alpaca order type: {req.order_type}")

        try:
            raw = await legacy._call(
                self._client.submit_order,
                request,
                label=f"submit_order/{req.symbol}",
            )
        except BrokerTimeoutError:
            raise
        # =============================================================================
        # [MODIFIED 2026-10-23]: Auto-Heal 42210000 Stop Price Geometry Rejections on Submit
        # ORIGINAL INTENT: Unconditionally marked order as REJECTED when submit_order threw an exception.
        # REASON FOR CHANGE: Live market price drift frequently pushes price past requested stop price
        # before the HTTP request arrives, triggering Alpaca 42210000 ("stop price must be greater/less than current price").
        # By parsing the live market_price from Alpaca's error JSON, clamping stop_price (+0.05 for buy stops, -0.05 for sell stops),
        # and retrying immediately, the protective stop order is safely and automatically healed.
        # SAFE ROLLBACK: Previous exception handler preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # except Exception as exc:  # noqa: BLE001
        #     if not self._is_definitive_rejection(exc):
        #         msg = (
        #             f"Ambiguous submission result for {req.symbol} "
        #             f"({req.client_order_id}): {exc}"
        #         )
        #         applog.error("broker.alpaca", msg)
        #         raise BrokerTimeoutError(msg) from exc
        #     err_msg = str(exc).lower()
        #     if "not allowed to short" in err_msg or "40310000" in err_msg:
        #         self._shorting_enabled = False
        #         self._shortable_cache[req.symbol.upper()] = False
        #     applog.error(
        #         "broker.alpaca", f"Order rejected {req.symbol} {req.side} {qty}: {exc}"
        #     )
        #     return Order(
        #         client_order_id=req.client_order_id,
        #         symbol=req.symbol.upper(),
        #         side=req.side,
        #         qty=float(qty),
        #         order_type=req.order_type,
        #         limit_price=req.limit_price,
        #         status=OrderStatus.REJECTED,
        #         strategy=req.strategy,
        #         reason=f"{req.reason} | rejected: {exc}",
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        except Exception as exc:  # noqa: BLE001
            err_s = str(exc)
            # =============================================================================
            # [MODIFIED 2026-12-19]: Bounded 3-Attempt Widening 42210000 Stop Heal (RC-4)
            # ORIGINAL INTENT: Single retry clamped stop to live_mkt +/- 0.05.
            # REASON FOR CHANGE: On Dec 18 QQQ ($668 -> $667.90), one +/-0.05 retry
            #   ($667.95) still crossed the live price and left the runner unprotected.
            # SAFE ROLLBACK: Previous single-shot block preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if "42210000" in err_s and ("greater than current price" in err_s or "less than current price" in err_s):
            #     import re
            #     m_px = re.search(r'"market_price":\s*"([0-9\.]+)"', err_s)
            #     if m_px:
            #         live_mkt = float(m_px.group(1))
            #         is_buy = req.side == OrderSide.BUY
            #         healed_stop = round(live_mkt + 0.05 if is_buy else live_mkt - 0.05, 2)
            #         if hasattr(request, "stop_price"):
            #             request.stop_price = normalize_stock_price(healed_stop)
            #         try:
            #             raw = await legacy._call(
            #                 self._client.submit_order,
            #                 request,
            #                 label=f"submit_order/{req.symbol}_healed",
            #             )
            #             applog.info(
            #                 "broker.alpaca",
            #                 f"Auto-healed submitted stop price for {req.symbol} to {healed_stop:.2f} (market: {live_mkt:.2f})",
            #             )
            #             self._meta[str(raw.id)] = (req.strategy, req.reason)
            #             self._symbol_strategies[req.symbol.upper()] = req.strategy
            #             order = self._to_order(raw)
            #             order.stop_loss = healed_stop
            #             order.take_profit = req.take_profit
            #             applog.trade(
            #                 "broker.alpaca",
            #                 f"Submitted {req.side.upper()} {qty} {req.symbol} ({req.strategy}) [healed stop @ {healed_stop:.2f}]",
            #             )
            #             return order
            #         except Exception as heal_exc:
            #             applog.warning("broker.alpaca", f"Auto-heal retry failed for {req.symbol}: {heal_exc}")
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if _is_stop_geometry_error(err_s) and hasattr(request, "stop_price"):
                heal_err_s = err_s
                is_buy_stop = (req.side == OrderSide.BUY) or ("greater than current price" in err_s)
                for attempt in range(1, _MAX_STOP_HEAL_ATTEMPTS + 1):
                    live_mkt = _parse_market_price_from_error(heal_err_s)
                    if live_mkt is None:
                        break
                    healed_stop = _compute_healed_stop_price(live_mkt, is_buy_stop, attempt)
                    request.stop_price = normalize_stock_price(healed_stop)
                    try:
                        raw = await legacy._call(
                            self._client.submit_order,
                            request,
                            label=f"submit_order/{req.symbol}_healed_{attempt}",
                        )
                        applog.info(
                            "broker.alpaca",
                            f"Auto-healed submitted stop price for {req.symbol} to {healed_stop:.2f} "
                            f"(market: {live_mkt:.2f}, attempt {attempt}/{_MAX_STOP_HEAL_ATTEMPTS})",
                        )
                        self._meta[str(raw.id)] = (req.strategy, req.reason)
                        self._symbol_strategies[req.symbol.upper()] = req.strategy
                        order = self._to_order(raw)
                        order.stop_loss = healed_stop
                        order.take_profit = req.take_profit
                        applog.trade(
                            "broker.alpaca",
                            f"Submitted {req.side.upper()} {qty} {req.symbol} ({req.strategy}) [healed stop @ {healed_stop:.2f}]",
                        )
                        return order
                    except Exception as heal_exc:
                        heal_err_s = str(heal_exc)
                        applog.warning(
                            "broker.alpaca",
                            f"Auto-heal retry {attempt}/{_MAX_STOP_HEAL_ATTEMPTS} failed for {req.symbol}: {heal_exc}",
                        )
                        if not _is_stop_geometry_error(heal_err_s):
                            break
            # =============================================================================

            if not self._is_definitive_rejection(exc):
                msg = (
                    f"Ambiguous submission result for {req.symbol} "
                    f"({req.client_order_id}): {exc}"
                )
                applog.error("broker.alpaca", msg)
                raise BrokerTimeoutError(msg) from exc

            err_msg = str(exc).lower()
            if "not allowed to short" in err_msg or "40310000" in err_msg:
                self._shorting_enabled = False
                self._shortable_cache[req.symbol.upper()] = False
            applog.error(
                "broker.alpaca", f"Order rejected {req.symbol} {req.side} {qty}: {exc}"
            )
            return Order(
                client_order_id=req.client_order_id,
                symbol=req.symbol.upper(),
                side=req.side,
                qty=float(qty),
                order_type=req.order_type,
                limit_price=req.limit_price,
                status=OrderStatus.REJECTED,
                strategy=req.strategy,
                reason=f"{req.reason} | rejected: {exc}",
            )
        # =============================================================================

        self._meta[str(raw.id)] = (req.strategy, req.reason)
        self._symbol_strategies[req.symbol.upper()] = req.strategy
        order = self._to_order(raw)
        order.stop_loss = req.stop_loss
        order.take_profit = req.take_profit
        applog.trade(
            "broker.alpaca",
            f"Submitted {req.side.upper()} {qty} {req.symbol} ({req.strategy})",
        )
        return order

    async def is_shortable(self, symbol: str) -> bool:
        if self._shorting_enabled is False:
            return False
        sym = symbol.upper()
        # =============================================================================
        # [MODIFIED 2026-12-16]: Wire hardened is_shortable() to shared TTL cache
        # ORIGINAL INTENT: Overrode legacy.AlpacaBroker.is_shortable with permanent dict
        #   caching, shadowing the TTL fix in alpaca.py for all production runs.
        # REASON FOR CHANGE: create_broker("alpaca") instantiates alpaca_hardened.AlpacaBroker,
        #   so it must use _get_shortable_cached/_set_shortable_cached (300s True / 60s False).
        # SAFE ROLLBACK: Restore `if sym in self._shortable_cache: return self._shortable_cache[sym]`.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if sym in self._shortable_cache:
        #     return self._shortable_cache[sym]
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        cached = self._get_shortable_cached(sym)
        if cached is not None:
            return cached
        # =============================================================================

        try:
            acct = await legacy._call(self._client.get_account, label="get_account")
            permission = getattr(acct, "shorting_enabled", None)
            if permission is None:
                applog.warning(
                    "broker.alpaca",
                    "Account response omitted shorting_enabled; failing closed",
                )
                return False
            self._shorting_enabled = bool(permission)
            if not self._shorting_enabled:
                self._set_shortable_cached(sym, False)
                return False
        except Exception as exc:  # noqa: BLE001
            if self._shorting_enabled is None:
                applog.warning(
                    "broker.alpaca",
                    f"Failed to verify account shorting permission: {exc}",
                )
                return False

        try:
            asset = await legacy._call(
                self._client.get_asset, sym, label=f"get_asset/{sym}"
            )
            shortable = asset_is_immediately_shortable(asset)
            # =============================================================================
            # [MODIFIED 2026-12-16]: Record shortability with TTL timestamp
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self._shortable_cache[sym] = shortable
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            self._set_shortable_cached(sym, shortable)
            # =============================================================================
            return shortable
        except Exception as exc:  # noqa: BLE001
            applog.warning(
                "broker.alpaca", f"Failed to check shortability for {sym}: {exc}"
            )
            return False

    async def replace_exit_leg(
        self,
        order_id: str,
        *,
        limit_price: float | None = None,
        stop_price: float | None = None,
    ) -> Order | None:
        """Replace one live bracket/OCO exit leg and verify broker truth.

        Alpaca documents that a successful PATCH does not prove the replacement
        won the race with an execution.  Therefore the returned replacement ID is
        re-fetched and its requested price is verified before callers may treat
        the new protection as authoritative.
        """
        if (limit_price is None) == (stop_price is None):
            raise ValueError("replace_exit_leg requires exactly one price field")
        from alpaca.trading.requests import ReplaceOrderRequest

        kwargs = {}
        if limit_price is not None:
            kwargs["limit_price"] = normalize_stock_price(limit_price)
        else:
            kwargs["stop_price"] = normalize_stock_price(stop_price)
        try:
            raw = await legacy._call(
                self._client.replace_order_by_id,
                order_id,
                ReplaceOrderRequest(**kwargs),
                label=f"replace_order/{order_id}",
            )
            replacement_id = str(getattr(raw, "id", "") or "")
            if not replacement_id:
                applog.warning("broker.alpaca", f"replace {order_id}: broker returned no replacement id")
                return None
            verified = await legacy._call(
                self._client.get_order_by_id,
                replacement_id,
                label=f"verify_replacement/{replacement_id}",
            )
            status = normalize_order_status(getattr(verified, "status", None))
            # =============================================================================
            # [MODIFIED 2026-12-19]: Treat FILLED Replacement as Executed Stop, Not Failure (RC-4)
            # ORIGINAL INTENT: Rejected REJECTED, CANCELED, and FILLED replacements identically
            #   as unconfirmed replacements returning None.
            # REASON FOR CHANGE: On Dec 18 NKE (c3a4d97a), the stop executed during PATCH,
            #   returning OrderStatus.FILLED. Treating FILLED as failure rolled back the PIS
            #   floor to 32.14 while the position was already closed at broker.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if status in {OrderStatus.REJECTED, OrderStatus.CANCELED, OrderStatus.FILLED}:
            #     applog.warning("broker.alpaca", f"replace {order_id}: replacement {replacement_id} is {status}")
            #     return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if status in {OrderStatus.REJECTED, OrderStatus.CANCELED}:
                applog.warning("broker.alpaca", f"replace {order_id}: replacement {replacement_id} is {status}")
                return None
            if status == OrderStatus.FILLED:
                applog.info(
                    "broker.alpaca",
                    f"replace {order_id}: replacement {replacement_id} already FILLED at broker; preserving floor",
                )
                return self._to_order(verified)
            # =============================================================================
            actual = getattr(verified, "limit_price" if limit_price is not None else "stop_price", None)
            expected = float(limit_price if limit_price is not None else stop_price)
            if actual is None or abs(float(actual) - expected) > 0.011:
                applog.warning(
                    "broker.alpaca",
                    f"replace {order_id}: price verification failed expected={expected:.4f} actual={actual}",
                )
                return None
            return self._to_order(verified)
        except BrokerTimeoutError:
            applog.warning("broker.alpaca", f"replace {order_id} timed out; replacement state is ambiguous")
            return None
        # =============================================================================
        # [MODIFIED 2026-10-23]: Idempotent 42210000 Stop Replacement Confirmation & Auto-Heal
        # ORIGINAL INTENT: Handled market drift auto-healing, but treated "order parameters are not changed"
        # as an error, causing false warnings and repeated failed replacement attempts in downstream PIS loops.
        # REASON FOR CHANGE: When stop parameters are unchanged, the protective stop is already at the target
        # level at the broker; treating it as an idempotent confirmation ensures system state stays synchronized.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # except Exception as exc:  # noqa: BLE001
        #     err_s = str(exc)
        #     if "42210000" in err_s and ("greater than current price" in err_s or "less than current price" in err_s) and stop_price is not None:
        #         import re
        #         m_px = re.search(r'"market_price":\s*"([0-9\.]+)"', err_s)
        #         if m_px:
        #             live_mkt = float(m_px.group(1))
        #             is_buy_stop = "greater than current price" in err_s
        #             healed_stop = round(live_mkt + 0.05 if is_buy_stop else live_mkt - 0.05, 2)
        #             try:
        #                 kwargs2 = dict(kwargs)
        #                 kwargs2["stop_price"] = normalize_stock_price(healed_stop)
        #                 raw2 = await legacy._call(
        #                     self._client.replace_order_by_id,
        #                     order_id,
        #                     ReplaceOrderRequest(**kwargs2),
        #                     label=f"replace_order/{order_id}_healed",
        #                 )
        #                 replacement_id = str(getattr(raw2, "id", "") or "")
        #                 if replacement_id:
        #                     verified2 = await legacy._call(
        #                         self._client.get_order_by_id,
        #                         replacement_id,
        #                         label=f"verify_replacement/{replacement_id}",
        #                     )
        #                     applog.info(
        #                         "broker.alpaca",
        #                         f"Auto-healed stop price replacement for order {order_id} to {healed_stop:.2f} (market: {live_mkt:.2f})",
        #                     )
        #                     return self._to_order(verified2)
        #             except Exception as heal_exc2:
        #                 applog.warning("broker.alpaca", f"Auto-heal replace failed for {order_id}: {heal_exc2}")
        #
        #     applog.warning("broker.alpaca", f"replace {order_id} failed: {exc}")
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        except Exception as exc:  # noqa: BLE001
            err_s = str(exc)
            # 1. Idempotent confirmation: if parameters are unchanged, the stop is already active at target price
            if "order parameters are not changed" in err_s or ("42210000" in err_s and "not changed" in err_s):
                try:
                    existing = await legacy._call(
                        self._client.get_order_by_id,
                        order_id,
                        label=f"fetch_unchanged_order/{order_id}",
                    )
                    target_px = stop_price if stop_price is not None else limit_price
                    applog.info(
                        "broker.alpaca",
                        f"replace {order_id}: order parameters are already identical at broker ({target_px}); treating replacement as confirmed no-op",
                    )
                    return self._to_order(existing)
                except Exception as fetch_exc:
                    applog.warning("broker.alpaca", f"replace {order_id}: parameters unchanged but could not fetch existing order: {fetch_exc}")
                    return None

            # 2. Geometry auto-heal: market drift past stop price
            # =============================================================================
            # [MODIFIED 2026-12-19]: Bounded 3-Attempt Geometry Auto-Heal in replace_exit_leg (RC-4)
            # ORIGINAL INTENT: Single retry clamped replacement stop to live_mkt +/- 0.05
            #   and returned verified2 without checking terminal REJECTED/CANCELED status.
            # REASON FOR CHANGE: Survive rapid multi-tick price drift during stop ratcheting
            #   and return FILLED status cleanly while rejecting REJECTED/CANCELED replacements.
            # SAFE ROLLBACK: Previous single-shot block preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if "42210000" in err_s and ("greater than current price" in err_s or "less than current price" in err_s) and stop_price is not None:
            #     import re
            #     m_px = re.search(r'"market_price":\s*"([0-9\.]+)"', err_s)
            #     if m_px:
            #         live_mkt = float(m_px.group(1))
            #         is_buy_stop = "greater than current price" in err_s
            #         healed_stop = round(live_mkt + 0.05 if is_buy_stop else live_mkt - 0.05, 2)
            #         try:
            #             kwargs2 = dict(kwargs)
            #             kwargs2["stop_price"] = normalize_stock_price(healed_stop)
            #             raw2 = await legacy._call(
            #                 self._client.replace_order_by_id,
            #                 order_id,
            #                 ReplaceOrderRequest(**kwargs2),
            #                 label=f"replace_order/{order_id}_healed",
            #             )
            #             replacement_id = str(getattr(raw2, "id", "") or "")
            #             if replacement_id:
            #                 verified2 = await legacy._call(
            #                     self._client.get_order_by_id,
            #                     replacement_id,
            #                     label=f"verify_replacement/{replacement_id}",
            #                 )
            #                 applog.info(
            #                     "broker.alpaca",
            #                     f"Auto-healed stop price replacement for order {order_id} to {healed_stop:.2f} (market: {live_mkt:.2f})",
            #                 )
            #                 return self._to_order(verified2)
            #         except Exception as heal_exc2:
            #             applog.warning("broker.alpaca", f"Auto-heal replace failed for {order_id}: {heal_exc2}")
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if _is_stop_geometry_error(err_s) and stop_price is not None:
                heal_err_s = err_s
                is_buy_stop = "greater than current price" in err_s
                for attempt in range(1, _MAX_STOP_HEAL_ATTEMPTS + 1):
                    live_mkt = _parse_market_price_from_error(heal_err_s)
                    if live_mkt is None:
                        break
                    healed_stop = _compute_healed_stop_price(live_mkt, is_buy_stop, attempt)
                    try:
                        kwargs2 = dict(kwargs)
                        kwargs2["stop_price"] = normalize_stock_price(healed_stop)
                        raw2 = await legacy._call(
                            self._client.replace_order_by_id,
                            order_id,
                            ReplaceOrderRequest(**kwargs2),
                            label=f"replace_order/{order_id}_healed_{attempt}",
                        )
                        replacement_id = str(getattr(raw2, "id", "") or "")
                        if replacement_id:
                            verified2 = await legacy._call(
                                self._client.get_order_by_id,
                                replacement_id,
                                label=f"verify_replacement/{replacement_id}",
                            )
                            v2_status = normalize_order_status(getattr(verified2, "status", None))
                            if v2_status in {OrderStatus.REJECTED, OrderStatus.CANCELED}:
                                applog.warning(
                                    "broker.alpaca",
                                    f"replace {order_id}: healed replacement {replacement_id} is {v2_status}",
                                )
                                return None
                            applog.info(
                                "broker.alpaca",
                                f"Auto-healed stop price replacement for order {order_id} to {healed_stop:.2f} "
                                f"(market: {live_mkt:.2f}, attempt {attempt}/{_MAX_STOP_HEAL_ATTEMPTS}, status={v2_status})",
                            )
                            return self._to_order(verified2)
                        break
                    except Exception as heal_exc2:
                        heal_err_s = str(heal_exc2)
                        applog.warning(
                            "broker.alpaca",
                            f"Auto-heal replace attempt {attempt}/{_MAX_STOP_HEAL_ATTEMPTS} failed for {order_id}: {heal_exc2}",
                        )
                        if not _is_stop_geometry_error(heal_err_s):
                            break
            # =============================================================================

            applog.warning("broker.alpaca", f"replace {order_id} failed: {exc}")
            return None
        # =============================================================================

    async def cancel_all(self) -> None:
        """Request cancellation and verify no open orders remain."""
        from alpaca.trading.requests import GetOrdersRequest

        try:
            responses = await legacy._call(
                self._client.cancel_orders, label="cancel_all_orders"
            )
            failures = []
            for response in responses or []:
                status = getattr(response, "status", None)
                if status is not None and not (200 <= int(status) < 300):
                    failures.append(str(getattr(response, "id", "unknown")))
            if failures:
                applog.warning(
                    "broker.alpaca",
                    f"cancel_all: broker reported cancellation failures: {failures}",
                )

            # =============================================================================
            # [MODIFIED 2026-12-19]: Bounded Async Settlement Polling in cancel_all (RC-4)
            # ORIGINAL INTENT: Checked open orders exactly once immediately after cancel_orders.
            # REASON FOR CHANGE: Alpaca processes cancellations asynchronously; on Dec 18 EOD
            #   flatten (L54781, L54795) pending_cancel orders triggered false ERROR verification
            #   failures that cleared moments later. Poll up to 4 times (~1.5s total) before erroring.
            # SAFE ROLLBACK: Previous single check preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # remaining = await legacy._call(
            #     self._client.get_orders,
            #     GetOrdersRequest(status="open", limit=500),
            #     label="get_orders/cancel_all_verify",
            # )
            # if remaining:
            #     ids = [str(getattr(o, "id", "unknown")) for o in remaining]
            #     applog.error(
            #         "broker.alpaca",
            #         f"cancel_all verification failed; open orders remain: {ids}",
            #     )
            #     return
            # applog.info("broker.alpaca", "cancel_all: verified no open orders remain")
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            import asyncio
            remaining = []
            for delay in (0.0, 0.25, 0.5, 0.75):
                if delay > 0.0:
                    await asyncio.sleep(delay)
                remaining = await legacy._call(
                    self._client.get_orders,
                    GetOrdersRequest(status="open", limit=500),
                    label="get_orders/cancel_all_verify",
                )
                if not remaining:
                    applog.info("broker.alpaca", "cancel_all: verified no open orders remain")
                    return
            ids = [str(getattr(o, "id", "unknown")) for o in remaining]
            applog.error(
                "broker.alpaca",
                f"cancel_all verification failed; open orders remain: {ids}",
            )
            return
            # =============================================================================
        except BrokerTimeoutError:
            applog.error("broker.alpaca", "cancel_all timed out; state is ambiguous")
        except Exception as exc:  # noqa: BLE001
            applog.warning(
                "broker.alpaca", f"cancel_all failed or could not be verified: {exc}"
            )

    # =============================================================================
    # [MODIFIED 2026-10-23]: Implement update_stop_loss and resize_protective_orders on AlpacaBroker
    # ORIGINAL INTENT: AlpacaBroker relied on engine-level synthetic stops or replace_exit_leg only.
    # REASON FOR CHANGE: Complete Two-Step Peak-R Ladder requires high-level stop ratcheting
    # and odd-lot protective order resizing with strict monotonic protection and auto-healing.
    # SAFE ROLLBACK: Remove these methods; falls back to Broker base no-ops.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    async def update_stop_loss(self, symbol: str, stop_price: float) -> bool:
        """Ratchet the protective stop of an open position to a better price with monotonic guard and 422 healing."""
        import asyncio
        from alpaca.trading.enums import OrderSide as ASide, QueryOrderStatus, TimeInForce
        from alpaca.trading.requests import GetOrdersRequest, ReplaceOrderRequest, StopOrderRequest

        sym = symbol.upper()
        try:
            raw = await legacy._call(
                self._client.get_orders,
                GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[sym]),
                label=f"get_orders/{sym}",
            )
            own_entries = self._own_working_entries(raw) if hasattr(self, "_own_working_entries") else set()
            stop_orders = [
                o for o in raw
                if str(getattr(o, "id", "")) not in own_entries and "stop" in str(getattr(o, "type", "")).lower()
            ]

            pos = None
            try:
                pos = await legacy._call(self._client.get_open_position, sym, label=f"get_open_position/{sym}")
                qty = int(float(stop_orders[0].qty)) if stop_orders else int(abs(float(pos.qty)))
                is_long = float(pos.qty) > 0
                exit_side = ASide.SELL if is_long else ASide.BUY
                current_price = float(pos.current_price) if getattr(pos, "current_price", None) else None
            except Exception:
                qty = int(float(stop_orders[0].qty)) if stop_orders else 0
                is_long = True
                exit_side = ASide.SELL
                current_price = None

            if current_price is not None and current_price > 0:
                if is_long and stop_price >= current_price:
                    applog.warning(
                        "broker.alpaca",
                        f"Refusing to update stop for long {sym}: stop {stop_price:.2f} >= current price {current_price:.2f}",
                    )
                    return False
                if not is_long and stop_price <= current_price:
                    applog.warning(
                        "broker.alpaca",
                        f"Refusing to update stop for short {sym}: stop {stop_price:.2f} <= current price {current_price:.2f}",
                    )
                    return False

            # Strict Monotonic Ratchet Guard: never downgrade stops
            for o in stop_orders:
                cur_sp = float(o.stop_price) if getattr(o, "stop_price", None) else None
                if cur_sp is not None:
                    if abs(cur_sp - stop_price) < 0.01:
                        return True
                    if is_long and stop_price < cur_sp - 0.01:
                        applog.warning(
                            "broker.alpaca",
                            f"{sym}: Refusing to downgrade stop for long: requested {stop_price:.2f} < existing {cur_sp:.2f}",
                        )
                        return True
                    elif not is_long and stop_price > cur_sp + 0.01:
                        applog.warning(
                            "broker.alpaca",
                            f"{sym}: Refusing to downgrade stop for short: requested {stop_price:.2f} > existing {cur_sp:.2f}",
                        )
                        return True

            # Replace existing stop order
            for o in stop_orders:
                try:
                    req_replace = ReplaceOrderRequest(stop_price=normalize_stock_price(stop_price))
                    res = await legacy._call(self._client.replace_order_by_id, str(o.id), req_replace, label=f"replace_order/{o.id}")
                    if res and hasattr(res, "id"):
                        self._meta[str(res.id)] = ("alpaca", "stop_loss")
                    return True
                except Exception as e:
                    err_s = str(e)
                    # =============================================================================
                    # [MODIFIED 2026-12-19]: Bounded 3-Attempt Heal in update_stop_loss Replace (RC-4)
                    # ORIGINAL INTENT: Single +/-0.05 retry on 42210000 during replace_order_by_id.
                    # REASON FOR CHANGE: Use centralized widening buffer helper across all stop paths.
                    # SAFE ROLLBACK: Previous single-shot block preserved below as comments.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if "42210000" in err_s and ("greater than current price" in err_s or "less than current price" in err_s):
                    #     import re
                    #     m_px = re.search(r'"market_price":\s*"([0-9\.]+)"', err_s)
                    #     if m_px:
                    #         live_mkt = float(m_px.group(1))
                    #         healed_stop = round(live_mkt + 0.05 if not is_long else live_mkt - 0.05, 2)
                    #         try:
                    #             req_healed = ReplaceOrderRequest(stop_price=normalize_stock_price(healed_stop))
                    #             res2 = await legacy._call(self._client.replace_order_by_id, str(o.id), req_healed, label=f"replace_order/{o.id}_healed")
                    #             if res2 and hasattr(res2, "id"):
                    #                 self._meta[str(res2.id)] = ("alpaca", "stop_loss")
                    #             applog.info(
                    #                 "broker.alpaca",
                    #                 f"Auto-healed stop price geometry for {sym} to {healed_stop:.2f} (market: {live_mkt:.2f})",
                    #             )
                    #             return True
                    #         except Exception:
                    #             pass
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    if _is_stop_geometry_error(err_s):
                        heal_err_s = err_s
                        for attempt in range(1, _MAX_STOP_HEAL_ATTEMPTS + 1):
                            live_mkt = _parse_market_price_from_error(heal_err_s)
                            if live_mkt is None:
                                break
                            healed_stop = _compute_healed_stop_price(live_mkt, not is_long, attempt)
                            try:
                                req_healed = ReplaceOrderRequest(stop_price=normalize_stock_price(healed_stop))
                                res2 = await legacy._call(
                                    self._client.replace_order_by_id,
                                    str(o.id),
                                    req_healed,
                                    label=f"replace_order/{o.id}_healed_{attempt}",
                                )
                                if res2 and hasattr(res2, "id"):
                                    self._meta[str(res2.id)] = ("alpaca", "stop_loss")
                                applog.info(
                                    "broker.alpaca",
                                    f"Auto-healed stop price geometry for {sym} to {healed_stop:.2f} "
                                    f"(market: {live_mkt:.2f}, attempt {attempt}/{_MAX_STOP_HEAL_ATTEMPTS})",
                                )
                                return True
                            except Exception as heal_e:
                                heal_err_s = str(heal_e)
                                if not _is_stop_geometry_error(heal_err_s):
                                    break
                    # =============================================================================
                    applog.warning("broker.alpaca", f"replace_order_by_id for {sym} ({o.id}) failed: {e}")
                    break

            # If no open stop order exists, submit a clean protective stop
            if not stop_orders and qty > 0:
                new_req = StopOrderRequest(
                    symbol=sym,
                    qty=qty,
                    side=exit_side,
                    time_in_force=TimeInForce.DAY,
                    stop_price=normalize_stock_price(stop_price),
                )
                try:
                    new_order = await legacy._call(self._client.submit_order, new_req, label=f"submit_clean_stop/{sym}")
                except Exception as sub_err:
                    sub_s = str(sub_err)
                    # =============================================================================
                    # [MODIFIED 2026-12-19]: Bounded 3-Attempt Heal in Clean Stop Submit (RC-4)
                    # ORIGINAL INTENT: Single +/-0.05 retry on 42210000 when submitting clean stop.
                    # REASON FOR CHANGE: Use centralized widening buffer helper across all stop paths.
                    # SAFE ROLLBACK: Previous single-shot block preserved below as comments.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if "42210000" in sub_s and ("greater than current price" in sub_s or "less than current price" in sub_s):
                    #     import re
                    #     m_px = re.search(r'"market_price":\s*"([0-9\.]+)"', sub_s)
                    #     if m_px:
                    #         live_mkt = float(m_px.group(1))
                    #         healed_stop = round(live_mkt + 0.05 if not is_long else live_mkt - 0.05, 2)
                    #         new_req.stop_price = normalize_stock_price(healed_stop)
                    #         new_order = await legacy._call(self._client.submit_order, new_req, label=f"submit_clean_stop/{sym}_healed")
                    #     else:
                    #         raise
                    # else:
                    #     raise
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    if _is_stop_geometry_error(sub_s):
                        heal_err_s = sub_s
                        new_order = None
                        last_exc: Exception = sub_err
                        for attempt in range(1, _MAX_STOP_HEAL_ATTEMPTS + 1):
                            live_mkt = _parse_market_price_from_error(heal_err_s)
                            if live_mkt is None:
                                break
                            healed_stop = _compute_healed_stop_price(live_mkt, not is_long, attempt)
                            new_req.stop_price = normalize_stock_price(healed_stop)
                            try:
                                new_order = await legacy._call(
                                    self._client.submit_order,
                                    new_req,
                                    label=f"submit_clean_stop/{sym}_healed_{attempt}",
                                )
                                break
                            except Exception as heal_sub_err:
                                last_exc = heal_sub_err
                                heal_err_s = str(heal_sub_err)
                                if not _is_stop_geometry_error(heal_err_s):
                                    break
                        if new_order is None:
                            raise last_exc
                    else:
                        raise
                    # =============================================================================
                self._meta[str(new_order.id)] = ("alpaca", "stop_loss")
                applog.info("broker.alpaca", f"Set clean protective stop for {sym}: {qty} shares @ {new_req.stop_price:.2f}")
                return True

            return False
        except Exception as exc:
            applog.error("broker.alpaca", f"update_stop_loss {sym} -> {stop_price:.2f} failed: {exc}")
            return False

    async def resize_protective_orders(self, symbol: str, target_qty: float) -> None:
        """Resize active protective orders after a partial position scale-out."""
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest, ReplaceOrderRequest

        sym = symbol.upper()
        target_qty = float(int(target_qty))
        if target_qty <= 0:
            return
        try:
            raw = await legacy._call(
                self._client.get_orders,
                GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[sym]),
                label=f"get_orders/{sym}",
            )
            own_entries = self._own_working_entries(raw) if hasattr(self, "_own_working_entries") else set()
            stop_orders = [
                o for o in raw
                if str(getattr(o, "id", "")) not in own_entries and "stop" in str(getattr(o, "type", "")).lower()
            ]
            for o in stop_orders:
                cur_qty = float(getattr(o, "qty", 0.0) or 0.0)
                if abs(cur_qty - target_qty) > 0.001:
                    try:
                        req_replace = ReplaceOrderRequest(qty=int(target_qty))
                        res = await legacy._call(self._client.replace_order_by_id, str(o.id), req_replace, label=f"resize_order/{o.id}")
                        if res and hasattr(res, "id"):
                            self._meta[str(res.id)] = ("alpaca", "stop_loss")
                        applog.info("broker.alpaca", f"Resized protective stop for {sym} to {target_qty:.0f} shares")
                    except Exception as resize_exc:
                        applog.warning("broker.alpaca", f"Failed to resize stop order {o.id} for {sym}: {resize_exc}")
        except Exception as exc:
            applog.error("broker.alpaca", f"Failed to resize protective orders for {sym}: {exc}")
    # =============================================================================
