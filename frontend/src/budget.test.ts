import { describe, expect, it } from 'vitest'

import type { Portfolio } from './api.ts'
import { budget } from './budget.ts'

const account = (name: string, access: string, equity: number, cash: number) => ({
  account: name,
  access,
  equity_cad: equity,
  cash_cad: cash,
})

const PORTFOLIO = {
  accounts: [
    account('TFSA', 'free', 120_000, 20_000),
    account('Margin', 'free', 0, 4_000),
    account('RRSP', 'taxed', 60_000, 1_000),
  ],
  income: { monthly_cad: 1_000 },
} as unknown as Portfolio

describe('budget', () => {
  it('groups money by how it comes out and applies the withdrawal rate', () => {
    const { rows } = budget(PORTFOLIO, { need: 3_000, rate: 0.04 })
    expect(rows.map((r) => [r.access, r.equity, r.monthly])).toEqual([
      ['free', 120_000, 400],
      ['taxed', 60_000, 200],
    ]) // no locked account: no empty row
    expect(rows[0]?.accounts).toEqual(['TFSA', 'Margin'])
  })

  it('counts how long untaxed cash covers what income does not', () => {
    const result = budget(PORTFOLIO, { need: 3_000, rate: 0.04 })
    expect(result.gap).toBe(2_000)
    expect(result.runway).toBe(12) // 24,000 of cash; the RRSP's is not counted
  })

  it('has no runway to show when income covers the need', () => {
    expect(budget(PORTFOLIO, { need: 800, rate: 0.04 })).toMatchObject({ gap: 0, runway: null })
  })
})
