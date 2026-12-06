import { afterEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import FourFlowPanel from './FourFlowPanel.vue'
import { read } from '../api'

vi.mock('../api', () => ({ read: vi.fn() }))

afterEach(() => {
  vi.clearAllMocks()
})

it('项目模式展示销售与采购四流进度及欠票欠款预警标签', async () => {
  vi.mocked(read).mockResolvedValueOnce({
    project: { id: 10, code: 'P10', name: '自动化装配线' },
    sales: {
      contract_amount: '100000.00',
      equipment_quantity: 2,
      shipped_quantity: 1,
      accepted_quantity: 1,
      shipped_amount: '50000.00',
      invoiced_amount: '30000.00',
      paid_amount: '10000.00',
      shipped_uninvoiced: '20000.00',
      invoiced_unpaid: '20000.00',
      shipped_pct: 50,
      invoiced_pct: 30,
      paid_pct: 10,
    },
    purchase: {
      ordered_amount: '20000.00',
      received_amount: '12000.00',
      invoiced_amount: '5000.00',
      paid_amount: '8000.00',
      received_uninvoiced: '7000.00',
      paid_uninvoiced: '3000.00',
      received_unpaid: '4000.00',
      received_pct: 60,
      invoiced_pct: 25,
      paid_pct: 40,
    },
  })
  const wrapper = mount(FourFlowPanel, {
    props: { mode: 'project', projectId: 10 },
    global: { plugins: [ElementPlus], stubs: { RouterLink: true } },
  })
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/projects/10/four-flow/')
  expect(wrapper.get('[aria-label="销售四流"]').text()).toContain('已发未开票')
  expect(wrapper.get('[aria-label="销售四流"]').text()).toContain('已开票未回款')
  expect(wrapper.get('[aria-label="采购四流"]').text()).toContain('已付未收票')
  expect(wrapper.get('[aria-label="采购四流"]').text()).toContain('已收货未收票')
  wrapper.unmount()
})

it('财务汇总模式支持按四流差异类型筛选预警项目', async () => {
  vi.mocked(read).mockResolvedValueOnce({
    project_count: 2,
    gap_count: 2,
    sales: {
      contract_amount: '200000.00',
      equipment_quantity: 2,
      shipped_quantity: 2,
      accepted_quantity: 1,
      shipped_amount: '200000.00',
      invoiced_amount: '100000.00',
      paid_amount: '100000.00',
      shipped_uninvoiced: '100000.00',
      invoiced_unpaid: '0.00',
      shipped_pct: 100,
      invoiced_pct: 50,
      paid_pct: 50,
    },
    purchase: {
      ordered_amount: '50000.00',
      received_amount: '50000.00',
      invoiced_amount: '30000.00',
      paid_amount: '40000.00',
      received_uninvoiced: '20000.00',
      paid_uninvoiced: '10000.00',
      received_unpaid: '10000.00',
      received_pct: 100,
      invoiced_pct: 60,
      paid_pct: 80,
    },
    projects: [
      {
        id: 1,
        code: 'P-01',
        name: '欠销项票项目',
        customer_name: '客户甲',
        sales: { contract_amount: '100000.00', paid_amount: '0.00', shipped_uninvoiced: '100000.00', invoiced_unpaid: '0.00' },
        purchase: { paid_uninvoiced: '0.00', received_uninvoiced: '0.00' },
      },
      {
        id: 2,
        code: 'P-02',
        name: '供应商欠票项目',
        customer_name: '客户乙',
        sales: { contract_amount: '100000.00', paid_amount: '100000.00', shipped_uninvoiced: '0.00', invoiced_unpaid: '0.00' },
        purchase: { paid_uninvoiced: '10000.00', received_uninvoiced: '20000.00' },
      },
    ],
  })
  const wrapper = mount(FourFlowPanel, {
    props: { mode: 'finance' },
    global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' } } },
  })
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/entries/four-flow/', undefined)
  expect(wrapper.text()).toContain('欠销项票项目')
  expect(wrapper.text()).toContain('供应商欠票项目')
  await wrapper.findAll('[aria-label="筛选四流差异类型"] button').find(b => b.text() === '已付未收票')!.trigger('click')
  await flushPromises()
  expect(wrapper.text()).not.toContain('欠销项票项目')
  expect(wrapper.text()).toContain('供应商欠票项目')
  wrapper.unmount()
})
