"""Core domain models shared across the engine, brokers, strategies and API.



Pydantic models double as the wire format for the REST/WebSocket layer, so

the frontend consumes exactly what the engine produces.

"""

from __future__ import annotations



import contextvars

import uuid

from collections.abc import Callable

from datetime import UTC, datetime

from enum import StrEnum

from typing import Any



from pydantic import BaseModel, Field, model_validator



_mock_utcnow: contextvars.ContextVar[Callable[[], datetime] | None] = contextvars.ContextVar("mock_utcnow", default=None)



def utcnow() -> datetime:

    mock = _mock_utcnow.get()

    if mock is not None:

        return mock()

    return datetime.now(UTC)



def new_id() -> str:

    return uuid.uuid4().hex



class OrderSide(StrEnum):

    BUY = "buy"

    SELL = "sell"

class OrderType(StrEnum):

    MARKET = "market"

    LIMIT = "limit"

    STOP = "stop"

    STOP_LIMIT = "stop_limit"

class OrderStatus(StrEnum):

    PENDING = "pending"

    SUBMITTED = "submitted"

    PARTIALLY_FILLED = "partially_filled"

    FILLED = "filled"

    CANCELED = "canceled"

    REJECTED = "rejected"

class SignalAction(StrEnum):

    ENTER_LONG = "enter_long"

    ENTER_SHORT = "enter_short"

    EXIT = "exit"

    SCALE_OUT_HALF = "scale_out_half"

class Regime(StrEnum):

    TREND_UP = "trend_up"

    TREND_DOWN = "trend_down"

    RANGE = "range"

    VOLATILE = "volatile"



class Signal(BaseModel):

    """A trading intent produced by a strategy, before AI gating and risk sizing."""

    symbol: str

    action: SignalAction

    confidence: float = Field(ge=0.0, le=1.0)

    strategy: str

    reason: str

    price: float | None = None

    stop_loss: float | None = None

    take_profit: float | None = None

    scale_out_target: float | None = None

    trail_stop_dist: float | None = None

    omit_take_profit: bool = False

    ts: datetime = Field(default_factory=utcnow)

    decision_bar_timestamp_utc: datetime | None = None
    # =============================================================================
    # [ADDED 2026-10-25]: Forward Predicted Peak R to Broker Order Request
    # ORIGINAL INTENT: OrderRequest lacked predicted peak R parameter.
    # REASON FOR CHANGE: Enable broker position tracking to exit around predicted peak R.
    # SAFE ROLLBACK: Remove field.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    predicted_peak_r: float | None = None
    # =============================================================================

    ml_probability: float | None = None

    ml_gate_decision: str | None = None

    regime: Regime | None = None

    score: float | None = None

    candidate_id: str | None = None

    strategy_params: dict | None = None

    parent_candidate_id: str | None = None

    risk_multiplier: float = 1.0

    discovery_source: str | None = None

    scanner_score: float | None = None

    scanner_auc: float | None = None

    monte_carlo_p_target: float | None = None

    monte_carlo_p_stop: float | None = None

    monte_carlo_expected_r: float | None = None

    monte_carlo_verdict: str | None = None
    # =============================================================================
    # [ADDED 2026-10-25]: Predicted Peak R for Pre-Trade Forward Expectancy & Ratchet
    # ORIGINAL INTENT: Signal carried Monte Carlo probabilities but no predicted peak R multiple.
    # REASON FOR CHANGE: Predict future peak excursion (MFE in R) before entering trade and exit around peak R.
    # SAFE ROLLBACK: Remove predicted_peak_r field.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    predicted_peak_r: float | None = None
    # =============================================================================
    # [ADDED 2026-11-11]: R3 Cold-Start Flag and Unified Regime Posture Metadata
    # ORIGINAL INTENT: Signal lacked warmup_pending flag and unified regime metadata.
    # REASON FOR CHANGE: Enforce R3 cold-start starvation guard (warmup_pending=True) and
    # preserve unified 6-regime posture decisions across execution and telemetry.
    # SAFE ROLLBACK: Remove warmup_pending, regime_posture, and unified_regime.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    warmup_pending: bool = False
    regime_posture: Any | None = None
    unified_regime: str | None = None
    # =============================================================================



    # =============================================================================

    # [MODIFIED 2026-10-14]: CR-08 & CR-20 - Signal timestamp property alias

    # ORIGINAL INTENT: Signal stored entry creation time in `ts`. Downstream components

    # checking `signal.timestamp` received None, leaving signal_timestamp_utc unpopulated.

    # REASON FOR CHANGE: Expose `timestamp` property returning `self.ts` for clean lineage.

    # SAFE ROLLBACK: Remove property block.

    # -----------------------------------------------------------------------------

    # [NEW CODE]:

    @property

    def timestamp(self) -> datetime:

        return self.ts

    # =============================================================================



    @property

    def side(self) -> str:

        if self.action == SignalAction.ENTER_LONG:

            return "long"

        if self.action == SignalAction.ENTER_SHORT:

            return "short"

        return "exit"



    @property

    def ml_confidence(self) -> float | None:

        return self.ml_probability



    @property

    def trade_score(self) -> float | None:

        return float(self.score) * 100.0 if self.score is not None else None



