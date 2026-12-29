import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { Plan, Portfolio, TaskCatalog, TaskRun } from '../api.ts'
import { App, PageBoundary, tabFromHash } from '../App.tsx'
import { planRows } from '../components/PlanCards.tsx'
import { ModelsPage } from './ModelsPage.tsx'
import { PaperPage } from './PaperPage.tsx'
import { QuestradePage } from './QuestradePage.tsx'
import { TasksPage, taskFromHash } from './TasksPage.tsx'

/** Answer each URL prefix with a body (or a `[status, detail]` failure). */
function mockApi(routes: Record<string, unknown>) {
  const calls: { url: string; init?: RequestInit }[] = []
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url, init })
    const key = Object.keys(routes).find((prefix) => url.startsWith(prefix))
    const body = key === undefined ? undefined : routes[`${init?.method ?? 'GET'} ${key}`] ?? routes[key]
    const headers = { 'Content-Type': 'application/json' } // as FastAPI sends
    if (Array.isArray(body) && body[0] === 'fail') {
      return new Response(JSON.stringify({ detail: body[2] }), {
        status: body[1] as number,
        headers,
      })
    }
    return new Response(JSON.stringify(body ?? null), {
      status: body === undefined ? 404 : 200,
      headers,
    })
  })
  vi.stubGlobal('fetch', fetchMock)
  return calls
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

const PLAN: Plan = {
  title: 'Questrade order plan · core (snapshot 2026-10-01) · 2026-10-26',
  strategy: 'core',
  snapshot_asof: '2026-10-01',
  today: '2026-10-26',
  generated_at: '2026-10-26T14:00:00+00:00',
  config: {},
  notes: ['the core snapshot is 50 days old'],
  accounts: [
    {
      account: 'TFSA ...282',
      kind: 'tfsa',
      equity_cad: 20000,
      available: { CAD: 4200 },
      holdings: 2,
      orders: [
        {
          side: 'Buy',
          symbol: 'XIC.TO',
          quantity: 40,
          limit_price: 40.95,
          currency: 'CAD',
          notional: 1638,
          good_until: '2026-11-02',
          note: 'new toward 50%',
        },
      ],
      notes: ['SPY: wants USD 5,000'],
      cash_left: { CAD: 2562 },
    },
  ],
}

describe('tabFromHash', () => {
  it('routes known tabs and falls back to the first', () => {
    expect(tabFromHash('#/paper')).toBe('paper')
    expect(tabFromHash('#/questrade')).toBe('questrade')
    expect(tabFromHash('#orders')).toBe('questrade') // a bookmark from before the rename
    expect(tabFromHash('#/nope')).toBe('models')
    expect(tabFromHash('')).toBe('models')
  })

  it('ignores the query a page reads for itself', () => {
    expect(tabFromHash('#/tasks?task=snapshot-monthly')).toBe('tasks')
  })
})

describe('taskFromHash', () => {
  it('reads the preselected task, if any', () => {
    expect(taskFromHash('#/tasks?task=snapshot-monthly')).toBe('snapshot-monthly')
    expect(taskFromHash('#/tasks')).toBeUndefined()
    expect(taskFromHash('#/tasks?other=1')).toBeUndefined()
  })
})

const TASKS: TaskCatalog = {
  tasks: [
    {
      id: 'health',
      group: 'Scheduler',
      label: 'Scheduler health',
      description: 'What each job last did.',
      params: [],
    },
    {
      id: 'snapshot-monthly',
      group: 'Snapshot',
      label: 'Snapshot: Run Monthly',
      description: 'Prices, then snapshot run --all.',
      params: [
        {
          name: 'scope',
          label: 'Scope',
          kind: 'choice',
          choices: ['--full', '--skip-ingest'],
          default: '--full',
          required: true,
          help: '',
        },
      ],
    },
  ],
  runs: [],
}

