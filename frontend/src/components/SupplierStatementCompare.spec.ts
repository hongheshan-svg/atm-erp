import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import SupplierStatementCompare from './SupplierStatementCompare.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))
beforeEach(() => { vi.resetAllMocks(); vi.mocked(read).mockResolvedValue({ ready: true, documents: true }) })

it('上传仅比对勾选单据，切换范围后清空结果并忽略迟到响应', async () => {
  const result = { matched: 2, differences: [], notices: [], skipped: [], their_rows: 2 }
  let done!: (value: typeof result) => void
  vi.mocked(write).mockResolvedValueOnce(result).mockImplementationOnce(() => new Promise(resolve => { done = resolve }))
  const wrapper = mount(SupplierStatementCompare, { props: { supplier: 1, month: '2026-09', kind: 'standard', purchases: '8,9' }, global: { plugins: [ElementPlus] } })
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { value: [new File(['x'], '对账单.xlsx')], configurable: true })
  await input.trigger('change')
  await flushPromises()
  const body = vi.mocked(write).mock.calls[0]![1] as FormData
  expect(body.get('purchases')).toBe('8,9')
  expect(wrapper.text()).toContain('对上 2 笔')
  await wrapper.setProps({ purchases: '9' })
  expect(wrapper.text()).not.toContain('对上 2 笔')
  await input.trigger('change')
  await flushPromises()
  await wrapper.setProps({ purchases: undefined })
  done(result)
  await flushPromises()
  expect(wrapper.text()).not.toContain('对上 2 笔')
  wrapper.unmount()
})

it('上传对账单后只列差异和合计差额，出错时显示原因', async () => {
  const side = { date: '2026-09-30', order: 'PO1', label: '电机', quantity: '4', unit_price: '100.00', amount: '400.00' }
  vi.mocked(write).mockResolvedValueOnce({
    matched: 1, ours_total: '1000.00', theirs_total: '1100.00', difference: '100.00', notices: ['没有写明含税'], skipped: ['第 9 行是合计行'],
    differences: [
      { kind: 'quantity', kinds: ['quantity', 'amount'], details: ['数量不同：对方 7，系统 6'], theirs: { ...side, row: 3 }, ours: { ...side, kind: '采购收货' } },
      { kind: 'only_theirs', details: ['系统里没有对应的收货'], theirs: { ...side, row: 4 }, ours: null },
    ],
  })
  const wrapper = mount(SupplierStatementCompare, { props: { supplier: 1, month: '2026-09' }, global: { plugins: [ElementPlus] } })
  await flushPromises()
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { value: [new File(['x'], '对账单.xlsx')], configurable: true })
  await input.trigger('change')
  await flushPromises()
  const body = vi.mocked(write).mock.calls[0]![1] as FormData
  expect(body.has('purchases')).toBe(false)
  expect([body.get('supplier'), body.get('month')]).toEqual(['1', '2026-09'])
  for (const text of ['差异 2 处', '数量不同、金额不同', '对方有，我方没有', '差额（对方－我方）100.00', '没有写明含税', '第 9 行是合计行']) expect(wrapper.text()).toContain(text)
  expect(wrapper.findAll('button')).toHaveLength(0)
  vi.mocked(write).mockRejectedValueOnce(new Error('文件是空的。'))
  await input.trigger('change')
  await flushPromises()
  expect(wrapper.text()).toContain('文件是空的')
  expect(wrapper.text()).not.toContain('差异 2 处')
})