class OrderRequest(BaseModel):

    """A risk-approved instruction handed to a broker."""

    symbol: str

    side: OrderSide

    qty: float

    order_type: OrderType = OrderType.MARKET

    limit_price: float | None = None

    stop_price: float | None = None

    stop_loss: float | None = None

    take_profit: float | None = None

    scale_out_target: float | None = None

    trail_stop_dist: float | None = None

    omit_take_profit: bool = False

    # =============================================================================
    # [MODIFIED 2026-12-17]: Explicit Partial Exit Intent Flag on OrderRequest (RC-3)
    # ORIGINAL INTENT: OrderRequest carried only qty and reason string without indicating
    #   whether the exit was an explicit partial trim vs full liquidation.
    # REASON FOR CHANGE: Downstream AlpacaBroker.close_position matched "exit" inside
    #   "PIS Exit Reason: ..." and escalated partial trims (e.g. CRWD 50% -> 100%).
    # SAFE ROLLBACK: Default False preserves legacy behavior; remove field to rollback.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    is_partial: bool = False
    # =============================================================================

    client_order_id: str = Field(default_factory=new_id)

    strategy: str = "manual"

    reason: str = ""

    time_in_force: str = "day"

    signal_timestamp_utc: datetime | None = None

    decision_bar_timestamp_utc: datetime | None = None

    @model_validator(mode="after")

    def validate_execution_prices(self) -> OrderRequest:

        if self.qty <= 0:

            raise ValueError("qty must be positive")

        if self.order_type == OrderType.MARKET:

            if self.limit_price is not None or self.stop_price is not None:

                raise ValueError("MARKET orders cannot specify limit_price or stop_price")

        elif self.order_type == OrderType.LIMIT:

            if self.limit_price is None or self.limit_price <= 0:

                raise ValueError("LIMIT requires positive limit_price")

            if self.stop_price is not None:

                raise ValueError("LIMIT orders cannot specify stop_price")

        elif self.order_type == OrderType.STOP:

            if self.stop_price is None or self.stop_price <= 0:

                raise ValueError("STOP requires positive stop_price")

            if self.limit_price is not None:

                raise ValueError("STOP orders cannot specify limit_price")

        elif self.order_type == OrderType.STOP_LIMIT:

            if self.stop_price is None or self.stop_price <= 0:

                raise ValueError("STOP_LIMIT requires positive stop_price")

            if self.limit_price is None or self.limit_price <= 0:

                raise ValueError("STOP_LIMIT requires positive limit_price")

        return self



class Order(BaseModel):

    id: str = Field(default_factory=new_id)

    client_order_id: str = ""

    symbol: str

    side: OrderSide

    qty: float

    order_type: OrderType

    limit_price: float | None = None

    stop_price: float | None = None

    stop_loss: float | None = None

    take_profit: float | None = None

    scale_out_target: float | None = None

    trail_stop_dist: float | None = None

    omit_take_profit: bool = False

    stop_triggered: bool = False

    status: OrderStatus = OrderStatus.PENDING

    filled_qty: float = 0.0

    filled_avg_price: float | None = None

    order_class: str | None = None

    parent_id: str | None = None

    leg: str = "entry"

    strategy: str = "manual"

    reason: str = ""

    submitted_at: datetime | None = Field(default_factory=utcnow)

    filled_at: datetime | None = None

    signal_timestamp_utc: datetime | None = None

    decision_bar_timestamp_utc: datetime | None = None
    # =============================================================================
    # [ADDED 2026-10-25]: Forward Predicted Peak R to Order
    # ORIGINAL INTENT: Order lacked predicted peak R parameter.
    # REASON FOR CHANGE: Enable broker position tracking to exit around predicted peak R.
    # SAFE ROLLBACK: Remove field.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    predicted_peak_r: float | None = None
    # =============================================================================

    @property

    def remaining_qty(self) -> float:

        return max(0.0, float(self.qty) - float(self.filled_qty or 0.0))



