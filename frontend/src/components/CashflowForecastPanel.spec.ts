import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { installElementPlus } from '../plugins/elementPlus'
import { createMemoryHistory, createRouter } from 'vue-router'
import CashflowForecastPanel from './CashflowForecastPanel.vue'
import { read } from '../api'
// 与应用相同的按需注册：漏注册的组件在测试里同样无法解析。
const ElementPlus = { install: installElementPlus }

vi.mock('../api', () => ({ read: vi.fn() }))

function makeRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
  })
}

const sampleForecast = {
  generated_at: '2026-06-01T09:00:00+08:00',
  as_of: '2026-06-01',
  horizon_days: 90,
  summary: {
    confirmed_inflow: '30000.00',
    pending_inflow: '40000.00',
    total_inflow: '70000.00',
    payable_outflow: '10000.00',
    committed_po_outflow: '20000.00',
    payroll_outflow: '30000.00',
    company_expense_outflow: '10000.00',
    total_outflow: '70000.00',
    net_cashflow: '0.00',
    conservative_net: '-40000.00',
    min_cumulative_net: '-30000.00',
    min_cumulative_week: '第2周 (06/08-06/14)',
  },
  overdue: {
    receivable: '15000.00',
    payable: '5000.00',
    refund_in: '0.00',
    refund_out: '0.00',
    items: [],
  },
  assumptions: {
    payroll_monthly: '30000.00',
    payroll_source_month: '2026-05',
    payroll_pay_day: 15,
    company_expense_monthly: '10000.00',
    company_expense_months: 2,
  },
  weeks: [
    {
      index: 1,
      label: '第1周 (06/01-06/07)',
      start_date: '2026-06-01',
      end_date: '2026-06-07',
      confirmed_inflow: '30000.00',
      pending_inflow: '0.00',
      total_inflow: '30000.00',
      payable_outflow: '10000.00',
      committed_po_outflow: '0.00',
      payroll_outflow: '0.00',
      company_expense_outflow: '0.00',
      total_outflow: '10000.00',
      net_cashflow: '20000.00',
      conservative_net: '20000.00',
      cumulative_net: '20000.00',
      cumulative_conservative: '20000.00',
      items: [
        {
          direction: 'in',
          kind: 'receivable',
          kind_label: '应收回款',
          due_date: '2026-06-03',
          title: '预付款',
          project: 1,
          project_code: 'PRJ-01',
          partner_name: '甲客户',
          amount: '30000.00',
          pending: false,
          path: '/projects/1?tab=finance',
        },
      ],
    },
    {
      index: 2,
      label: '第2周 (06/08-06/14)',
      start_date: '2026-06-08',
      end_date: '2026-06-14',
      confirmed_inflow: '0.00',
      pending_inflow: '40000.00',
      total_inflow: '40000.00',
      payable_outflow: '0.00',
      committed_po_outflow: '20000.00',
      payroll_outflow: '30000.00',
      company_expense_outflow: '10000.00',
      total_outflow: '60000.00',
      net_cashflow: '-20000.00',
      conservative_net: '-60000.00',
      cumulative_net: '0.00',
      cumulative_conservative: '-40000.00',
      items: [],
    },
  ],
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(read).mockResolvedValue(sampleForecast)
})

it('展示未来资金流入流出、逾期积压池、明细，并支持本地账面资金与保守口径实时推演', async () => {
  const wrapper = mount(CashflowForecastPanel, {
    global: {
      plugins: [ElementPlus, makeRouter()],
      stubs: { EChart: { template: '<div class="echart-stub" />' } },
    },
  })
  await flushPromises()

  expect(read).toHaveBeenCalledWith('/business/entries/cashflow-forecast/', { horizon: 90 })
  expect(wrapper.text()).toContain('资金滚动预测（现金流日历）')
  expect(wrapper.text()).toContain('70,000.00')
  expect(wrapper.text()).toContain('15,000.00')
  expect(wrapper.text()).toContain('预付款')
  // 默认不扣逾期应付，未填期初只看流量。
  expect(wrapper.text()).toContain('累计净现金流最低点')
  expect(wrapper.text()).not.toContain('资金缺口预警')

  const cashInput = wrapper.get('input[aria-label="账面可用资金测算"]')
  expect(wrapper.text()).toContain('期末累计净流量')
  await cashInput.setValue('1000')
  await flushPromises()
  expect(wrapper.text()).not.toContain('资金缺口预警')
  expect(wrapper.text()).toContain('最低模拟结余')
  await wrapper.findAll('input[type=checkbox]')[1].setValue(true)
  await flushPromises()
  expect(wrapper.text()).toContain('资金缺口预警')
  expect(wrapper.text()).toContain('4,000.00')

  // 输入账面可用资金 100,000 后缺口消失，最低结余变为 95,000
  await cashInput.setValue('100000')
  await flushPromises()
  expect(wrapper.text()).toContain('最低模拟结余')
  expect(wrapper.text()).toContain('95,000.00')
  wrapper.unmount()
})

it('部分账户有余额也不自动当成全公司资金，错误输入不触发缺口', async () => {
  vi.mocked(read).mockResolvedValue({
    ...sampleForecast,
    opening_cash: { amount: '11700.00', accounts: [], missing: ['一般户 ****4444'] },
  })
  const wrapper = mount(CashflowForecastPanel, { global: { plugins: [ElementPlus, makeRouter()], stubs: { EChart: true } } })
  await flushPromises()
  const input = wrapper.get('input[aria-label="账面可用资金测算"]')
  expect((input.element as HTMLInputElement).value).toBe('')
  expect(wrapper.text()).toContain('未自动带入')
  await input.setValue('1,2')
  expect(wrapper.text()).toContain('期末累计净流量')
  expect(wrapper.text()).not.toContain('资金缺口预警')
  await input.setValue('0')
  expect(wrapper.text()).toContain('期末模拟结余')
  wrapper.unmount()
})

it('按账户期初余额推算的资金自动带入，财务改动后不再被覆盖', async () => {
  vi.mocked(read).mockResolvedValue({
    ...sampleForecast,
    opening_cash: {
      amount: '11700.00', as_of: '2026-05-28',
      accounts: [{ label: '工商银行 基本户 ****2222', balance: '11700.00', opening_date: '2026-05-20', as_of: '2026-05-28' }],
      missing: [], complete: true,
    },
  })
  const wrapper = mount(CashflowForecastPanel, { global: { plugins: [ElementPlus, makeRouter()], stubs: { EChart: { template: '<div class="echart-stub" />' } } } })
  await flushPromises()
  const input = wrapper.get('input[aria-label="账面可用资金测算"]')
  expect((input.element as HTMLInputElement).value).toBe('11700.00')
  expect(wrapper.get('.opening-note').text()).toBe('已按 1 个账户期初余额与流水推算，截至 2026-05-28')
  await input.setValue('5000')
  const calls = vi.mocked(read).mock.calls.length
  await wrapper.setProps({ revision: 2 })  // 重新读取预测
  await flushPromises()
  expect(vi.mocked(read).mock.calls.length).toBe(calls + 1)
  expect((input.element as HTMLInputElement).value).toBe('5000')
  expect(wrapper.get('.opening-note').text()).toContain('已手动调整')
  wrapper.unmount()
})
