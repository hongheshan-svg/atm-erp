// 项目页图表（预算与成本、多项目排期甘特图、人员负荷）的配置构造：纯函数，便于单测。
// 金额与日期只用于作图，精确值仍以旁边的表格和明细为准。
import type { Row } from '../types'
import { AXIS_LINE, GRID_LINE, INK, RISK, SERIES, TEXT, axisTooltip, escapeHtml, legend, marker, moneyAxis, num, tooltipBase } from './report-charts'

// 预算是参照线性质的目标值，用中性灰蓝；实际与在途同一蓝色的深浅两档，堆叠后就是「实际＋在途」。
const BUDGET = '#a7b6ca'
const COMMITTED = '#9cc6f5'
const PLANNED = '#d7e6f8'
const PLANNED_RISK = '#f5cdd6'

// 按类别对比预算与「实际＋在途」：横向条，预算一条、实际与在途堆叠一条；超出预算的类别两段都换成红色系。
export function budgetOption(rows: Row[], configured: boolean) {
  const labels = rows.map(row => String(row.label))
  const over = (row: Row) => configured && num(row.occupied) > num(row.budget)
  return {
    aria: { enabled: true },
    legend,
    grid: { top: 36, left: 8, right: 56, bottom: 8, containLabel: true },
    tooltip: { ...tooltipBase, trigger: 'axis', axisPointer: { type: 'shadow' }, formatter: axisTooltip() },
    xAxis: { ...moneyAxis },
    yAxis: { type: 'category', inverse: true, data: labels, axisLabel: TEXT, axisLine: { lineStyle: { color: AXIS_LINE } }, axisTick: { show: false } },
    series: [
      ...(configured ? [{ name: '预算', type: 'bar', barMaxWidth: 14, barGap: '25%', itemStyle: { color: BUDGET, borderRadius: [0, 4, 4, 0] }, data: rows.map(row => num(row.budget)) }] : []),
      { name: '实际成本', type: 'bar', stack: 'used', barMaxWidth: 14, itemStyle: { color: SERIES[0] }, data: rows.map(row => ({ value: num(row.actual), itemStyle: over(row) ? { color: RISK.red } : undefined })) },
      { name: '已承诺（在途）', type: 'bar', stack: 'used', barMaxWidth: 14, itemStyle: { color: COMMITTED, borderRadius: [0, 4, 4, 0] }, data: rows.map(row => ({ value: num(row.committed), itemStyle: over(row) ? { color: '#f08fa3' } : undefined })) },
    ],
  }
}

const DAY = 86400000
function dayMs(iso: string) { return new Date(`${iso}T00:00:00`).getTime() }
function offset(base: string, iso: string) { return Math.round((dayMs(iso) - dayMs(base)) / DAY) }
function dateAt(base: string, days: number) {
  const value = new Date(dayMs(base) + days * DAY)
  return `${value.getFullYear()}-${String(value.getMonth() + 1).padStart(2, '0')}-${String(value.getDate()).padStart(2, '0')}`
}
export function ganttRisk(project: Row, today: string) {
  if (['closed', 'cancelled'].includes(project.status)) return false
  return num(project.task_overdue) > 0 || (['active', 'delivering'].includes(project.status) && !!project.end && String(project.end) < today)
}

