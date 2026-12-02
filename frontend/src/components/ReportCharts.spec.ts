import { describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { mount } from '@vue/test-utils'
import ReportCharts from './ReportCharts.vue'

const push = vi.fn()
vi.mock('vue-router', () => ({ useRouter: () => ({ push }) }))
// 测试环境没有 Canvas：用桩件记录传入的图表标签，并能模拟点击。
const EChart = defineComponent({
  props: { option: { type: Object, required: true }, label: { type: String, required: true }, height: { type: Number, default: 280 } },
  emits: ['select'],
  template: '<div class="chart-stub" :data-label="label" @click="$emit(\'select\', { dataIndex: 1 })" />',
})
const data = {
  summary: { projects: 3, receivable: '300.00', overdue_receivable: '100.00', payable: '0.00', overdue_payable: '0.00' },
  company: { monthly_trend: [{ month: '2026-12', signed: '1.00', receipts: '1.00', payments: '0.00', payroll_net: '0.00', company_expenses: '0.00', net_cashflow: '1.00' }] },
  charts: {
    risk_counts: { red: 1, yellow: 0, green: 2 },
    status_counts: { active: 3 },
    top_projects: [
      { id: 5, code: 'P-5', name: '甲', contract_amount: '9.00', actual_cost: '1.00', can_open: true },
      { id: 6, code: 'P-6', name: '乙', contract_amount: '8.00', actual_cost: '1.00', can_open: false },
    ],
  },
}

function render(props: Record<string, unknown>) {
  return mount(ReportCharts, { props: props as never, global: { stubs: { EChart } } })
}

describe('经营图表', () => {
  it('有数据时画出全部图表，风险灯同时给出文字和数量', () => {
    const wrapper = render({ data, aging: { receivable_total: '10.00', payable_total: '0.00', receivable_bands: { '1–30天': '10.00' }, payable_bands: { '1–30天': '0.00' } } })
    expect(wrapper.findAll('.chart-stub')).toHaveLength(7)
    expect(wrapper.get('[aria-label="风险灯说明"]').text()).toContain('高风险 1')
    expect(wrapper.text()).toContain('合同额前 2 的项目')
  })

  it('空数据显示说明而不是空白图', () => {
    const wrapper = render({ data: { summary: { projects: 0, receivable: '0', payable: '0' }, company: { monthly_trend: [] }, charts: { risk_counts: {}, status_counts: {}, top_projects: [] } }, aging: { receivable_total: '0', payable_total: '0' } })
    expect(wrapper.findAll('.chart-stub')).toHaveLength(0)
    expect(wrapper.text()).toContain('筛选结果中暂无可统计的项目')
    expect(wrapper.text()).toContain('当前没有逾期应收或应付')
  })

  it('点击排行柱条只打开有权限的项目', async () => {
    push.mockClear()
    const wrapper = render({ data, aging: null })
    const ranking = wrapper.findAll('.chart-stub').find(chart => chart.attributes('data-label')?.includes('合同额最高'))!
    await ranking.trigger('click')
    expect(push).not.toHaveBeenCalled()
    const opened = render({ data: { ...data, charts: { ...data.charts, top_projects: [data.charts.top_projects[1], data.charts.top_projects[0]] } }, aging: null })
    await opened.findAll('.chart-stub').find(chart => chart.attributes('data-label')?.includes('合同额最高'))!.trigger('click')
    expect(push).toHaveBeenCalledWith('/projects/5')
  })
})