const RUN: TaskRun = {
  id: 1,
  task_id: 'snapshot-monthly',
  label: 'Snapshot: Run Monthly',
  command: 'python scripts/snapshot-monthly.py --skip-ingest',
  status: 'succeeded',
  exit_code: 0,
  started: '2026-11-30T12:00:00+00:00',
  finished: '2026-11-30T12:02:00+00:00',
  log: 'logs/ui-tasks/1.log',
}

describe('TasksPage', () => {
  it('preselects the task the hash names and posts its parameters as JSON', async () => {
    window.location.hash = '#/tasks?task=snapshot-monthly'
    const calls = mockApi({
      '/api/tasks/runs/1/log': { run: RUN, text: 'saved 3 forward snapshot(s)\n', offset: 28 },
      '/api/tasks/snapshot-monthly': null, // matched by prefix; only its POST is answered
      'POST /api/tasks/snapshot-monthly': RUN,
      '/api/tasks': TASKS,
    })
    render(<TasksPage />)
    const scope = await screen.findByLabelText('Scope')
    fireEvent.change(scope, { target: { value: '--skip-ingest' } })
    fireEvent.submit(screen.getByRole('button', { name: 'Run' }).closest('form')!)

    expect(await screen.findByText(/saved 3 forward snapshot/)).toBeTruthy()
    const post = calls.find((c) => c.init?.method === 'POST')!
    expect(post.url).toBe('/api/tasks/snapshot-monthly')
    expect(new Headers(post.init?.headers).get('Content-Type')).toBe('application/json')
    expect(JSON.parse(String(post.init?.body))).toEqual({ params: { scope: '--skip-ingest' } })
  })

  it('shows why a task was refused', async () => {
    window.location.hash = '#/tasks'
    mockApi({
      '/api/tasks/health': null,
      'POST /api/tasks/health': ['fail', 409, 'Scheduler health is still running (run 3)'],
      '/api/tasks': TASKS,
    })
    render(<TasksPage />)
    const button = await screen.findByRole('button', { name: 'Run' })
    fireEvent.submit(button.closest('form')!)
    expect(await screen.findByText('Scheduler health is still running (run 3)')).toBeTruthy()
  })

  it('lists recent runs and offers Stop only while one runs', async () => {
    window.location.hash = '#/tasks'
    const running: TaskRun = { ...RUN, status: 'running', exit_code: null, finished: null }
    mockApi({
      '/api/tasks/runs/1/log': { run: running, text: '', offset: 0 },
      '/api/tasks': { ...TASKS, runs: [running] },
    })
    render(<TasksPage />)
    expect(await screen.findByRole('button', { name: 'Stop' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'A task is running…' })).toBeTruthy()
    expect(screen.getByText(running.command)).toBeTruthy()
  })
})

const CORE = { name: 'core', warning: null }
const YARDSTICK = { name: 'equal_weight', warning: 'a yardstick, not a view' }

const account = (name: string, kind: string) => ({
  account: name,
  kind,
  access: 'free' as const,
  equity_cad: 20_000,
  day_change_cad: -50,
  open_pnl_cad: 1_400,
  cash: { USD: 1_000 },
  cash_cad: 1_400,
  income_monthly_cad: 50,
  position_count: 1,
  positions: [
    {
      symbol: 'MSFT',
      currency: 'USD',
      quantity: 10,
      price: 500,
      average_entry: 400,
      market_value: 5_000,
      value_cad: 7_000,
      weight: 0.35,
      open_pnl_cad: 1_400,
      open_pnl_pct: 0.25,
      day_pnl_cad: 28,
      dividend_yield: 0.84,
      annual_dividend_cad: 59,
    },
  ],
  open_orders: 0,
})

