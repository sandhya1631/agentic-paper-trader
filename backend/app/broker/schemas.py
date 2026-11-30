from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.db.enums import OrderSide, OrderType, TimeInForce


class APIModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class AlpacaAccountRead(APIModel):
    id: str
    status: str
    currency: str = "USD"
    cash: Decimal
    portfolio_value: Decimal
    buying_power: Decimal
    equity: Decimal
    long_market_value: Decimal = Decimal("0")
    short_market_value: Decimal = Decimal("0")
    initial_margin: Decimal = Decimal("0")
    maintenance_margin: Decimal = Decimal("0")
    daytrading_buying_power: Decimal = Decimal("0")
    regt_buying_power: Decimal = Decimal("0")
    last_equity: Decimal = Decimal("0")
    daily_pnl: Decimal = Decimal("0")
    daily_pnl_percent: Decimal | None = None
    is_paper: bool = True


class AlpacaPositionRead(APIModel):
    symbol: str
    qty: Decimal
    side: str
    market_value: Decimal
    cost_basis: Decimal
    unrealized_pl: Decimal
    unrealized_plpc: Decimal
    current_price: Decimal
    avg_entry_price: Decimal


class MarketSnapshotRead(APIModel):
    symbol: str
    latest_close: Decimal
    rsi_14: Decimal | None = None
    sma_20: Decimal | None = None
    sma_50: Decimal | None = None
    bars_count: int
    timestamp: str | None = None


class OrderCreate(APIModel):
    symbol: str
    qty: int = Field(gt=0, description="Quantity of shares to buy/sell")
    side: OrderSide
    type: OrderType = OrderType.MARKET
    time_in_force: TimeInForce = TimeInForce.DAY
    limit_price: Decimal | None = Field(default=None, gt=0)
    client_order_id: str | None = Field(default=None, min_length=8, max_length=64)


class AlpacaOrderRead(APIModel):
    id: str
    client_order_id: str
    symbol: str
    # A notional (dollar-amount) order has qty null and a notional amount instead (#177).
    qty: Decimal | None = None
    notional: Decimal | None = None
    filled_qty: Decimal = Decimal("0")
    average_fill_price: Decimal | None = None
    side: str
    type: str
    time_in_force: str
    status: str
    submitted_at: str | None = None
    filled_at: str | None = None


class PortfolioHistoryPoint(APIModel):
    timestamp: datetime
    equity: Decimal
    profit_loss: Decimal | None = None
    profit_loss_pct: Decimal | None = None


class PortfolioHistoryRead(APIModel):
    """Alpaca's portfolio history for one dashboard range (#226), oldest point first."""

    range: str
    timeframe: str
    base_value: Decimal | None = None
    points: list[PortfolioHistoryPoint]


class OrderHistoryItem(AlpacaOrderRead):
    """An Alpaca order plus where it came from (#226). ``cycle_id`` is set for AGENT."""

    source: Literal["AGENT", "MANUAL", "EXTERNAL"]
    cycle_id: UUID | None = None
