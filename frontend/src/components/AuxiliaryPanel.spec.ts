import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, expect, it, vi } from 'vitest'
import { read } from '../api'
import { user } from '../session'
import AuxiliaryPanel from './AuxiliaryPanel.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn() }))
const months = [
  { month: '2026-03', total: '80.00', count: 2, projects: 3, unallocated: '0.00', rows: [{ project: 7, code: 'P1', name: '甲线', materials: '300.00', amount: '60.00' }], others: { count: 2, amount: '20.00' } },
  { month: '2026-04', total: '30.00', count: 1, projects: 0, unallocated: '30.00', rows: [], others: null },
]
const results = [{ id: 1, name: '扎带', date: '2026-03-05', amount: '80.00' }, { id: 2, name: '胶水', date: '2026-03-06', amount: '9.00', cancelled: true, cancel_reason: '传错' }]
beforeEach(() => {
  vi.mocked(read).mockImplementation(async (path: string) => path.endsWith('/allocation/') ? { year: 2026, months, total: '110.00', unallocated: '30.00' } : { count: 2, results, total_amount: '80.00' })
})
async function open(role: string) {
  user.value = { id: 1, role, additional_roles: [] } as never
  const wrapper = mount(AuxiliaryPanel, { global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' }, ActionDialog: { name: 'ActionDialog', props: ['command'], template: '<i />' }, TransferTools: true } } })
  await flushPromises()
  return wrapper
}
it('按月列出分给了哪些项目，没分出去的单独提示', async () => {
  const text = (await open('purchaser')).text()
  expect(text).toContain('甲线')
  expect(text).toContain('其他 2 个项目')
  expect(text).toContain('30.00 没有分摊')
})
it('采购勾选后一次作废，已作废的不能再选', async () => {
  const wrapper = await open('purchaser')
  await wrapper.get('input[aria-label="选中本页"]').trigger('change')
  expect(wrapper.find('input[aria-label="选中 胶水"]').exists()).toBe(false)
  await wrapper.findAll('button').find(item => item.text() === '作废选中的 1 条')!.trigger('click')
  const command = wrapper.getComponent({ name: 'ActionDialog' }).props('command')
  expect(command.prepare({ reason: '传错' })).toEqual({ ids: [1], reason: '传错' })
})
it('财务只能看', async () => {
  const wrapper = await open('finance')
  expect(wrapper.text()).not.toContain('登记辅料')
  expect(wrapper.find('input[aria-label="选中本页"]').exists()).toBe(false)
})