/** A portfolio read `ageMinutes` ago. */
function portfolio(ageMinutes = 0): Portfolio {
  return {
    generated_at: new Date(Date.now() - ageMinutes * 60_000).toISOString(),
    usdcad: 1.4,
    totals: {
      equity_cad: 40_000,
      cash_cad: 2_800,
      day_change_cad: -100,
      open_pnl_cad: 2_800,
      put_in_cad: 25_000,
      growth_cad: 15_000,
      growth_pct: 0.6,
      growth_monthly_cad: 250,
      growth_since: '2020-03-18',
      growth_checked: true,
    },
    accounts: [
      account('TFSA ...282', 'tfsa'),
      { ...account('RRSP ...111', 'rrsp'), access: 'taxed' },
    ],
    income: {
      months: [
        { month: '2026-11', dividends: 100, interest: 0, lending: 0, fees: 0, total: 100 },
      ],
      last_12_cad: 1_200,
      monthly_cad: 100,
      projected_dividends_cad: 600,
    },
    history: [{ day: '2026-12-29', equity_cad: 40_000, growth_cad: 0 }],
  }
}

describe('planRows', () => {
  it('lists cancels, sells, buys and standing orders, and no order already made', () => {
    const plan = PLAN.accounts[0]!
    const ticket = plan.orders[0]!
    const open = {
      side: 'Buy',
      symbol: 'NVDA',
      quantity: 1,
      limit_price: 90,
      currency: 'USD',
      good_until: null,
      reason: 'not in the strategy',
    }
    const rows = planRows({
      ...plan,
      orders: [
        { ...ticket, symbol: 'EFA', standing: true },
        ticket,
        { ...ticket, side: 'Sell', symbol: 'META' },
      ],
      open_orders: [
        { ...open, symbol: 'SPY', cancel: false },
        { ...open, cancel: true },
      ],
    })
    expect(rows.map((r) => `${r.action} ${r.symbol}`)).toEqual([
      'Cancel NVDA',
      'Sell META',
      'Buy XIC.TO',
      'Buy EFA',
    ])
  })
})

