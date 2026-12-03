// 经营报表图表的配置构造：纯函数，便于单测；金额只用于作图（换算成 Number），精确值仍以表格为准。
import type { Row } from '../types'

// 分类色按固定顺序取用（经过色盲区分校验）；风险色沿用全站语义色，并始终配文字标签。
export const SERIES = ['#257de0', '#f47230', '#00b894'] as const
export const RISK = { red: '#be123c', yellow: '#b45309', green: '#047857' } as const
export const RISK_LABEL = { red: '高风险', yellow: '关注', green: '正常' } as const
// 账龄越久颜色越深：同一蓝色的有序色阶。
export const AGE_RAMP = ['#84b9f3', '#338ced', '#1b64be', '#0e3d7e'] as const
export const INK = '#4a5b74'
export const GRID_LINE = '#eff2f7'
export const AXIS_LINE = '#c8d3e2'
export const TEXT = { color: INK, fontSize: 12 }

export function num(value: unknown): number {
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : 0
}

// 中文习惯的紧凑金额：万、亿。坐标轴与图上标注用，tooltip 给完整金额。
export function wan(value: number): string {
  const abs = Math.abs(value)
  const sign = value < 0 ? '-' : ''
  if (abs >= 1e8) return `${sign}${trim(abs / 1e8)}亿`
  if (abs >= 1e4) return `${sign}${trim(abs / 1e4)}万`
  return `${sign}${Math.round(abs)}`
}
function trim(value: number): string {
  return (value >= 100 ? value.toFixed(0) : value.toFixed(1)).replace(/\.0$/, '')
}
export function yuan(value: number): string {
  return `¥ ${value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}
// 项目名称等来自用户输入，拼进 tooltip HTML 前必须转义。
export function escapeHtml(text: unknown): string {
  return String(text ?? '').replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char]!)
}

export function marker(color: string, line = false) {
  return line
    ? `<span style="display:inline-block;width:12px;height:2px;margin:0 6px 3px 0;background:${color}"></span>`
    : `<span style="display:inline-block;width:8px;height:8px;margin-right:6px;border-radius:2px;background:${color}"></span>`
}
type AxisItem = { axisValueLabel?: string; name?: string; seriesName?: string; value?: unknown; color?: string; seriesType?: string }
// 一个月份一张提示：数值在前加粗，系列名在后。
export function axisTooltip(extra?: (items: AxisItem[]) => string) {
  return (raw: unknown) => {
    const items = (Array.isArray(raw) ? raw : [raw]) as AxisItem[]
    const title = escapeHtml(items[0]?.axisValueLabel ?? items[0]?.name ?? '')
    const rows = items.map(item => `<div>${marker(String(item.color), item.seriesType === 'line')}<b>${yuan(num(item.value))}</b> <span style="color:${INK}">${escapeHtml(item.seriesName)}</span></div>`)
    return `<div style="font-weight:600;margin-bottom:4px">${title}</div>${rows.join('')}${extra ? extra(items) : ''}`
  }
}
export const tooltipBase = { confine: true, backgroundColor: '#fff', borderColor: '#e4e9f1', textStyle: { color: '#0f1f36', fontSize: 12 } }
export const moneyAxis = {
  type: 'value',
  axisLabel: { ...TEXT, hideOverlap: true, formatter: (value: number) => wan(value) },
  splitLine: { lineStyle: { color: GRID_LINE } },
}
export const legend = { top: 0, left: 0, icon: 'roundRect', itemWidth: 12, itemHeight: 8, textStyle: TEXT }
const bar = { barMaxWidth: 24, itemStyle: { borderRadius: [4, 4, 0, 0] } }

// 近 6 个月：新签合同、客户回款两组柱，叠加月净现金流折线（同一人民币坐标）。
export function trendOption(trend: Row[]) {
  const months = trend.map(row => String(row.month).slice(2).replace('-', '/'))
  return {
    aria: { enabled: true },
    color: [SERIES[0], SERIES[2], '#0f1f36'],
    legend,
    grid: { top: 36, left: 8, right: 12, bottom: 8, containLabel: true },
    tooltip: { ...tooltipBase, trigger: 'axis', axisPointer: { type: 'shadow' }, formatter: axisTooltip() },
    xAxis: { type: 'category', data: months, axisLabel: TEXT, axisLine: { lineStyle: { color: AXIS_LINE } }, axisTick: { show: false } },
    yAxis: moneyAxis,
    series: [
      { name: '新签合同', type: 'bar', ...bar, data: trend.map(row => num(row.signed)) },
      { name: '客户回款', type: 'bar', ...bar, data: trend.map(row => num(row.receipts)) },
      {
        name: '月净现金流', type: 'line', symbolSize: 8, lineStyle: { width: 2 },
        itemStyle: { borderColor: '#fff', borderWidth: 2 },
        data: trend.map(row => num(row.net_cashflow)),
      },
    ],
  }
}

// 近 6 个月现金支出构成：采购/项目支出、实发工资、公司运营费用堆叠，柱顶标注合计。
export function outflowOption(trend: Row[]) {
  const months = trend.map(row => String(row.month).slice(2).replace('-', '/'))
  const parts = [
    { key: 'payments', name: '采购/项目支出' },
    { key: 'payroll_net', name: '实发工资' },
    { key: 'company_expenses', name: '公司运营费用' },
  ]
  const totals = trend.map(row => parts.reduce((sum, part) => sum + num(row[part.key]), 0))
  return {
    aria: { enabled: true },
    color: [...SERIES],
    legend,
    grid: { top: 36, left: 8, right: 12, bottom: 8, containLabel: true },
    tooltip: {
      ...tooltipBase, trigger: 'axis', axisPointer: { type: 'shadow' },
      formatter: axisTooltip(items => `<div style="margin-top:4px;border-top:1px solid #eff2f7;padding-top:4px">合计 <b>${yuan(items.reduce((sum, item) => sum + num(item.value), 0))}</b></div>`),
    },
    xAxis: { type: 'category', data: months, axisLabel: TEXT, axisLine: { lineStyle: { color: AXIS_LINE } }, axisTick: { show: false } },
    yAxis: moneyAxis,
    series: parts.map((part, index) => ({
      name: part.name, type: 'bar', stack: 'out', barMaxWidth: 24,
      // 段与段之间留 2px 白缝；只有最上一段做圆角。
      itemStyle: { borderColor: '#fff', borderWidth: 1, borderRadius: index === parts.length - 1 ? [4, 4, 0, 0] : 0 },
      label: index === parts.length - 1
        ? { show: true, position: 'top', ...TEXT, formatter: (item: { dataIndex: number }) => (totals[item.dataIndex] ? wan(totals[item.dataIndex]!) : '') }
        : undefined,
      data: trend.map(row => num(row[part.key])),
    })),
  }
}

// 逾期账龄：应收与应付按账龄段堆叠，越久越深。
export function agingOption(summary: Row) {
  const bands = Object.keys(summary.receivable_bands ?? {})
  const categories = ['逾期应收', '逾期应付']
  return {
    aria: { enabled: true },
    color: [...AGE_RAMP],
    legend,
    grid: { top: 36, left: 8, right: 16, bottom: 8, containLabel: true },
    tooltip: { ...tooltipBase, trigger: 'axis', axisPointer: { type: 'shadow' }, formatter: axisTooltip() },
    xAxis: { ...moneyAxis },
    yAxis: { type: 'category', data: categories, inverse: true, axisLabel: TEXT, axisLine: { lineStyle: { color: AXIS_LINE } }, axisTick: { show: false } },
    series: bands.map((band, index) => ({
      name: band, type: 'bar', stack: 'age', barMaxWidth: 28,
      itemStyle: { borderColor: '#fff', borderWidth: 1, borderRadius: index === bands.length - 1 ? [0, 4, 4, 0] : 0 },
      data: [num(summary.receivable_bands?.[band]), num(summary.payable_bands?.[band])],
    })),
  }
}

// 项目风险灯分布：环形图，扇区旁直接写「高风险 3」，颜色不单独承载含义。
export function riskOption(counts: Record<string, number>) {
  const keys = ['red', 'yellow', 'green'] as const
  return {
    aria: { enabled: true },
    tooltip: { ...tooltipBase, trigger: 'item', formatter: (item: { name: string; value: number; percent: number }) => `<b>${item.value} 个</b> ${escapeHtml(item.name)}（${item.percent}%）` },
    series: [{
      type: 'pie', radius: ['44%', '66%'], center: ['50%', '52%'], avoidLabelOverlap: true, minShowLabelAngle: 4,
      itemStyle: { borderColor: '#fff', borderWidth: 2, borderRadius: 4 },
      label: { ...TEXT, formatter: '{b} {c}', overflow: 'none' },
      labelLine: { length: 8, length2: 8 },
      emphasis: { scale: true, scaleSize: 4 },
      data: keys.filter(key => counts[key]).map(key => ({ name: RISK_LABEL[key], value: counts[key], itemStyle: { color: RISK[key] } })),
    }],
  }
}

// 项目状态分布：横向单色柱，柱端标注个数。
export function statusOption(counts: Record<string, number>, labels: Record<string, string>) {
  const keys = Object.keys(labels).filter(key => counts[key])
  return {
    aria: { enabled: true },
    grid: { top: 4, left: 8, right: 36, bottom: 4, containLabel: true },
    tooltip: { ...tooltipBase, trigger: 'item', formatter: (item: { name: string; value: number }) => `<b>${item.value} 个</b> ${escapeHtml(item.name)}` },
    xAxis: { type: 'value', minInterval: 1, show: false },
    yAxis: { type: 'category', inverse: true, data: keys.map(key => labels[key]), axisLabel: TEXT, axisLine: { show: false }, axisTick: { show: false } },
    series: [{
      type: 'bar', barMaxWidth: 18, itemStyle: { color: SERIES[0], borderRadius: [0, 4, 4, 0] },
      label: { show: true, position: 'right', ...TEXT },
      data: keys.map(key => counts[key]),
    }],
  }
}

// 待收与待付中逾期所占比例：两条横向堆叠条。
export function balanceOption(summary: Row) {
  const rows = [
    { name: '待收款', total: num(summary.receivable), overdue: num(summary.overdue_receivable) },
    { name: '待付款', total: num(summary.payable), overdue: num(summary.overdue_payable) },
  ]
  const segment = (name: string, color: string, pick: (row: typeof rows[number]) => number, last: boolean) => ({
    name, type: 'bar', stack: 'balance', barMaxWidth: 28,
    itemStyle: { color, borderColor: '#fff', borderWidth: 1, borderRadius: last ? [0, 4, 4, 0] : 0 },
    data: rows.map(pick),
  })
  return {
    aria: { enabled: true },
    legend,
    grid: { top: 36, left: 8, right: 16, bottom: 8, containLabel: true },
    tooltip: { ...tooltipBase, trigger: 'axis', axisPointer: { type: 'shadow' }, formatter: axisTooltip() },
    xAxis: { ...moneyAxis },
    yAxis: { type: 'category', inverse: true, data: rows.map(row => row.name), axisLabel: TEXT, axisLine: { lineStyle: { color: AXIS_LINE } }, axisTick: { show: false } },
    series: [
      segment('未逾期', SERIES[0], row => Math.max(row.total - row.overdue, 0), false),
      segment('已逾期', RISK.red, row => row.overdue, true),
    ],
  }
}

// 合同额前 10 的项目：合同额与实际成本并排比较，tooltip 带毛利率；名称过长截断，tooltip 给全名。
export function topProjectsOption(projects: Row[]) {
  const names = projects.map(row => String(row.name))
  return {
    aria: { enabled: true },
    color: [SERIES[0], SERIES[1]],
    legend,
    grid: { top: 36, left: 8, right: 48, bottom: 8, containLabel: true },
    tooltip: {
      ...tooltipBase, trigger: 'axis', axisPointer: { type: 'shadow' },
      formatter: axisTooltip(items => {
        const row = projects[(items[0] as { dataIndex?: number }).dataIndex ?? 0]
        const margin = row?.gross_margin_pct
        return `<div style="margin-top:4px;color:${INK}">${escapeHtml(row?.code)}${margin == null ? '' : ` · 毛利率 <b style="color:#0f1f36">${escapeHtml(margin)}%</b>`}</div>`
      }),
    },
    xAxis: { ...moneyAxis },
    yAxis: {
      type: 'category', inverse: true, data: names, axisLine: { lineStyle: { color: AXIS_LINE } }, axisTick: { show: false },
      axisLabel: { ...TEXT, width: 96, overflow: 'truncate' },
    },
    series: [
      { name: '合同额', type: 'bar', barMaxWidth: 12, barGap: '20%', itemStyle: { borderRadius: [0, 4, 4, 0] }, label: { show: true, position: 'right', ...TEXT, formatter: (item: { value: number }) => wan(item.value) }, data: projects.map(row => num(row.contract_amount)) },
      { name: '实际成本', type: 'bar', barMaxWidth: 12, itemStyle: { borderRadius: [0, 4, 4, 0] }, data: projects.map(row => num(row.actual_cost)) },
    ],
  }
}
