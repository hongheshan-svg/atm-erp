import { describe, expect, it } from 'vitest'
import { agingOption, balanceOption, escapeHtml, outflowOption, riskOption, statusOption, topProjectsOption, trendOption, wan } from './report-charts'

const trend = [
  { month: '2026-11', signed: '120000.00', receipts: '80000.00', payments: '30000.00', payroll_net: '20000.00', company_expenses: '5000.00', net_cashflow: '25000.00' },
  { month: '2026-12', signed: '0.00', receipts: '10000.00', payments: '40000.00', payroll_net: '20000.00', company_expenses: '0.00', net_cashflow: '-50000.00' },
]
type Option = any

describe('经营图表配置', () => {
  it('金额按万、亿紧凑显示，负数保留符号', () => {
    expect(wan(0)).toBe('0')
    expect(wan(9999)).toBe('9999')
    expect(wan(125000)).toBe('12.5万')
    expect(wan(-50000)).toBe('-5万')
    expect(wan(3_2000_0000)).toBe('3.2亿')
  })

  it('趋势图：两组柱加净现金流折线，月份简写，净流出为负值', () => {
    const option: Option = trendOption(trend)
    expect(option.xAxis.data).toEqual(['26/11', '26/12'])
    expect(option.series.map((s: Option) => [s.name, s.type])).toEqual([['新签合同', 'bar'], ['客户回款', 'bar'], ['月净现金流', 'line']])
    expect(option.series[2].data).toEqual([25000, -50000])
  })

  it('支出构成：三段堆叠，柱顶标注当月合计', () => {
    const option: Option = outflowOption(trend)
    expect(option.series.every((s: Option) => s.stack === 'out')).toBe(true)
    expect(option.series.map((s: Option) => s.data)).toEqual([[30000, 40000], [20000, 20000], [5000, 0]])
    expect(option.series[2].label.formatter({ dataIndex: 0 })).toBe('5.5万')
    expect(option.series[0].label).toBeUndefined()
  })

  it('账龄与待收待付：按段堆叠，未逾期部分不会出现负数', () => {
    const aging: Option = agingOption({ receivable_bands: { '1–30天': '100.00', '90天以上': '50.00' }, payable_bands: { '1–30天': '0.00', '90天以上': '20.00' } })
    expect(aging.series.map((s: Option) => [s.name, s.data])).toEqual([['1–30天', [100, 0]], ['90天以上', [50, 20]]])
    const balance: Option = balanceOption({ receivable: '300.00', overdue_receivable: '120.00', payable: '10.00', overdue_payable: '15.00' })
    expect(balance.series.map((s: Option) => s.data)).toEqual([[180, 0], [120, 15]])
  })

  it('风险与状态：零值项不画，文字标签随扇区与柱条显示', () => {
    const risk: Option = riskOption({ red: 2, yellow: 0, green: 5 })
    expect(risk.series[0].data.map((d: Option) => [d.name, d.value])).toEqual([['高风险', 2], ['正常', 5]])
    const status: Option = statusOption({ active: 3, closed: 1 }, { active: '执行中', delivering: '交付中', closed: '已结项' })
    expect(status.yAxis.data).toEqual(['执行中', '已结项'])
    expect(status.series[0].data).toEqual([3, 1])
  })

  it('合同额排行：提示框转义项目名称并带毛利率', () => {
    const projects = [{ id: 1, code: 'P-1', name: '<b>装配线</b>', contract_amount: '900000.00', actual_cost: '300000.00', gross_margin_pct: '66.67' }]
    const option: Option = topProjectsOption(projects)
    expect(option.yAxis.data).toEqual(['<b>装配线</b>'])
    const html = option.tooltip.formatter([{ axisValueLabel: projects[0]!.name, seriesName: '合同额', value: 900000, color: '#000', dataIndex: 0 }])
    expect(html).toContain('&lt;b&gt;装配线&lt;/b&gt;')
    expect(html).not.toContain('<b>装配线')
    expect(html).toContain('66.67%')
    expect(escapeHtml(`"'&`)).toBe('&quot;&#39;&amp;')
  })
})
