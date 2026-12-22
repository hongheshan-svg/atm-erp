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
