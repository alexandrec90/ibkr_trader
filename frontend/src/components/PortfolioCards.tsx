import { useState } from 'react'

import type { Access, Portfolio, Position } from '../api.ts'
import { budget } from '../budget.ts'
import { money, num, pct, signClass, signedMoney } from '../format.ts'
import { IncomeChart } from './IncomeChart.tsx'
import { LineSeriesChart } from './LineSeriesChart.tsx'

function Stat({
  label,
  value,
  sign,
  hint,
}: {
  label: string
  value: string
  /** Colors the value green or red by this number's sign. */
  sign?: number | null
  hint?: string
}) {
  return (
    <div className="stat">
      <div className="label">{label}</div>
      <div className={`value ${signClass(sign)}`}>{value}</div>
      {hint && <div className="label">{hint}</div>}
    </div>
  )
}

export function Totals({ portfolio }: { portfolio: Portfolio }) {
  const { totals, income } = portfolio
  return (
    <div className="stats">
      <Stat
        label="Total growth"
        value={signedMoney(totals.growth_cad)}
        sign={totals.growth_cad}
        hint={`${pct(totals.growth_pct, 0, true)} on ${money(totals.put_in_cad)} put in`}
      />
      <Stat
        label="Growth per month"
        value={signedMoney(totals.growth_monthly_cad)}
        sign={totals.growth_monthly_cad}
        hint={`average since ${totals.growth_since?.slice(0, 7) ?? 'the start'}`}
      />
      <Stat label="Everything" value={money(totals.equity_cad)} hint="all accounts, in CAD" />
      <Stat label="Cash" value={money(totals.cash_cad)} hint="not invested" />
      <Stat label="Today" value={signedMoney(totals.day_change_cad)} sign={totals.day_change_cad} />
      <Stat
        label="Profit since bought"
        value={signedMoney(totals.open_pnl_cad)}
        sign={totals.open_pnl_cad}
        hint="positions still held"
      />
      <Stat
        label="Income per month"
        value={money(income.monthly_cad)}
        hint="paid, average of the last 12"
      />
    </div>
  )
}

/** Every account side by side, the last row adding them up. */
export function AccountTotals({ portfolio }: { portfolio: Portfolio }) {
  const { totals, accounts, income } = portfolio
  const rows = [
    ...accounts.map((a) => ({ ...a, income_cad: a.income_monthly_cad, total: false })),
    { ...totals, account: 'Total', income_cad: income.monthly_cad, total: true },
  ]
  return (
    <>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>In CAD</th>
              <th className="num">Worth</th>
              <th className="num">Cash</th>
              <th className="num">Today</th>
              <th className="num">Profit since bought</th>
              <th className="num">Income per month</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.account} className={row.total ? 'total' : undefined}>
                <td>{row.account}</td>
                <td className="num">{num(row.equity_cad, 0)}</td>
                <td className="num">{num(row.cash_cad, 0)}</td>
                <td className={`num ${signClass(row.day_change_cad)}`}>
                  {num(row.day_change_cad, 0)}
                </td>
                <td className={`num ${signClass(row.open_pnl_cad)}`}>{num(row.open_pnl_cad, 0)}</td>
                <td className="num">{num(row.income_cad, 0)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="sub">
        Total growth is what the accounts are worth beyond all the money you put in, so it also
        counts dividends and positions you sold. It already includes the income: do not add the
        two. An average month hides big swings, and most of it is only yours once you sell.
      </p>
      {!totals.growth_checked && (
        <p className="note">
          Questrade&apos;s statement lines do not add up to the cash in your accounts, so a
          deposit may be missing and total growth may be wrong.
        </p>
      )}
    </>
  )
}

const ACCESS_LABEL: Record<Access, string> = {
  free: 'No tax on withdrawing (a sale in Margin can owe capital gains)',
  taxed: 'Withdrawals taxed as income',
  locked: 'Locked in until retirement',
}

const NEED_KEY = 'ibkr-trader.monthly-need'

/** The monthly need stays in this browser: it is nobody else's business. */
function storedNeed(): number {
  try {
    return Number(localStorage.getItem(NEED_KEY)) || 0
  } catch (error) {
    if (error instanceof DOMException) return 0 // storage blocked by the browser
    throw error
  }
}

function storeNeed(need: number) {
  try {
    localStorage.setItem(NEED_KEY, String(need))
  } catch (error) {
    if (!(error instanceof DOMException)) throw error
  }
}

