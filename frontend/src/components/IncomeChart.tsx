import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'

import type { IncomeMonth } from '../api.ts'
import { money, num } from '../format.ts'

const PARTS = [
  ['dividends', 'Dividends'],
  ['interest', 'Interest'],
  ['lending', 'Securities lending'],
  ['fees', 'Fees and rebates'],
] as const

function IncomeTooltip({
  active,
  payload,
}: {
  active?: boolean
  payload?: { payload?: IncomeMonth }[]
}) {
  const month = payload?.[0]?.payload
  if (!active || !month) return null
  return (
    <div className="tooltip">
      <div className="when">{month.month}</div>
      <table>
        <tbody>
          {PARTS.filter(([key]) => month[key] !== 0).map(([key, label]) => (
            <tr key={key}>
              <td>{label}</td>
              <td className="num">{money(month[key])}</td>
            </tr>
          ))}
          <tr>
            <td>Total</td>
            <td className="num">{money(month.total)}</td>
          </tr>
        </tbody>
      </table>
    </div>
  )
}

/** Income paid per month: one series, so one hue and no legend. The last bar is unfinished. */
export function IncomeChart({ months }: { months: IncomeMonth[] }) {
  return (
    <ResponsiveContainer width="100%" height={220}>
      <BarChart data={months} margin={{ top: 8, right: 16, bottom: 0, left: 0 }}>
        <CartesianGrid stroke="var(--grid)" vertical={false} />
        <XAxis
          dataKey="month"
          stroke="var(--axis)"
          tick={{ fill: 'var(--muted)', fontSize: 12 }}
          minTickGap={16}
        />
        <YAxis
          tickFormatter={(value: number) => num(value, 0)}
          stroke="var(--axis)"
          tick={{ fill: 'var(--muted)', fontSize: 12 }}
          width={64}
        />
        <Tooltip content={<IncomeTooltip />} cursor={{ fill: 'var(--surface-2)' }} />
        <Bar
          dataKey="total"
          fill="var(--series-1)"
          radius={[4, 4, 0, 0]}
          maxBarSize={28}
          isAnimationActive={false}
        />
      </BarChart>
    </ResponsiveContainer>
  )
}
