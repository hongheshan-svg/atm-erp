import { expect, it } from 'vitest'
import { budgetOption, ganttHeight, ganttOption, ganttRisk, workloadOption } from './project-charts'
import { RISK } from './report-charts'

const rows = [
  { key: 'materials', label: '材料', budget: '1000', actual: '800', committed: '300', occupied: '1100' },
  { key: 'labor', label: '人工', budget: '500', actual: '100', committed: '0', occupied: '100' },
]

it('预算图：设置预算时对比预算与实际＋在途，超预算类别的实际段标红；未设预算只画成本', () => {
  const option = budgetOption(rows, true) as any
  expect(option.series.map((s: any) => s.name)).toEqual(['预算', '实际成本', '已承诺（在途）'])
  expect(option.series[0].data).toEqual([1000, 500])
  expect(option.series[1].data[0].itemStyle.color).toBe(RISK.red)
  expect(option.series[1].data[1].itemStyle).toBeUndefined()
  expect((budgetOption(rows, false) as any).series.map((s: any) => s.name)).toEqual(['实际成本', '已承诺（在途）'])
})

it('甘特图：按距起点天数堆叠起点、已完成和剩余，逾期项目标红，今天画竖线，名称转义', () => {
  const data = {
    today: '2026-10-10', range_start: '2026-10-01', range_end: '2026-10-31',
    projects: [
      { id: 1, code: 'P1', name: '<b>线体</b>', start: '2026-10-01', end: '2026-10-10', progress_pct: 50, task_overdue: 0, status: 'active', phases: [{ label: '设计', done: 1, total: 1, overdue: 0 }] },
      { id: 2, code: 'P2', name: '检测', start: '2026-10-05', end: '2026-10-08', progress_pct: 0, task_overdue: 0, status: 'active', phases: [] },
    ],
  }
  const option = ganttOption(data) as any
  expect(option.series[0].data).toEqual([0, 4])
  expect(option.series[1].data.map((d: any) => d.value)).toEqual([5, 0])
  expect(option.series[2].data.map((d: any) => d.value)).toEqual([5, 4])
  // P2 交期已过且仍在执行：判为风险，已完成与剩余段都换成红色系。
  expect(ganttRisk(data.projects[1]!, data.today)).toBe(true)
  expect(option.series[1].data[1].itemStyle.color).toBe(RISK.red)
  expect(option.series[0].markLine.data).toEqual([{ xAxis: 9 }])
  expect(option.xAxis.axisLabel.formatter(9)).toBe('10-10')
  const tip = option.tooltip.formatter({ dataIndex: 0 })
  expect(tip).toContain('&lt;b&gt;线体&lt;/b&gt;')
  expect(tip).toContain('设计 <b>1/1</b>')
  expect(ganttHeight(2)).toBe(124)
})

it('人员负荷：未完成任务拆成未逾期与逾期两段', () => {
  const option = workloadOption([{ name: '张工', open_tasks: 5, overdue_tasks: 2, project_count: 2, hours_30d: '40' }]) as any
  expect(option.series.map((s: any) => s.data)).toEqual([[3], [2]])
})