describe('QuestradePage', () => {
  it('shows every account in one format, planned or not', async () => {
    const calls = mockApi({
      '/api/portfolio': { portfolio: portfolio() },
      '/api/plan': { plan: PLAN, strategies: [CORE] },
    })
    render(<QuestradePage />)

    expect(await screen.findByText('CAD 40,000')).toBeTruthy()
    expect(await screen.findByText('Buy')).toBeTruthy()
    expect(screen.getAllByRole('heading', { name: 'Recommendations' })).toHaveLength(2)
    expect(screen.getByText(/Not in the last plan/)).toBeTruthy()
    expect(screen.getAllByText('MSFT')).toHaveLength(2)
    expect(screen.getByText(/lists no open order in any account/)).toBeTruthy()
    expect(calls.some((c) => c.init?.method === 'POST')).toBe(false) // fresh: not read again
  })

  it('totals growth and every account at the top', async () => {
    const read = portfolio()
    mockApi({
      '/api/portfolio': {
        portfolio: { ...read, totals: { ...read.totals, growth_checked: false } },
      },
      '/api/plan': { plan: null, strategies: [CORE] },
    })
    render(<QuestradePage />)
    expect(await screen.findByText('+CAD 15,000')).toBeTruthy()
    expect(screen.getByText('+60% on CAD 25,000 put in')).toBeTruthy()
    expect(screen.getByText('average since 2020-03')).toBeTruthy()
    const total = screen.getByRole('cell', { name: 'Total' }).closest('tr')!
    expect([...total.cells].map((c) => c.textContent)).toEqual([
      'Total',
      '40,000',
      '2,800',
      '-100',
      '2,800',
      '100',
    ])
    expect(screen.getByText(/total growth may be wrong/)).toBeTruthy()
  })

  it('reads the accounts again, once, when the saved figures are old', async () => {
    const calls = mockApi({
      '/api/portfolio': { portfolio: portfolio(24 * 60) },
      'POST /api/portfolio': ['fail', 400, 'Questrade refused the login'],
      '/api/plan': { plan: null, strategies: [CORE] },
    })
    render(<QuestradePage />)
    expect(await screen.findByText('Questrade refused the login')).toBeTruthy()
    expect(screen.getByText('CAD 40,000')).toBeTruthy() // the old figures stay up
    expect(calls.filter((c) => c.init?.method === 'POST')).toHaveLength(1)
  })

  it('works out the gap between the need and the income', async () => {
    mockApi({
      '/api/portfolio': { portfolio: portfolio() },
      '/api/plan': { plan: null, strategies: [CORE] },
    })
    render(<QuestradePage />)
    const need = await screen.findByLabelText('I need per month (CAD)')
    fireEvent.change(need, { target: { value: '800' } })
    expect(await screen.findByText(/leaves CAD 700 a month to find.*covers 2 month/)).toBeTruthy()
  })

  it('does not carry a yardstick over from the last plan', async () => {
    mockApi({
      '/api/portfolio': { portfolio: portfolio() },
      '/api/plan': { plan: { ...PLAN, strategy: 'equal_weight' }, strategies: [CORE, YARDSTICK] },
    })
    render(<QuestradePage />)
    const select = (await screen.findByLabelText('Strategy')) as HTMLSelectElement
    expect(select.value).toBe('core')
    fireEvent.change(select, { target: { value: 'equal_weight' } })
    expect(screen.getByText('a yardstick, not a view')).toBeTruthy()
  })

  it('shows the latest plan with its warnings, tickets and masked accounts', async () => {
    mockApi({
      '/api/portfolio': { portfolio: portfolio() },
      '/api/plan': { plan: PLAN, strategies: [CORE] },
    })
    render(<QuestradePage />)

    expect(await screen.findByText(/Last plan: core, from its 2026-10-01 book/)).toBeTruthy()
    expect(screen.getByText('the core snapshot is 50 days old')).toBeTruthy()
    expect(screen.getByText('XIC.TO')).toBeTruthy()
    expect(screen.getByRole('heading', { name: /TFSA \.\.\.282/ })).toBeTruthy()
    expect(screen.getByText(/Advisory only/)).toBeTruthy()
  })

  it('posts the options as JSON and shows the reason a plan failed', async () => {
    const calls = mockApi({
      '/api/portfolio': { portfolio: portfolio() },
      '/api/plan': { plan: null, strategies: [CORE, YARDSTICK] },
      'POST /api/plan': ['fail', 400, 'QUESTRADE_TOKEN is not set'],
    })
    render(<QuestradePage />)
    const button = await screen.findByRole('button', { name: 'Recommend orders' })
    // happy-dom does not turn a submit button's click into a form submission; a browser does.
    fireEvent.submit(button.closest('form')!)

    expect(await screen.findByText('QUESTRADE_TOKEN is not set')).toBeTruthy()
    const post = calls.find((c) => c.init?.method === 'POST')!
    expect(new Headers(post.init?.headers).get('Content-Type')).toBe('application/json')
    expect(JSON.parse(String(post.init?.body))).toMatchObject({
      strategy: 'core',
      max_new: 3,
      fx_hassle: 0.015,
    })
  })

  it('explains that a plan needs a forward snapshot first', async () => {
    mockApi({
      '/api/portfolio': { portfolio: portfolio() },
      '/api/plan': { plan: null, strategies: [] },
    })
    render(<QuestradePage />)
    expect(await screen.findByText(/No strategy has a forward snapshot yet/)).toBeTruthy()
    const link = screen.getByRole('link', { name: 'Snapshot: Run Monthly' })
    expect(link.getAttribute('href')).toBe('#/tasks?task=snapshot-monthly')
  })
})

