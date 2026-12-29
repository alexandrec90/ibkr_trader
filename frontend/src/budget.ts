/** What the accounts can pay for each month. Pure arithmetic over `/api/portfolio`. */

import type { Access, Portfolio } from './api.ts'

export interface BudgetInputs {
  /** What a month costs to live on, in CAD. */
  need: number
  /** Share of the money withdrawn per year, as a fraction. */
  rate: number
}

export interface AccessRow {
  access: Access
  accounts: string[]
  equity: number
  cash: number
  /** What `rate` a year of this money pays each month, before any tax. */
  monthly: number
}

export interface Budget {
  rows: AccessRow[]
  /** Dividends, interest and lending income per month, over the last 12 full months. */
  income: number
  /** The need left once `income` is counted; 0 when it covers everything. */
  gap: number
  /** Months of `gap` the untaxed accounts' cash covers; null when there is no gap. */
  runway: number | null
}

export const ACCESS_ORDER: Access[] = ['free', 'taxed', 'locked']

export function budget(portfolio: Portfolio, { need, rate }: BudgetInputs): Budget {
  const rows = ACCESS_ORDER.map((access) => {
    const accounts = portfolio.accounts.filter((a) => a.access === access)
    const equity = accounts.reduce((sum, a) => sum + a.equity_cad, 0)
    return {
      access,
      accounts: accounts.map((a) => a.account),
      equity,
      cash: accounts.reduce((sum, a) => sum + a.cash_cad, 0),
      monthly: (equity * rate) / 12,
    }
  }).filter((row) => row.accounts.length > 0)
  const income = portfolio.income.monthly_cad
  const gap = Math.max(0, need - income)
  const cash = rows.find((row) => row.access === 'free')?.cash ?? 0
  return { rows, income, gap, runway: gap > 0 ? cash / gap : null }
}
