/**
 * The JSON the FastAPI app (src/ibkr_trader/web/) serves, typed. Shapes mirror
 * `web/views.py`; a field added there is added here.
 */

export interface RunRow {
  run_id: number
  strategy: string
  account: string
  window: string
  created_at: string
  model_version: string | null
  universe_n: number | null
  benchmark: string | null
  has_curve: boolean
  total_return: number | null
  benchmark_total_return: number | null
  excess_return: number | null
  cagr: number | null
  sharpe: number | null
  sortino: number | null
  max_drawdown: number | null
  calmar: number | null
  n_trades: number | null
  trades_per_year: number | null
  costs_cad: number | null
  tax_cad: number | null
  end_value_cad: number | null
}

/** `[date, growth of 100, drawdown fraction <= 0]` per point. */
export type CurvePoint = [string, number, number]

export interface Curve {
  run_id: number
  label: string
  kind: 'strategy' | 'benchmark'
  points: CurvePoint[]
}

export interface Fold {
  fold: number | string
  train: [string, string] | null
  test: [string, string] | null
  ic: Record<string, number | null>
}

export interface TrainedModel {
  model: string | null
  version: string | null
  created_at: string | null
  feature_set_version: string | null
  label: string | null
  dataset: {
    rows: number | null
    dates: number | null
    span: [string, string] | null
    symbols: number | null
    survivorship: string
  }
  scheme: string | null
  purge_months: number | null
  folds: Fold[]
  overall_ic: Record<string, { mean: number | null; std: number | null }>
}

export interface Holding {
  symbol: string
  weight: number
}

export interface ShadowBook {
  strategy: string
  history: {
    asof: string
    model_version: string
    names: number
    invested: number
    turnover: number | null
  }[]
  latest: {
    asof: string
    model_version: string
    bar_asof: string | null
    holdings: Holding[]
  }
}

export interface Outcome {
  strategy: string
  asof: string
  horizon_end: string
  portfolio_return: number
  cost_return: number
  benchmark_return: number
  excess: number
}

export interface Shadow {
  books: ShadowBook[]
  performance: {
    asof: string
    horizons: { months: number; outcomes: Outcome[] }[]
    error: string | null
  }
}

export interface PaperOrder {
  id: number
  environment: string
  symbol: string
  side: string
  quantity: number
  order_type: string
  limit_price: number | null
  status: string
  placed_at: string | null
  avg_fill_price: number | null
  filled_quantity: number | null
  fills: number
  commission: number | null
}

export interface Ticket {
  side: string
  symbol: string
  quantity: number
  limit_price: number
  currency: string
  notional: number
  good_until: string
  note: string
  /** Waits far from the market; absent from plans saved before it existed. */
  standing?: boolean
}

/** An order already working at Questrade, and what the plan would do with it. */
export interface OpenOrder {
  side: string
  symbol: string
  quantity: number
  limit_price: number | null
  currency: string
  good_until: string | null
  cancel: boolean
  reason: string
}

/** `free`: untaxed withdrawal; `taxed`: withdrawal is income; `locked`: until retirement. */
export type Access = 'free' | 'taxed' | 'locked'

export interface Position {
  symbol: string
  currency: string
  quantity: number
  price: number
  average_entry: number
  market_value: number
  value_cad: number
  weight: number | null
  open_pnl_cad: number
  open_pnl_pct: number | null
  day_pnl_cad: number
  dividend_yield: number
  annual_dividend_cad: number
}

export interface PortfolioAccount {
  account: string
  kind: string
  access: Access
  equity_cad: number
  day_change_cad: number | null
  open_pnl_cad: number
  cash: Record<string, number>
  cash_cad: number
  income_monthly_cad: number
  position_count: number
  positions: Position[]
  open_orders: number
}

export interface IncomeMonth {
  month: string
  dividends: number
  interest: number
  lending: number
  fees: number
  total: number
}