describe('PaperPage', () => {
  it('says what to run when there are no snapshots or paper orders', async () => {
    mockApi({
      '/api/shadow': {
        books: [],
        performance: { asof: '2026-10-26', horizons: [], error: null },
      },
      '/api/paper': { orders: [] },
    })
    render(<PaperPage />)

    expect(await screen.findByText(/No forward snapshots yet/)).toBeTruthy()
    expect(await screen.findByText(/No IBKR paper orders recorded/)).toBeTruthy()
  })

  it('shows a strategy book and its scored outcomes', async () => {
    mockApi({
      '/api/shadow': {
        books: [
          {
            strategy: 'core',
            history: [
              { asof: '2026-09-01', model_version: 'v1', names: 2, invested: 1, turnover: null },
            ],
            latest: {
              asof: '2026-09-01',
              model_version: 'v1',
              bar_asof: '2026-08-29',
              holdings: [{ symbol: 'XIC', weight: 0.6 }],
            },
          },
        ],
        performance: {
          asof: '2026-10-26',
          error: null,
          horizons: [
            {
              months: 1,
              outcomes: [
                {
                  strategy: 'core',
                  asof: '2026-09-01',
                  horizon_end: '2026-10-01',
                  portfolio_return: 0.03,
                  cost_return: 0.001,
                  benchmark_return: 0.01,
                  excess: 0.019,
                },
              ],
            },
          ],
        },
      },
      '/api/paper': { orders: [] },
    })
    render(<PaperPage />)

    expect(await screen.findByText('XIC')).toBeTruthy()
    expect(screen.getByText('40.0%')).toBeTruthy() // the uninvested remainder, as cash
    expect(screen.getAllByText('+1.9%').length).toBeGreaterThan(0) // mean excess in the table
  })

  it('reports an unscoreable shadow instead of an empty chart', async () => {
    mockApi({
      '/api/shadow': {
        books: [
          {
            strategy: 'core',
            history: [],
            latest: { asof: '2026-09-01', model_version: 'v1', bar_asof: null, holdings: [] },
          },
        ],
        performance: { asof: '2026-10-26', horizons: [], error: 'XEQT daily bars are required' },
      },
      '/api/paper': { orders: [] },
    })
    render(<PaperPage />)
    expect(await screen.findByText('XEQT daily bars are required')).toBeTruthy()
  })
})

describe('PageBoundary', () => {
  function Throws({ message }: { message: string }): never {
    throw new Error(message)
  }

  it('turns a chunk lost to a rebuild into a reload prompt, not a blank page', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    render(
      <PageBoundary>
        <Throws message="Failed to fetch dynamically imported module: /assets/QuestradePage-x.js" />
      </PageBoundary>,
    )
    expect(screen.getByText('The UI was rebuilt since this tab opened.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Reload' })).toBeTruthy()
  })

  it('names any other failure', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    render(
      <PageBoundary>
        <Throws message="boom" />
      </PageBoundary>,
    )
    expect(screen.getByText('This page failed: boom')).toBeTruthy()
  })
})

describe('App', () => {
  it('renders the tab named by the hash', async () => {
    window.location.hash = '#/reports'
    mockApi({ '/api/reports': [] })
    render(<App />)
    expect(await screen.findByText(/No reports yet/)).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Reports' }).getAttribute('aria-current')).toBe('page')
    const lab = screen.getByRole('link', { name: 'Report: strategy lab' })
    expect(lab.getAttribute('href')).toBe('#/tasks?task=report-lab')
  })
})

describe('ModelsPage', () => {
  it('links an empty leaderboard and a missing model to the tasks that fill them', async () => {
    mockApi({ '/api/runs': [], '/api/model': null })
    render(<ModelsPage />)
    expect(await screen.findByText(/No backtest runs in the database yet/)).toBeTruthy()
    expect(await screen.findByText(/No trained model yet/)).toBeTruthy()
    const hrefs = screen.getAllByRole('link').map((a) => a.getAttribute('href'))
    expect(hrefs).toContain('#/tasks?task=backtest-run')
    expect(hrefs).toContain('#/tasks?task=backtest-oos')
    expect(hrefs).toContain('#/tasks?task=train-run')
  })
})
