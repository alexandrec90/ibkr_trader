import { type FormEvent, useState } from 'react'

import {
  type AccountPlan,
  type Plan,
  type PlanOptions,
  postPlan,
  type StrategyChoice,
} from '../api.ts'
import { cash, money, num } from '../format.ts'

const DEFAULTS: Omit<PlanOptions, 'strategy'> = {
  min_order: 1000,
  max_position: 0.2,
  max_new: 3,
  exits: false,
  fx_hassle: 0.015,
}

type Action = 'Buy' | 'Sell' | 'Cancel'

interface Row {
  action: Action
  symbol: string
  quantity: number
  limit: number | null
  currency: string
  until: string | null
  why: string
  standing: boolean
}

const RANK: Record<Action, number> = { Cancel: 0, Sell: 1, Buy: 2 }

/**
 * Everything to do in one account, in one shape: cancels, sells, then buys. An open order
 * that fits the plan is left out: it is already made, so there is nothing to do about it.
 */
export function planRows(account: AccountPlan): Row[] {
  const tickets = account.orders.map(
    (o): Row => ({
      action: o.side.startsWith('Buy') ? 'Buy' : 'Sell',
      symbol: o.symbol,
      quantity: o.quantity,
      limit: o.limit_price,
      currency: o.currency,
      until: o.good_until,
      why: o.note,
      standing: o.standing ?? false,
    }),
  )
  const cancels = (account.open_orders ?? []).filter((o) => o.cancel).map(
    (o): Row => ({
      action: 'Cancel',
      symbol: o.symbol,
      quantity: o.quantity,
      limit: o.limit_price,
      currency: o.currency,
      until: o.good_until,
      why: `your open ${o.side.toLowerCase()} order: ${o.reason}`,
      standing: false,
    }),
  )
  return [...cancels, ...tickets].sort(
    (a, b) => RANK[a.action] - RANK[b.action] || Number(a.standing) - Number(b.standing),
  )
}

export function Recommendations({ account }: { account: AccountPlan | undefined }) {
  if (!account) {
    return <p className="sub">Not in the last plan. Recommend orders above to include it.</p>
  }
  const rows = planRows(account)
  return (
    <>
      {rows.length === 0 ? (
        <p className="empty">Nothing to do in this account.</p>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Action</th>
                <th>Symbol</th>
                <th className="num">Qty</th>
                <th className="num">Limit</th>
                <th className="num">Total</th>
                <th>Good until</th>
                <th>Why</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r, i) => (
                <tr key={`${r.action}-${r.symbol}-${i}`}>
                  <td>
                    <span className={`chip ${r.action.toLowerCase()}`}>{r.action}</span>
                    {r.standing && <span className="chip">Standing</span>}
                  </td>
                  <td>{r.symbol}</td>
                  <td className="num">{num(r.quantity, 0)}</td>
                  <td className="num">{money(r.limit, r.currency, 2)}</td>
                  <td className="num">
                    {money(r.limit === null ? null : r.limit * r.quantity, r.currency)}
                  </td>
                  <td>{r.until ?? '–'}</td>
                  <td>{r.why}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {account.notes.map((note) => (
        <p key={note} className="sub">
          – {note}
        </p>
      ))}
      {account.orders.length > 0 && (
        <p className="sub">Cash left once every buy fills: {cash(account.cash_left)}</p>
      )}
    </>
  )
}

export function PlanForm({
  strategies,
  previous,
  onPlanned,
}: {
  strategies: StrategyChoice[]
  previous: string | undefined
  onPlanned: (plan: Plan) => void
}) {
  // Mounted only once the strategy list has arrived, so the default can be chosen here. A
  // yardstick is never carried over: planning from one by habit is what filled the page
  // with Canadian ETFs.
  const [options, setOptions] = useState<PlanOptions>(() => ({
    strategy:
      strategies.find((s) => s.name === previous && !s.warning)?.name ?? strategies[0]?.name ?? '',
    ...DEFAULTS,
  }))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    setBusy(true)
    setError(undefined)
    try {
      onPlanned((await postPlan(options)).plan)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      setBusy(false)
    }
  }

  const set = <K extends keyof PlanOptions>(key: K, value: PlanOptions[K]) =>
    setOptions((o) => ({ ...o, [key]: value }))

  if (!strategies.length) {
    return (
      <p className="empty">
        No strategy has a forward snapshot yet, so there is no target book to plan from. Run{' '}
        <a href="#/tasks?task=snapshot-monthly">Snapshot: Run Monthly</a> on the Tasks tab first;
        the scheduler (<code>serve</code>) takes one each month on its own while it runs.
      </p>
    )
  }
  const warning = strategies.find((s) => s.name === options.strategy)?.warning
  return (
    <form className="plan" onSubmit={submit}>
      <label>
        Strategy
        <select value={options.strategy} onChange={(e) => set('strategy', e.target.value)}>
          {strategies.map((s) => (
            <option key={s.name} value={s.name}>
              {s.name}
            </option>
          ))}
        </select>
      </label>
      <label>
        Min order (CAD)
        <input
          type="number"
          min={0}
          step={100}
          value={options.min_order}
          onChange={(e) => set('min_order', Number(e.target.value))}
        />
      </label>
      <label>
        Max position
        <input
          type="number"
          min={0.01}
          max={1}
          step={0.01}
          value={options.max_position}
          onChange={(e) => set('max_position', Number(e.target.value))}
        />
      </label>
      <label>
        Max new names
        <input
          type="number"
          min={0}
          step={1}
          value={options.max_new}
          onChange={(e) => set('max_new', Number(e.target.value))}
        />
      </label>
      <label title="Added to Questrade's 1.5% fee, each way. Higher keeps cash in its currency.">
        Conversion hassle (%)
        <input
          type="number"
          min={0}
          max={50}
          step={0.5}
          value={Number((options.fx_hassle * 100).toFixed(2))}
          onChange={(e) => set('fx_hassle', Number(e.target.value) / 100)}
        />
      </label>
      <label>
        <span>
          <input
            type="checkbox"
            checked={options.exits}
            onChange={(e) => set('exits', e.target.checked)}
          />{' '}
          Sell everything outside the strategy now
        </span>
      </label>
      <button className="primary" type="submit" disabled={busy || !options.strategy}>
        {busy ? 'Asking Questrade…' : 'Recommend orders'}
      </button>
      {warning && <p className="note">{warning}</p>}
      {error && <p className="error">{error}</p>}
    </form>
  )
}
