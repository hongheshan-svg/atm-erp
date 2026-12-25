import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, expect, it, vi } from 'vitest'
import BudgetPanel from './BudgetPanel.vue'
import { read } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), all: vi.fn(), write: vi.fn() }))
vi.mock('../session', async original => ({ ...(await original<object>()), manager: () => true }))

const row = (key: string, label: string, actual: string, committed = '0.00') => ({ key, label, budget: '110000.00', actual, committed, occupied: actual, remaining: '1.00' })
const report = (split?: object) => ({ configured: true, rows: [row('materials', '材料', '10087.82', '16000.00'), row('labor', '人工', '0.00')], warnings: [], materials_split: split })
const parts = [['normal', '采购物料', '6000.00'], ['design', '设计更改', '2000.00'], ['customer', '客户更改', '1087.82'], ['loss', '生产丢失/损坏', '1000.00']].map(([key, label, actual]) => ({ key, label, actual, committed: '0.00', occupied: actual }))
const render = async (value: object) => {
  vi.mocked(read).mockImplementation(async (path: string) => (path.endsWith('/cost-analysis/') ? value : { count: 1, lines: [{ id: 9, purchase_code: 'PO-1', item: 'A · 气缸', quantity: '2.000', remark: '客户追加', before: '', cost_reason: 'customer', suggested: true }] }) as never)
  const wrapper = mount(BudgetPanel, { props: { projectId: 3, revision: 1, status: 'active' }, global: { plugins: [ElementPlus], stubs: { EChart: true, UnitBudgetPanel: true, ProjectVariancePanel: true, ActionDialog: true, CostSources: true } } })
  await flushPromises()
  return wrapper
}
beforeEach(() => vi.clearAllMocks())

it('材料下面按变更原因列出四部分，子行不显示预算', async () => {
  const wrapper = await render(report({ rows: parts, unmarked: 4, suggested: 0 }))
  const cells = wrapper.findAll('.el-table__body tr').map(tr => tr.findAll('td').map(td => td.text()))
  const names = cells.map(line => line.find(text => /材料|物料|更改|丢失|人工/.test(text)))
  expect(names).toEqual(['材料', '采购物料', '设计更改', '客户更改', '生产丢失/损坏', '人工'])
  expect(cells[2]!.join('|')).toContain('2,000.00')
  expect(cells[2]!.join('|')).not.toContain('未设置')
  expect(wrapper.get('[data-testid="cost-split-note"]').text()).toContain('有 4 行采购没有选变更原因')
  expect(wrapper.get('[data-testid="cost-split-note"]').text()).toContain('从仓库直接补领的不在内')
  expect(wrapper.find('[data-testid="cost-split-note"] button').exists()).toBe(false)
})

it('系统认出的变更采购可以一次确认', async () => {
  const wrapper = await render(report({ rows: parts, unmarked: 1, suggested: 1 }))
  await wrapper.get('[data-testid="cost-split-note"] button').trigger('click')
  await flushPromises()
  const command = wrapper.findComponent({ name: 'ActionDialog' }).props('command')
  expect(command.path).toBe('/business/projects/3/cost-reasons/')
  expect(command.prepare(command.initial)).toEqual({ lines: [{ id: 9, before: '', cost_reason: 'customer' }] })
})
