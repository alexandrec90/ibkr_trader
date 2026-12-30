import { useCallback, useEffect, useRef, useState } from 'react'

import {
  type AccountPlan,
  type Plan,
  type Portfolio,
  type PortfolioAccount,
  refreshPortfolio,
  type StrategyChoice,
} from '../api.ts'
import { PlanForm, Recommendations } from '../components/PlanCards.tsx'
import {
  AccountTotals,
  BudgetCard,
  GrowthCards,
  Positions,
  Totals,
} from '../components/PortfolioCards.tsx'
import { cash, money, signedMoney, when } from '../format.ts'
import { type Fetched, useFetch } from '../useFetch.ts'

/** Older than this, the accounts are read again as the page opens. */
const FRESH_MS = 60 * 60 * 1000

function isFresh(portfolio: Portfolio | null | undefined): boolean {
  return !!portfolio && Date.now() - Date.parse(portfolio.generated_at) < FRESH_MS
}

/** The last portfolio, read again when it is old, and a way to ask for a new one. */
function usePortfolio() {
  const saved = useFetch<{ portfolio: Portfolio | null }>('/api/portfolio')
  const [fresh, setFresh] = useState<Portfolio>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()
  const asked = useRef(false)

  const refresh = useCallback(async () => {
    setBusy(true)
    setError(undefined)
    try {
      setFresh((await refreshPortfolio()).portfolio)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      setBusy(false)
    }
  }, [])

  useEffect(() => {
    if (!saved.data || asked.current || isFresh(saved.data.portfolio)) return
    asked.current = true
    void refresh()
  }, [saved.data, refresh])

  return {
    portfolio: fresh ?? saved.data?.portfolio ?? undefined,
    busy,
    error: error ?? (fresh ? undefined : saved.error),
    refresh,
  }
}

function AccountCard({
  name,
  held,
  plan,
  planned,
}: {
  name: string
  held: PortfolioAccount | undefined
  plan: AccountPlan | undefined
  /** Whether any plan exists yet. */
  planned: boolean
}) {
  return (
    <section className="card">
      <h2>
        {name} <span className="badge">{(held ?? plan)?.kind.toUpperCase()}</span>
      </h2>
      {held ? (
        <>
          <p className="sub">
            Worth {money(held.equity_cad)} · cash {cash(held.cash)} · today{' '}
            {signedMoney(held.day_change_cad)} · profit since bought{' '}
            {signedMoney(held.open_pnl_cad)}
          </p>
          <Positions positions={held.positions} />
        </>
      ) : (
        plan && (
          <p className="sub">
            Worth {money(plan.equity_cad)} · to spend {cash(plan.available)}
          </p>
        )
      )}
      {planned && (
        <>
          <h3>Recommendations</h3>
          <Recommendations account={plan} />
        </>
      )}
    </section>
  )
}

interface LatestPlan {
  plan: Plan | null
  strategies: StrategyChoice[]
}

function PlanSection({
  latest,
  plan,
  noOrdersListed,
  onPlanned,
}: {
  latest: Fetched<LatestPlan>
  plan: Plan | undefined
  /** Questrade answered, and names no open order in any account. */
  noOrdersListed: boolean
  onPlanned: (plan: Plan) => void
}) {
  return (
    <section className="card">
      <h2>Order recommendations</h2>
      <p className="note">
        Advisory only: nothing is sent to Questrade. Enter each order yourself as a Limit order,
        Good Till Date.
      </p>
      {noOrdersListed && (
        <p className="note">
          Questrade lists no open order in any account. If its Orders page shows some, they are not
          counted here: check before entering a buy twice.
        </p>
      )}
      {latest.error && <p className="error">{latest.error}</p>}
      {latest.data && (
        <PlanForm
          strategies={latest.data.strategies}
          previous={plan?.strategy}
          onPlanned={onPlanned}
        />
      )}
      {plan ? (
        <>
          <p className="sub">
            Last plan: {plan.strategy}, from its {plan.snapshot_asof} book, made{' '}
            {when(plan.generated_at)}. Also in <code>reports/questrade-plan.csv</code>.
          </p>
          {plan.notes.map((note) => (
            <p key={note} className="note">
              {note}
            </p>
          ))}
        </>
      ) : (
        latest.data && <p className="empty">No plan yet. Recommend one above.</p>
      )}
    </section>
  )
}

export function QuestradePage() {
  const { portfolio, busy, error, refresh } = usePortfolio()
  const latest = useFetch<LatestPlan>('/api/plan')
  const [freshPlan, setFreshPlan] = useState<Plan>()
  const plan = freshPlan ?? latest.data?.plan ?? undefined

  const names = [
    ...new Set([
      ...(portfolio?.accounts ?? []).map((a) => a.account),
      ...(plan?.accounts ?? []).map((a) => a.account),
    ]),
  ]
  const noOrdersListed = portfolio?.accounts.every((a) => a.open_orders === 0) ?? false

  return (
    <>
      <section className="card">
        <div className="row">
          <h2>Questrade</h2>
          <button type="button" onClick={() => void refresh()} disabled={busy}>
            {busy ? 'Reading your accounts…' : 'Refresh'}
          </button>
          {portfolio && <span className="sub">as of {when(portfolio.generated_at)}</span>}
        </div>
        {error && <p className="error">{error}</p>}
        {portfolio ? (
          <>
            <Totals portfolio={portfolio} />
            <AccountTotals portfolio={portfolio} />
          </>
        ) : (
          <p className="sub">
            {busy
              ? 'The first read goes through every statement since you opened the accounts, ' +
                'which takes a few minutes. Later ones are much shorter.'
              : 'No data yet.'}
          </p>
        )}
      </section>
      {portfolio && (
        <>
          <BudgetCard portfolio={portfolio} />
          <GrowthCards portfolio={portfolio} />
        </>
      )}
      <PlanSection
        latest={latest}
        plan={plan}
        noOrdersListed={noOrdersListed}
        onPlanned={setFreshPlan}
      />
      {names.map((name) => (
        <AccountCard
          key={name}
          name={name}
          held={portfolio?.accounts.find((a) => a.account === name)}
          plan={plan?.accounts.find((a) => a.account === name)}
          planned={plan !== undefined}
        />
      ))}
    </>
  )
}
