/**
 * Broker API seam — typed wrappers over the read-only `/api/v1/broker/*` endpoints.
 * The shared api client attaches the Bearer token and handles 401 globally; these
 * read the user's connected Alpaca paper account. Decimal fields arrive as strings.
 */
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";

export interface AlpacaAccount {
  id: string;
  status: string;
  currency: string;
  cash: string;
  portfolio_value: string;
  buying_power: string;
  equity: string;
  long_market_value: string;
  short_market_value: string;
  initial_margin: string;
  maintenance_margin: string;
  daytrading_buying_power: string;
  regt_buying_power: string;
  last_equity: string;
  is_paper: boolean;
}

export interface AlpacaPosition {
  symbol: string;
  qty: string;
  side: string;
  market_value: string;
  cost_basis: string;
  unrealized_pl: string;
  unrealized_plpc: string;
  current_price: string;
  avg_entry_price: string;
}

export interface AlpacaOrder {
  id: string;
  client_order_id: string;
  symbol: string;
  /** Null for a notional (dollar-amount) order, which has `notional` instead (#177). */
  qty: string | null;
  notional: string | null;
  filled_qty: string;
  average_fill_price: string | null;
  side: string;
  type: string;
  time_in_force: string;
  status: string;
  submitted_at: string | null;
  filled_at: string | null;
}

export type OrderStatusFilter = "open" | "closed" | "all";

// --- Dashboard reads (#226): read-only, from Alpaca's own records ---

/** The dashboard's chart ranges; the backend maps each to an Alpaca period/timeframe. */
export type PortfolioRange = "1D" | "1W" | "1M" | "3M" | "1Y";

export interface PortfolioHistoryPoint {
  /** ISO 8601, UTC. */
  timestamp: string;
  equity: string;
  profit_loss: string | null;
  profit_loss_pct: string | null;
}

export interface PortfolioHistory {
  range: PortfolioRange;
  timeframe: string;
  /** Equity at the start of the range (the previous close for 1D), when Alpaca has it. */
  base_value: string | null;
  /** Oldest first; empty for a new account. */
  points: PortfolioHistoryPoint[];
}

/** AGENT: placed by one of the user's agent cycles; MANUAL: the manual order ticket. */
export type OrderSource = "AGENT" | "MANUAL" | "EXTERNAL";

export interface OrderHistoryItem extends AlpacaOrder {
  source: OrderSource;
  /** The agent cycle that placed it (AGENT only). */
  cycle_id: string | null;
}

// --- Manual order submission (#143) ---
// NOTE: POST /api/v1/broker/orders is the MANUAL OVERRIDE path. It only checks the
// global kill switch and BYPASSES the risk guardrails (P-001…P-012) that the agent
// path enforces. The enums are UPPERCASE; lowercase values return 422.
export type OrderSide = "BUY" | "SELL";
export type OrderType = "MARKET" | "LIMIT";
export type TimeInForce = "DAY";

export interface OrderCreate {
  symbol: string;
  qty: number; // integer > 0
  side: OrderSide;
  type?: OrderType;
  time_in_force?: TimeInForce;
  limit_price?: number | string | null;
  client_order_id?: string | null;
}

/** Submit a manual paper order (bypasses the agent's risk policies). */
export function createOrder(order: OrderCreate): Promise<AlpacaOrder> {
  return api.post<AlpacaOrder>("/api/v1/broker/orders", order);
}

export function getAccount(): Promise<AlpacaAccount> {
  return api.get<AlpacaAccount>("/api/v1/broker/account");
}

export function getPositions(): Promise<AlpacaPosition[]> {
  return api.get<AlpacaPosition[]>("/api/v1/broker/positions");
}

export function getOrders(status: OrderStatusFilter = "open"): Promise<AlpacaOrder[]> {
  return api.get<AlpacaOrder[]>(`/api/v1/broker/orders?status=${status}`);
}

/** The account's equity over one range (Alpaca portfolio history). */
export function getPortfolioHistory(range: PortfolioRange): Promise<PortfolioHistory> {
  return api.get<PortfolioHistory>(`/api/v1/broker/portfolio/history?range=${range}`);
}

/** Every order of the account, newest first, each with its source. */
export function getOrderHistory(): Promise<OrderHistoryItem[]> {
  return api.get<OrderHistoryItem[]>("/api/v1/broker/orders/history");
}

/**
 * True when an error means "this user has no usable Alpaca account connected"
 * (so the UI should prompt them to connect in Settings rather than show an error).
 * The backend returns 503 when no account is connected and 400 when stored
 * credentials cannot be decrypted; both carry a "connect/reconnect" detail.
 */
export function isAccountNotConnected(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  if (error.status === 404 || error.status === 503) return true;
  const detail = (error.body as { detail?: unknown } | null)?.detail;
  return typeof detail === "string" && /connect|not connected|reconnect|decrypt/i.test(detail);
}
