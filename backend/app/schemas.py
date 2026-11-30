from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.core.constants import (
    APPROVAL_COMMENT_MAX_LENGTH,
    DEFAULT_STRATEGY_VERSION,
    DYNAMIC_STRATEGY_VERSION,
    MAX_WATCHLIST_SIZE,
    OLLAMA_KEEP_ALIVE_MINUTES_RANGE,
    OLLAMA_TIMEOUT_SECONDS_RANGE,
)
from app.db.enums import (
    ApprovalMode,
    ApprovalStatus,
    AuditActorType,
    BrokerOrderStatus,
    CycleStatus,
    CycleTrigger,
    DecisionAction,
    OrderSide,
    OrderType,
    PolicyDecisionType,
    PolicyOutcome,
    TimeInForce,
)
from app.market_data.alpaca_client import OHLCVBar

Money = Decimal

# A tradable ticker. Deliberately a validated string, not a fixed enum: the
# watchlist is per-agent (and slated to become user-editable, #141), so proposals
# must be able to name any symbol. Normalized to upper-case; the *real* allowlist
# is enforced at policy time by P-005 (`symbol in watchlist`), not by this type.
Ticker = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z][A-Za-z0-9.]{0,9}$"
    ),
]


class APIModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class AgentConfigRead(APIModel):
    id: UUID
    name: str
    strategy_version: str = DEFAULT_STRATEGY_VERSION
    custom_strategy_id: UUID | None = None
    cadence_minutes: int = 15
    target_allocation: Decimal = Decimal("0.05")
    max_symbol_allocation: Decimal = Decimal("0.10")
    cash_reserve: Decimal = Decimal("0.05")
    daily_loss_limit: Decimal = Decimal("0.02")
    approval_mode: ApprovalMode = ApprovalMode.REQUIRED
    enabled: bool = False


class StrategyRead(APIModel):
    """A registered strategy prompt that can be selected for an agent."""

    version: str
    revision: str
    name: str
    summary: str
    selectable_mode: str = "FIXED"
    custom_strategy_id: UUID | None = None


class CustomStrategyRead(APIModel):
    id: UUID
    name: str
    instructions: str
    version: int
    is_active: bool


class CustomStrategyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    instructions: str = Field(min_length=20, max_length=4000)


class CustomStrategyUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    instructions: str | None = Field(default=None, min_length=20, max_length=4000)


class StrategyUpdate(APIModel):
    """Request to select a registered strategy for an owned agent."""

    strategy_version: str = Field(
        default=DYNAMIC_STRATEGY_VERSION, min_length=1, max_length=30
    )
    custom_strategy_id: UUID | None = None


class ReplaySampleRequest(APIModel):
    """Historical decision point submitted to the offline replay endpoint."""

    symbols: list[Ticker] = Field(min_length=1, max_length=10)
    bars_per_symbol: dict[str, list[OHLCVBar]]
    account_info: dict[str, Any] | None = None
    positions: list[dict[str, Any]] | None = None
    open_orders: list[dict[str, Any]] | None = None
    market_open: bool | None = True
    next_prices: dict[str, float] | None = None

    @model_validator(mode="after")
    def validate_symbol_bars(self) -> "ReplaySampleRequest":
        missing = set(self.symbols) - set(self.bars_per_symbol)
        if missing:
            raise ValueError(f"bars_per_symbol is missing symbols: {sorted(missing)}")
        if any(not bars for bars in self.bars_per_symbol.values()):
            raise ValueError("bars_per_symbol entries must contain at least one bar")
        if any(len(bars) > 1000 for bars in self.bars_per_symbol.values()):
            raise ValueError("bars_per_symbol entries cannot contain more than 1000 bars")
        if self.next_prices and any(price <= 0 for price in self.next_prices.values()):
            raise ValueError("next_prices must contain positive prices")
        return self


class ReplayRequest(APIModel):
    """Request body for evaluating one strategy against historical samples."""

    strategy_version: str = Field(default=DEFAULT_STRATEGY_VERSION, min_length=1, max_length=30)
    samples: list[ReplaySampleRequest] = Field(min_length=1, max_length=100)


