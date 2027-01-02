import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, shallowMount } from '@vue/test-utils'
import InvoiceMatchDialog from './InvoiceMatchDialog.vue'
import { read, write } from '../api'
import { user } from '../session'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const results = [
  { invoice: 1, direction: 'output', direction_label: '销项开票', invoice_number: 'A1', amount: '100', target: 8, target_code: 'SO8', entry: 5, basis: '金额一致' },
  { invoice: 2, direction: 'input', direction_label: '进项收票', invoice_number: 'B2', amount: '50', target: 9, target_code: 'PO9', entry: null, basis: '备注中写有单号' },
]
const mount = () => shallowMount(InvoiceMatchDialog, { props: { modelValue: true }, global: { stubs: {
  ElDialog: { template: '<section><slot /><slot name="footer" /></section>' },
  ElButton: { props: ['disabled'], emits: ['click'], template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>' },
  ElAlert: true, ElTableColumn: true,
} } })
beforeEach(() => vi.clearAllMocks())

it('合开几张采购单的票按各单金额提交', async () => {
  const allocations = [{ purchase: 9, amount: '20.00' }, { purchase: 10, amount: '30.00' }]
  vi.mocked(read).mockResolvedValue({ results: [{ ...results[1], target: null, target_code: 'PO9、PO10', allocations, preview: 'proof' }], unmatched: [] })
  vi.mocked(write).mockResolvedValue({ count: 1 })
  const wrapper = mount()
  await flushPromises()
  await wrapper.findAll('button').find(item => item.text().includes('关联所选 1 张'))!.trigger('click')
  expect(write).toHaveBeenCalledWith('/business/invoices/match/', { only_unlinked: true, links: [{ invoice: 2, allocations, preview: 'proof' }] }, expect.any(String))
})

it('默认全选匹配结果，按方向提交销售单或采购单', async () => {
  vi.mocked(read).mockResolvedValue({ results, unmatched: [{ invoice: 3, invoice_number: 'C3', partner_name: '甲', amount: '1' }] })
  vi.mocked(write).mockResolvedValue({ count: 2 })
  const wrapper = mount()
  await flushPromises()
  expect(wrapper.text()).toContain('另有 1 张待分析或人工核对')
  const submit = wrapper.findAll('button').find(item => item.text().includes('关联所选 2 张'))!
  await submit.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/invoices/match/', { only_unlinked: true, links: [{ invoice: 1, sale: 8, entry: 5 }, { invoice: 2, purchase: 9 }] }, expect.any(String))
  expect(wrapper.emitted('saved')).toHaveLength(1)
})

it('取消全选后不能提交', async () => {
  vi.mocked(read).mockResolvedValue({ results, unmatched: [] })
  const wrapper = mount()
  await flushPromises()
  await wrapper.get('.match-all input').trigger('change')
  expect(wrapper.findAll('button').find(item => item.text().includes('关联所选 0 张'))!.attributes('disabled')).toBeDefined()
})

it('模型超时后只重试未完成项，已完成的建议不重复展示', async () => {
  vi.mocked(read).mockResolvedValue({ results: [], unmatched: results })
  vi.mocked(write)
    .mockResolvedValueOnce({ results: [{ ...results[0], source: 'ai' }], unmatched: [results[1]], ai: { used: true, completed: [1], pending: 1 } })
    .mockResolvedValueOnce({ results: [], unmatched: [results[1]], ai: { used: false, error: '超时', retry: 1 } })
    .mockResolvedValueOnce({ results: [{ ...results[1], source: 'ai' }], unmatched: [], ai: { used: true, completed: [2] } })
  const wrapper = mount()
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text().includes('AI 智能归属'))!.trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('待重试 1 张')
  await wrapper.findAll('button').find(b => b.text().includes('继续分析'))!.trigger('click')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[2]?.[1]).toEqual({ use_ai: true, completed: [1] })
  expect(wrapper.text()).toContain('模型建议 2 张')
  expect(wrapper.text()).toContain('已选 0 / 2 张')
})

it('切换财务账号时关闭历史发票预览并丢弃已返回的明细', async () => {
  user.value = { id: 1, roles: ['finance'] }
  vi.mocked(read).mockResolvedValue({ results, unmatched: [{ invoice: 7, invoice_number: 'PAST-7', amount: '100' }] })
  const wrapper = mount()
  await flushPromises()
  expect(wrapper.text()).toContain('PAST-7')
  user.value = { id: 2, roles: ['finance'] }
  await flushPromises()
  expect(wrapper.emitted('update:modelValue')).toContainEqual([false])
  expect(wrapper.text()).not.toContain('PAST-7')
  wrapper.unmount()
})