/** Shape mirrors `advisory/portfolio.py`'s `build_portfolio`. */
export interface Portfolio {
  generated_at: string
  usdcad: number | null
  totals: {
    equity_cad: number
    cash_cad: number
    day_change_cad: number
    open_pnl_cad: number
    /** Deposits less withdrawals since the first statement line. */
    put_in_cad: number
    /** Worth now beyond `put_in_cad`: profits, dividends and sold positions included. */
    growth_cad: number
    growth_pct: number | null
    growth_monthly_cad: number | null
    growth_since: string | null
    /** False when the statement lines do not add up to the cash in the accounts. */
    growth_checked: boolean
  }
  accounts: PortfolioAccount[]
  income: {
    months: IncomeMonth[]
    last_12_cad: number
    monthly_cad: number
    projected_dividends_cad: number
  }
  history: { day: string; equity_cad: number; growth_cad: number }[]
}

export interface StrategyChoice {
  name: string
  warning: string | null
}

export interface AccountPlan {
  account: string
  kind: string
  equity_cad: number
  available: Record<string, number>
  holdings: number
  orders: Ticket[]
  open_orders?: OpenOrder[]
  notes: string[]
  cash_left: Record<string, number>
}

export interface Plan {
  title: string
  strategy: string
  snapshot_asof: string
  today: string
  generated_at: string
  config: Record<string, unknown>
  notes: string[]
  accounts: AccountPlan[]
}

export interface PlanOptions {
  strategy: string
  min_order: number
  max_position: number
  max_new: number
  exits: boolean
  /** The owner's own price on one currency conversion, as a fraction. */
  fx_hassle: number
}

export interface ReportFile {
  path: string
  modified: string
}

/** Shapes mirror `web/tasks.py` (`TaskSpec.to_json`, `TaskRun.to_json`). */
export interface TaskParam {
  name: string
  label: string
  kind: 'choice' | 'text' | 'date'
  choices: string[]
  default: string
  required: boolean
  help: string
}

export interface TaskSpec {
  id: string
  group: string
  label: string
  description: string
  params: TaskParam[]
}

export type RunStatus = 'running' | 'succeeded' | 'failed' | 'cancelled'

export interface TaskRun {
  id: number
  task_id: string
  label: string
  command: string
  status: RunStatus
  exit_code: number | null
  started: string
  finished: string | null
  log: string
}

export interface TaskCatalog {
  tasks: TaskSpec[]
  runs: TaskRun[]
}

export interface TaskLog {
  run: TaskRun
  text: string
  offset: number
}

/** Fetch JSON, turning a non-2xx answer into an Error carrying the server's `detail`. */
export async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init)
  if (!response.ok) {
    // The app's errors are JSON with a `detail`; anything else (a proxy's HTML page)
    // is reported by its status line.
    const json = response.headers.get('content-type')?.includes('application/json')
    const body = json ? ((await response.json()) as { detail?: unknown }) : undefined
    throw new Error(
      typeof body?.detail === 'string' ? body.detail : `${response.status} ${response.statusText}`,
    )
  }
  return (await response.json()) as T
}

const JSON_POST = { method: 'POST', headers: { 'Content-Type': 'application/json' } }

export function startTask(taskId: string, params: Record<string, string>): Promise<TaskRun> {
  return fetchJson(`/api/tasks/${encodeURIComponent(taskId)}`, {
    ...JSON_POST,
    body: JSON.stringify({ params }),
  })
}

export function cancelTask(runId: number): Promise<TaskRun> {
  return fetchJson(`/api/tasks/runs/${runId}/cancel`, { ...JSON_POST, body: '{}' })
}

export function refreshPortfolio(): Promise<{ portfolio: Portfolio }> {
  return fetchJson('/api/portfolio', { ...JSON_POST, body: '{}' })
}

export function postPlan(options: PlanOptions): Promise<{ plan: Plan }> {
  return fetchJson('/api/plan', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(options),
  })
}
