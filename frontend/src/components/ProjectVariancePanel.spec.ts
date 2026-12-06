import { afterEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import ProjectVariancePanel from './ProjectVariancePanel.vue'
import { read } from '../api'

vi.mock('../api', () => ({ read: vi.fn() }))

afterEach(() => {
  vi.clearAllMocks()
})

it('展示项目超支归因卡片并支持切换改版报废、采购涨价与高工时任务明细', async () => {
  vi.mocked(read).mockResolvedValueOnce({
    project: { id: 10, code: 'P10', name: '检测线' },
    ecn_loss: {
      revision_count: 2,
      scrap_cost: '500.00',
      rework_move_cost: '0.00',
      rework_purchase: '300.00',
      total: '800.00',
      details: [{ date: '2026-12-01', kind: '旧版报废', item_code: 'M1', item_name: '旧底板', reason: '升版', amount: '500.00' }],
    },
    price_variance: {
      net_variance: '200.00',
      overrun_total: '250.00',
      savings_total: '50.00',
      drivers: [{ purchase_code: 'PO-1', item_code: 'M2', item_name: '导轨', quantity: '5', unit: '根', baseline_price: '100.00', basis: '协议价', actual_price: '150.00', variance: '250.00' }],
    },
    labor_expense: {
      labor_actual: '3000.00',
      labor_overrun: '500.00',
      expense_actual: '400.00',
      expense_overrun: '0.00',
      top_tasks: [{ task_id: 1, title: '现场调试', hours: '40.0', cost: '3000.00' }],
    },
    service_erosion: { materials: '100.00', labor: '200.00', expenses: '0.00', total: '300.00' },
  })
  const wrapper = mount(ProjectVariancePanel, {
    props: { projectId: 10, revision: 1 },
    global: { plugins: [ElementPlus] },
  })
  await flushPromises()
  expect(wrapper.text()).toContain('800.00')
  expect(wrapper.text()).toContain('旧底板')
  await wrapper.findAll('[role="tablist"] button')[1]!.trigger('click')
  expect(wrapper.text()).toContain('PO-1')
  await wrapper.findAll('[role="tablist"] button')[2]!.trigger('click')
  expect(wrapper.text()).toContain('现场调试')
  wrapper.unmount()
})