// 多项目排期：每个项目一条从开始到交期的横条，已完成比例画深色段，剩余画浅色段；逾期或超期项目用红色系。
// 数值轴以「距排期起点的天数」作图，刻度与提示换算回日期；红色竖线是今天。点击横条打开项目。
export function ganttOption(data: { today: string; range_start: string; range_end: string; projects: Row[] }) {
  const base = data.range_start
  const projects = data.projects
  const span = Math.max(1, offset(base, data.range_end))
  const bars = projects.map(project => {
    const start = Math.max(0, offset(base, String(project.start)))
    const length = Math.max(1, offset(base, String(project.end)) - start + 1)
    const done = Math.round(length * Math.min(100, Math.max(0, num(project.progress_pct))) / 100)
    return { start, done, rest: length - done, risk: ganttRisk(project, data.today) }
  })
  const tooltip = (raw: unknown) => {
    const index = (raw as { dataIndex?: number }).dataIndex ?? 0
    const project = projects[index]!
    const phases = (project.phases as Row[] | undefined || []).map(phase => `<div>${marker(num(phase.overdue) > 0 ? RISK.red : num(phase.done) === num(phase.total) ? RISK.green : SERIES[0])}${escapeHtml(phase.label)} <b>${escapeHtml(phase.done)}/${escapeHtml(phase.total)}</b>${num(phase.overdue) > 0 ? ` <span style="color:${RISK.red}">逾期 ${escapeHtml(phase.overdue)}</span>` : ''}</div>`).join('')
    return `<div style="font-weight:600;margin-bottom:4px">${escapeHtml(project.code)} ${escapeHtml(project.name)}</div>`
      + `<div style="color:${INK}">${escapeHtml(project.start)} 至 ${escapeHtml(project.end)} · 完成 <b style="color:#0f1f36">${escapeHtml(project.progress_pct)}%</b></div>`
      + `<div style="color:${INK}">任务 ${escapeHtml(project.task_done)}/${escapeHtml(project.task_total)}${num(project.task_overdue) ? ` · <span style="color:${RISK.red}">逾期 ${escapeHtml(project.task_overdue)}</span>` : ''} · ${escapeHtml(project.manager_name)}</div>`
      + (phases ? `<div style="margin-top:4px">${phases}</div>` : '')
  }
  return {
    aria: { enabled: true },
    legend: { ...legend, data: ['已完成', '剩余'] },
    grid: { top: 36, left: 8, right: 24, bottom: 8, containLabel: true },
    tooltip: { ...tooltipBase, trigger: 'item', formatter: tooltip },
    xAxis: {
      type: 'value', min: 0, max: span, splitNumber: 6,
      axisLabel: { ...TEXT, hideOverlap: true, formatter: (value: number) => dateAt(base, value).slice(5) },
      splitLine: { lineStyle: { color: GRID_LINE } },
    },
    yAxis: {
      type: 'category', inverse: true, data: projects.map(project => `${project.code} ${project.name}`),
      axisLabel: { ...TEXT, width: 150, overflow: 'truncate' }, axisLine: { lineStyle: { color: AXIS_LINE } }, axisTick: { show: false },
    },
    series: [
      {
        name: '起点', type: 'bar', stack: 'gantt', silent: true, itemStyle: { color: 'transparent' }, data: bars.map(bar => bar.start),
        markLine: { silent: true, symbol: 'none', lineStyle: { color: RISK.red, width: 2, type: 'solid' }, label: { formatter: '今天', color: RISK.red, fontSize: 11 }, data: [{ xAxis: Math.min(span, Math.max(0, offset(base, data.today))) }] },
      },
      { name: '已完成', type: 'bar', stack: 'gantt', barMaxWidth: 16, itemStyle: { color: SERIES[0] }, data: bars.map(bar => ({ value: bar.done, itemStyle: bar.risk ? { color: RISK.red } : undefined })) },
      { name: '剩余', type: 'bar', stack: 'gantt', barMaxWidth: 16, itemStyle: { color: PLANNED, borderRadius: [0, 4, 4, 0] }, data: bars.map(bar => ({ value: bar.rest, itemStyle: bar.risk ? { color: PLANNED_RISK } : undefined })) },
    ],
  }
}
export function ganttHeight(count: number) { return 56 + Math.max(1, count) * 34 }

// 人员负荷：未完成任务按「正常 / 逾期」堆叠，一眼看出谁手上活多、谁拖期。
export function workloadOption(rows: Row[]) {
  return {
    aria: { enabled: true },
    legend,
    grid: { top: 36, left: 8, right: 24, bottom: 8, containLabel: true },
    tooltip: {
      ...tooltipBase, trigger: 'axis', axisPointer: { type: 'shadow' },
      formatter: (raw: unknown) => {
        const items = raw as { dataIndex: number; seriesName: string; value: number; color: string }[]
        const row = rows[items[0]?.dataIndex ?? 0]!
        return `<div style="font-weight:600;margin-bottom:4px">${escapeHtml(row.name)}</div>${items.map(item => `<div>${marker(item.color)}<b>${item.value}</b> ${escapeHtml(item.seriesName)}</div>`).join('')}<div style="color:${INK};margin-top:4px">并行项目 ${escapeHtml(row.project_count)} · 近 30 天工时 ${escapeHtml(row.hours_30d)} 小时</div>`
      },
    },
    xAxis: { type: 'value', minInterval: 1, axisLabel: TEXT, splitLine: { lineStyle: { color: GRID_LINE } } },
    yAxis: { type: 'category', inverse: true, data: rows.map(row => String(row.name)), axisLabel: { ...TEXT, width: 96, overflow: 'truncate' }, axisLine: { lineStyle: { color: AXIS_LINE } }, axisTick: { show: false } },
    series: [
      { name: '未逾期任务', type: 'bar', stack: 'load', barMaxWidth: 16, itemStyle: { color: SERIES[0] }, data: rows.map(row => Math.max(0, num(row.open_tasks) - num(row.overdue_tasks))) },
      { name: '逾期任务', type: 'bar', stack: 'load', barMaxWidth: 16, itemStyle: { color: RISK.red, borderRadius: [0, 4, 4, 0] }, data: rows.map(row => num(row.overdue_tasks)) },
    ],
  }
}
