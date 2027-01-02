import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import { actionCommand } from '../business'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'
import DeliveryNoteReader from './DeliveryNoteReader.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))
vi.mock('../business', () => ({ actionCommand: vi.fn(), display: vi.fn() }))
beforeEach(() => { vi.resetAllMocks() })
afterEach(() => { document.body.innerHTML = '' })
const mountReader = async (documents: boolean) => {
  vi.mocked(read).mockResolvedValue({ ready: true, documents })
  const wrapper = mount(DeliveryNoteReader, { global: { plugins: [ElementPlus], stubs: { ActionDialog: true } } })
  await flushPromises()
  return wrapper
}

it('管理员没有允许发送照片时不显示入口', async () => {
  expect((await mountReader(false)).find('input[type=file]').exists()).toBe(false)
})

it('按送货单填好数量打开原收货表单，没送的行不勾选，收货后原件存到该采购单', async () => {
  const wrapper = await mountReader(true)
  vi.mocked(write).mockResolvedValueOnce({ supplier: '甲供应商', number: 'SH1', date: '', rows: [{}, {}], notices: [], purchases: [
    { id: 7, code: 'PO7', project: 'P', supplier: '甲供应商', by_supplier: true, unmatched: [], lines: [{ line: 1, quantity: '3', note: '' }, { line: 2, quantity: '0', note: '数量没有读清' }] },
  ] })
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { value: [new File(['x'], '送货单.pdf', { type: 'application/pdf' })] })
  await input.trigger('change')
  await flushPromises()
  const lines = [1, 2, 3].map(line => ({ line, quantity: '5', selected: true, material_label: `M${line}` }))
  vi.mocked(actionCommand).mockResolvedValue({ title: '收货', path: '/p/', fields: [{ key: 'lines', label: '' }], initial: { lines } } as Command)
  await wrapper.findAll('button').find(b => b.text() === '核对收货')!.trigger('click')
  await flushPromises()
  const command = wrapper.getComponent(ActionDialog).props('command') as Command
  expect(command.initial!.lines.map((line: { selected: boolean; quantity: string }) => [line.selected, line.quantity])).toEqual([[true, '3'], [true, ''], [false, '5']])
  expect(command.initial!.reason).toBe('送货单号 SH1')
  expect(command.notice!.text).toContain('M2：数量没有读清')
  vi.mocked(write).mockResolvedValueOnce({})
  wrapper.getComponent(ActionDialog).vm.$emit('saved', { id: 7 })
  await flushPromises()
  const body = vi.mocked(write).mock.calls[1]![1] as FormData
  expect([body.get('purchase'), body.get('category')]).toEqual(['7', 'other'])
  expect(wrapper.text()).toContain('已收货')
})

it('仅启用表格时按项目展示跨单分配，同次重试复用收货凭据', async () => {
  vi.mocked(read).mockResolvedValue({ ready: false, documents: false, tables: true })
  const wrapper = mount(DeliveryNoteReader, { global: { plugins: [ElementPlus], stubs: { ActionDialog: true } } })
  await flushPromises()
  const input = wrapper.get('input[type=file]')
  expect(input.attributes('accept')).toBe('.xlsx,.xls,.csv')
  const orders = [1, 2].map(id => ({
    id, code: 'PO1', project: '项目' + id, lines: [{ line: id, label: '支架', quantity: String(id), unit: '件' }],
  }))
  vi.mocked(write).mockResolvedValueOnce({ number: 'SH1', rows: [{}, {}], notices: [], purchases: [], combined: { orders } })
  Object.defineProperty(input.element, 'files', { value: [new File(['x'], '送货.xlsx')] })
  await input.trigger('change')
  await flushPromises()
  expect(wrapper.text()).toContain('项目2')
  expect(wrapper.text()).toContain('支架 × 2 件')
  const button = wrapper.findAll('button').find(b => b.text().includes('合并收货'))!
  vi.mocked(write).mockRejectedValueOnce(new Error('网络中断'))
  await button.trigger('click')
  await flushPromises()
  vi.mocked(write).mockResolvedValueOnce({ count: 2 }).mockRejectedValueOnce(new Error('附件未保存'))
  await button.trigger('click')
  await flushPromises()
  const calls = vi.mocked(write).mock.calls.filter(([url]) => url.endsWith('/receive-multi/'))
  expect(calls).toHaveLength(2)
  expect(calls[0]![2]).toBeTruthy()
  expect(calls[0]![2]).toBe(calls[1]![2])
  expect(wrapper.text()).toContain('请勿再次入库')
  expect(wrapper.text()).toContain('已合并收货')
})