class ReplayMetricsRead(APIModel):
    """Aggregated metrics returned by the offline replay endpoint."""

    strategy_version: str
    samples: int
    valid_decisions: int
    invalid_decisions: int
    action_counts: dict[str, int]
    average_input_tokens: float
    average_latency_ms: float
    cumulative_return_pct: float
    buy_and_hold_return_pct: float


class AgentConfigDetailRead(AgentConfigRead):
    """GET/PATCH /agent/config response (#141): the agent config plus its watchlist.

    A subclass rather than new AgentConfigRead fields, because AgentConfigRead is
    embedded in PolicyInput. Allocation/risk limits and cadence are display-only here.
    """

    watchlist: list[str]
    # #203: the EFFECTIVE Ollama request timeout and model keep-alive for this agent (its
    # override, else the server default), plus the server defaults for the form's hints.
    llm_timeout_seconds: int
    llm_keep_alive_minutes: int
    llm_timeout_default_seconds: int
    llm_keep_alive_default_minutes: int


class AgentConfigUpdate(BaseModel):
    """PATCH /agent/config body (#141). Only the watchlist, approval mode and the Ollama
    timeout / keep-alive overrides (#203; -1 keep-alive = keep loaded) are editable.

    extra="forbid" makes any other field (cadence_minutes, risk limits, enabled,
    strategy/model) a 422 instead of being silently ignored. Each symbol is a Ticker
    (trimmed, upper-cased, pattern-checked); the binding allowlist stays P-005.
    """

    model_config = ConfigDict(extra="forbid")

    watchlist: (
        Annotated[list[Ticker], Field(min_length=1, max_length=MAX_WATCHLIST_SIZE)] | None
    ) = None
    approval_mode: ApprovalMode | None = None
    llm_timeout_seconds: (
        Annotated[
            int,
            Field(
                ge=OLLAMA_TIMEOUT_SECONDS_RANGE[0], le=OLLAMA_TIMEOUT_SECONDS_RANGE[1]
            ),
        ]
        | None
    ) = None
    llm_keep_alive_minutes: (
        Annotated[
            int,
            Field(
                ge=OLLAMA_KEEP_ALIVE_MINUTES_RANGE[0],
                le=OLLAMA_KEEP_ALIVE_MINUTES_RANGE[1],
            ),
        ]
        | None
    ) = None

    @field_validator("watchlist", mode="before")
    @classmethod
    def _normalize_and_dedupe_watchlist(cls, value: Any) -> Any:
        # Trim, upper-case and de-dupe (first occurrence kept) BEFORE the Ticker pattern
        # and the size limit run, so the limit counts distinct symbols: 20 tickers plus
        # a repeated "aapl" is 20 symbols, not 21. Anything that is not a list of strings
        # passes through unchanged for the normal validation errors.
        if not isinstance(value, list):
            return value
        normalized = [item.strip().upper() if isinstance(item, str) else item for item in value]
        deduped: list[Any] = []
        for item in normalized:
            if not (isinstance(item, str) and item in deduped):
                deduped.append(item)
        return deduped

    @model_validator(mode="after")
    def _at_least_one_field_and_no_nulls(self) -> "AgentConfigUpdate":
        if not self.model_fields_set:
            raise ValueError(
                "Provide at least one of: watchlist, approval_mode, llm_timeout_seconds, "
                "llm_keep_alive_minutes"
            )
        for name in sorted(self.model_fields_set):
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class DecisionProposal(APIModel):
    symbol: Ticker
    action: DecisionAction
    quantity: int = Field(default=0, ge=0)
    reasoning: str

    @model_validator(mode="after")
    def check_quantity_for_action(self) -> "DecisionProposal":
        if self.action != DecisionAction.HOLD and self.quantity <= 0:
            raise ValueError("quantity must be a positive integer for BUY/SELL")
        return self


class MarketSnapshot(APIModel):
    symbol: Ticker
    current_price: Decimal = Field(gt=0)
    rsi_14: Decimal | None = None
    sma_20: Decimal | None = None


class PolicyInput(APIModel):
    agent: AgentConfigRead
    proposal: DecisionProposal
    market: MarketSnapshot
    kill_switch_enabled: bool
    orders_today: int = Field(ge=0)