class Position(BaseModel):

    symbol: str

    qty: float

    avg_entry_price: float

    market_price: float

    initial_qty: float | None = None

    stop_loss: float | None = None

    take_profit: float | None = None

    scale_out_target: float | None = None

    trail_stop_dist: float | None = None

    trail_high: float | None = None

    initial_risk: float | None = None

    strategy: str = "manual"

    opened_at: datetime | None = None
    # =============================================================================
    # [ADDED 2026-10-25]: Attach Predicted Peak R to Position
    # ORIGINAL INTENT: Position tracked trail_high and initial_risk without forward peak target.
    # REASON FOR CHANGE: Ratchet trailing stop tight when position nears predicted peak R.
    # SAFE ROLLBACK: Remove field.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    predicted_peak_r: float | None = None
    # =============================================================================

    @property

    def side(self) -> str:

        return "long" if self.qty >= 0 else "short"

    @property

    def market_value(self) -> float:

        return self.qty * self.market_price

    @property

    def unrealized_pnl(self) -> float:

        return (self.market_price - self.avg_entry_price) * self.qty

    @property

    def unrealized_pnl_pct(self) -> float:

        basis = abs(self.qty) * self.avg_entry_price

        return (self.unrealized_pnl / basis * 100.0) if basis else 0.0

    def to_payload(self) -> dict:

        d = self.model_dump(mode="json")

        d.update(side=self.side, market_value=round(self.market_value, 2), unrealized_pnl=round(self.unrealized_pnl, 2), unrealized_pnl_pct=round(self.unrealized_pnl_pct, 3))

        return d



class TradeRecord(BaseModel):

    """A closed round trip."""

    id: str = Field(default_factory=new_id)

    symbol: str

    side: str

    qty: float

    entry_price: float

    exit_price: float

    entry_at: datetime

    exit_at: datetime

    pnl: float

    pnl_pct: float

    r_multiple: float | None = None

    initial_risk_per_share: float | None = None

    peak_r: float | None = None
    # =============================================================================
    # [ADDED 2026-10-25]: Record Predicted Peak R in TradeRecord
    # ORIGINAL INTENT: TradeRecord tracked only realized peak_r.
    # REASON FOR CHANGE: Enable post-trade comparison of predicted peak R vs realized peak R.
    # SAFE ROLLBACK: Remove field.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    predicted_peak_r: float | None = None
    # =============================================================================

    strategy: str = "manual"

    exit_reason: str = ""

    candidate_id: str | None = None

    initial_stop: float | None = None

    initial_risk: float | None = None

    signal_timestamp_utc: datetime | None = None

    decision_bar_timestamp_utc: datetime | None = None

    order_submitted_timestamp_utc: datetime | None = None

    entry_fill_timestamp_utc: datetime | None = None

    exit_signal_timestamp_utc: datetime | None = None

    exit_fill_timestamp_utc: datetime | None = None

    mfe: float | None = None

    mae: float | None = None

    mfe_pct: float | None = None

    mae_pct: float | None = None

    capture_efficiency: float | None = None

    hold_bars: int = 0

    metadata: dict[str, Any] | None = None



class AccountSnapshot(BaseModel):

    equity: float

    cash: float

    buying_power: float

    ts: datetime = Field(default_factory=utcnow)

class Quote(BaseModel):

    symbol: str

    price: float

    change_pct: float = 0.0

    volume: float = 0.0

    ts: datetime = Field(default_factory=utcnow)

class InsightItem(BaseModel):

    id: str = Field(default_factory=new_id)

    ts: datetime = Field(default_factory=utcnow)

    kind: str

    title: str

    detail: str

    symbol: str | None = None

    severity: str = "info"

class EngineState(StrEnum):

    STOPPED = "stopped"

    RUNNING = "running"

    HALTED = "halted"

    SAFE_MODE = "safe_mode"

class SafetyDecision(BaseModel):

    system_state: str

    market_risk_state: str

    allow_new_entries: bool

    risk_multiplier: float

    allowed_strategies: list[str]

    require_exit_only: bool

    halt_reason: str | None = None