export function BudgetCard({ portfolio }: { portfolio: Portfolio }) {
  const [need, setNeed] = useState(storedNeed)
  const [ratePct, setRatePct] = useState(4)
  const result = budget(portfolio, { need, rate: ratePct / 100 })
  return (
    <section className="card">
      <h2>Living on it</h2>
      <form className="plan" onSubmit={(e) => e.preventDefault()}>
        <label>
          I need per month (CAD)
          <input
            type="number"
            min={0}
            step={100}
            value={need}
            onChange={(e) => {
              setNeed(Number(e.target.value))
              storeNeed(Number(e.target.value))
            }}
          />
        </label>
        <label>
          Withdraw per year (%)
          <input
            type="number"
            min={0}
            max={100}
            step={0.5}
            value={ratePct}
            onChange={(e) => setRatePct(Number(e.target.value))}
          />
        </label>
      </form>
      <p>
        Your accounts paid <strong>{money(result.income)}</strong> a month over the last 12 full
        months, and today&apos;s dividend yields come to{' '}
        <strong>{money(portfolio.income.projected_dividends_cad / 12)}</strong> a month.
        {need > 0 &&
          (result.runway === null
            ? ' That income covers your need.'
            : ` That leaves ${money(result.gap)} a month to find: the cash you can take out ` +
              `without tax covers ${num(result.runway, 0)} month(s) of it, with nothing sold.`)}
      </p>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Getting it out</th>
              <th>Accounts</th>
              <th className="num">Worth</th>
              <th className="num">Of which cash</th>
              <th className="num">{ratePct}% a year, per month</th>
            </tr>
          </thead>
          <tbody>
            {result.rows.map((row) => (
              <tr key={row.access}>
                <td>{ACCESS_LABEL[row.access]}</td>
                <td>{row.accounts.join(', ')}</td>
                <td className="num">{money(row.equity)}</td>
                <td className="num">{money(row.cash)}</td>
                <td className="num">{money(row.monthly)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="sub">
        Before tax. The 4% to start from is a rule of thumb for 30 years of a diversified
        portfolio; one concentrated in a few stocks can fall much further. Dividends are part of
        a withdrawal, not on top of it.
      </p>
    </section>
  )
}

export function GrowthCards({ portfolio }: { portfolio: Portfolio }) {
  const { history, income } = portfolio
  const first = history[0]
  return (
    <div className="grid-2">
      <section className="card">
        <h2>Income paid each month</h2>
        <p className="sub">
          Dividends, interest and securities lending, in CAD. The last month is not over.
        </p>
        <IncomeChart months={income.months} />
      </section>
      <section className="card">
        <h2>Growth</h2>
        {first && history.length > 1 ? (
          <>
            <p className="sub">
              Total growth in CAD, a point for each day the page was opened since {first.day}.
            </p>
            <LineSeriesChart
              rows={history.map((p) => ({ date: p.day, growth: p.growth_cad }))}
              series={[{ key: 'growth', label: 'Total growth', color: 'var(--series-1)' }]}
              format={(value) => num(value, 0)}
              height={220}
            />
          </>
        ) : (
          <p className="empty">
            The total so far is at the top. Questrade keeps no history of what an account was
            worth, so this line starts today and adds a point each day the page is opened.
          </p>
        )}
      </section>
    </div>
  )
}

export function Positions({ positions }: { positions: Position[] }) {
  if (!positions.length) return <p className="sub">No positions.</p>
  return (
    <details>
      <summary>{positions.length} position(s)</summary>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th className="num">Qty</th>
              <th className="num">Paid</th>
              <th className="num">Price</th>
              <th className="num">Value (CAD)</th>
              <th className="num">Share</th>
              <th className="num">Profit (CAD)</th>
              <th className="num">Profit</th>
              <th className="num">Today (CAD)</th>
              <th className="num">Dividends / yr (CAD)</th>
            </tr>
          </thead>
          <tbody>
            {positions.map((p) => (
              <tr key={p.symbol}>
                <td>{p.symbol}</td>
                <td className="num">{num(p.quantity, 0)}</td>
                <td className="num">
                  {p.currency} {num(p.average_entry, 2)}
                </td>
                <td className="num">
                  {p.currency} {num(p.price, 2)}
                </td>
                <td className="num">{num(p.value_cad, 0)}</td>
                <td className="num">{pct(p.weight)}</td>
                <td className={`num ${signClass(p.open_pnl_cad)}`}>{num(p.open_pnl_cad, 0)}</td>
                <td className={`num ${signClass(p.open_pnl_pct)}`}>
                  {pct(p.open_pnl_pct, 1, true)}
                </td>
                <td className={`num ${signClass(p.day_pnl_cad)}`}>{num(p.day_pnl_cad, 0)}</td>
                <td className="num">{num(p.annual_dividend_cad, 0)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  )
}