class PolicyEvaluation(APIModel):
    policy_id: str = Field(pattern=r"^P-\d{3}$")
    policy_name: str
    outcome: PolicyOutcome
    reason: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class PolicyDecision(APIModel):
    decision: PolicyDecisionType
    policy_version: str
    evaluated_at: datetime
    evaluations: list[PolicyEvaluation] = Field(min_length=1)
    final_quantity: int | None = Field(default=None, gt=0)
    policy_token: str | None = None

    @model_validator(mode="after")
    def decision_is_consistent(self):
        failed = any(item.outcome == PolicyOutcome.FAIL for item in self.evaluations)
        if self.decision == PolicyDecisionType.ALLOW and failed:
            raise ValueError("ALLOW cannot contain a failed policy")
        if self.decision == PolicyDecisionType.DENY and not failed:
            raise ValueError("DENY requires at least one failed policy")
        if self.decision != PolicyDecisionType.DENY and not self.policy_token:
            raise ValueError("Allowed/resized decision requires policy_token")
        return self


class ApprovalRequest(APIModel):
    cycle_id: UUID
    proposal_hash: str = Field(min_length=32, max_length=128)
    expires_at: datetime


class ApprovalAction(APIModel):
    comment: str | None = Field(default=None, max_length=APPROVAL_COMMENT_MAX_LENGTH)


class ApprovalRead(APIModel):
    id: UUID
    cycle_id: UUID
    status: ApprovalStatus
    requested_at: datetime
    expires_at: datetime
    acted_at: datetime | None = None
    actor_id: UUID | None = None
    comment: str | None = None
    policy_version: str | None = None
    policy_result_json: dict[str, Any] | None = None


class PendingApprovalRead(APIModel):
    approval: ApprovalRead
    proposal: DecisionProposal


class ApprovedOrder(APIModel):
    decision_id: UUID
    policy_token: str
    # When the policies were evaluated: part of the signed token, so the gateway can
    # verify the token against this exact order and refuse a stale one (#123).
    evaluated_at: AwareDatetime
    client_order_id: str = Field(min_length=8, max_length=64)
    symbol: Ticker
    side: OrderSide
    quantity: int = Field(gt=0)
    order_type: OrderType
    limit_price: Money | None = Field(default=None, gt=0)
    time_in_force: TimeInForce = TimeInForce.DAY

    @model_validator(mode="after")
    def price_matches_type(self):
        if self.order_type == OrderType.LIMIT and self.limit_price is None:
            raise ValueError("LIMIT requires limit_price")
        if self.order_type == OrderType.MARKET and self.limit_price is not None:
            raise ValueError("MARKET cannot include limit_price")
        return self


class BrokerOrderRead(APIModel):
    id: UUID
    decision_id: UUID
    broker_order_id: str | None = None
    client_order_id: str
    status: BrokerOrderStatus
    symbol: Ticker
    side: OrderSide
    requested_quantity: int
    filled_quantity: int = Field(ge=0)
    average_fill_price: Money | None = None
    submitted_at: datetime | None = None
    updated_at: datetime


class CycleRead(APIModel):
    id: UUID
    agent_id: UUID
    trigger: CycleTrigger
    status: CycleStatus
    started_at: datetime
    completed_at: datetime | None = None
    failure_code: str | None = None
    failure_message: str | None = None
    snapshot_json: dict[str, Any] | None = None
    prompt_version: str
    prompt_revision: str
    prompt_text: str | None = None
    llm_raw_response: str | None = None
    proposal_json: dict[str, Any] | None = None
    policy_decision: PolicyDecisionType | None = None
    policy_result_json: dict[str, Any] | None = None
    correlation_id: UUID | None = None
    approval: ApprovalRead | None = None


class CycleTokenUsageRead(APIModel):
    """Context-window usage captured for one completed reasoning cycle."""

    cycle_id: UUID
    estimated_input_tokens: int = Field(ge=0)
    model_window_tokens: int = Field(ge=0)
    remaining_context_tokens: int = Field(ge=0)
    context_over_limit: bool
    context_truncated: bool
    context_chars: int = Field(ge=0)
    system_prompt_chars: int = Field(ge=0)
    symbols: int = Field(ge=0)
    bars_used: int = Field(ge=0)
    account_data_status: str


class CycleListRead(APIModel):
    """Paginated envelope for a user's agent cycles (Story: GET /agent/cycles, #119)."""

    items: list[CycleRead] = Field(default_factory=list)
    total: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    offset: int = Field(ge=0)
    next_offset: int | None = Field(default=None, ge=0)


class ScheduleStartRequest(APIModel):
    agent_id: UUID
    interval_minutes: int = Field(ge=1, le=1440)


class KillSwitchUpdate(APIModel):
    enabled: bool
    # Required to turn the switch ON (Story #72); optional note when turning it off.
    reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _reason_required_to_activate(self) -> "KillSwitchUpdate":
        cleaned = (self.reason or "").strip()
        if self.enabled and not cleaned:
            raise ValueError("A reason is required to activate the kill switch")
        self.reason = cleaned or None
        return self


class KillSwitchRead(APIModel):
    enabled: bool
    enforced_by_environment: bool
    updated_at: datetime | None = None
    updated_by: UUID | None = None
    # Why it was last turned on (only meaningful while it is on).
    reason: str | None = None


class KillSwitchEventRead(APIModel):
    id: UUID
    occurred_at: datetime
    actor_id: UUID | None = None
    previous_enabled: bool
    new_enabled: bool
    outcome: str
    reason: str | None = None
    # GLOBAL (admin, affects everyone) or USER (a user pausing only their own scheduler).
    scope: str
    # The user affected by a USER-scope event; None for GLOBAL.
    target_user_id: UUID | None = None
    # Denormalized for the audit UI (#169), so it never has to resolve a UUID itself.
    # None if the acting/affected user has since been deleted.
    actor_email: str | None = None
    target_user_email: str | None = None


class SchedulerTickStatus(APIModel):
    status: str
    reason: str | None = None
    started_at: datetime
    completed_at: datetime
    enabled_agents: int = Field(ge=0)
    attempted_agents: int = Field(ge=0)
    successful_agents: int = Field(ge=0)
    failed_agents: int = Field(ge=0)
    overlapping_agents: int = Field(ge=0)


class SchedulerTickLog(APIModel):
    schedule_id: UUID | None = None
    tick: SchedulerTickStatus


class SchedulerLogsRead(APIModel):
    logs: list[SchedulerTickLog] = Field(default_factory=list)


class ScheduledOrderStatus(APIModel):
    id: UUID
    status: BrokerOrderStatus
    symbol: str
    side: OrderSide
    requested_quantity: int
    filled_quantity: int
    average_fill_price: Money | None = None


class ScheduledCycleStatus(APIModel):
    cycle_id: UUID
    agent_id: UUID
    status: CycleStatus
    started_at: datetime
    completed_at: datetime | None = None
    proposal: dict[str, Any] | None = None
    execution_status: str
    approval: ApprovalRead | None = None
    orders: list[ScheduledOrderStatus] = Field(default_factory=list)


class AgentScheduleRead(APIModel):
    id: UUID
    agent_id: UUID
    interval_minutes: int
    enabled: bool
    next_run_time: datetime | None = None
    last_tick: SchedulerTickStatus | None = None


class ScheduleStartRead(APIModel):
    schedule: AgentScheduleRead
    status_url: str


class SchedulerStatusRead(APIModel):
    enabled: bool
    running: bool
    interval_minutes: int
    next_run_time: datetime | None = None
    last_tick: SchedulerTickStatus | None = None
    schedules: list[AgentScheduleRead] = Field(default_factory=list)
    recent_cycles: list[ScheduledCycleStatus] = Field(default_factory=list)
    trade_execution_note: str


class AuditEventRead(APIModel):
    id: UUID
    occurred_at: datetime
    actor_type: AuditActorType
    actor_id: UUID | None = None
    event_type: str
    entity_type: str
    entity_id: UUID | None = None
    correlation_id: UUID
    details: dict[str, Any] = Field(default_factory=dict)


class APIErrorDetail(APIModel):
    field: str | None = None
    policy_id: str | None = None
    reason: str


class APIError(APIModel):
    code: str
    message: str
    correlation_id: UUID
    details: list[APIErrorDetail] = Field(default_factory=list)