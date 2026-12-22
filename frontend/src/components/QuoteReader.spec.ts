import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'
import InquiryPanel from './InquiryPanel.vue'
import QuoteReader from './QuoteReader.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))
beforeEach(() => { vi.resetAllMocks() })
afterEach(() => { document.body.innerHTML = '' })

const line = (id: number, extra = {}) => ({ line: id, label: `物料${id}`, offered: `报价${id}`, price: '', assume: '', converted: '', formula: '', original: '100', warnings: [], ...extra })
const found = {
  supplier: 5, supplier_name: '甲供应商', lead_days: 7, note: '原报价未税', notices: ['报价单是未税价。'], missing: [],
  unmatched: [{ row: 3, label: '轴承', original: '30', reason: '询价明细里没有找到' }],
  lines: [line(1, { price: '88.00' }), line(2, { converted: '113.00', formula: '未税 100.00 ×（1＋13%）＝ 含税 113.00', warnings: ['写的是未税价'] }), line(3, { assume: '50.00', warnings: ['没有写明含税还是未税'] })],
}

const stubs = { ActionDialog: true, RemoteSelect: { props: ['modelValue'], emits: ['update:modelValue'], template: '<button class="pick-supplier" @click="$emit(\'update:modelValue\', 5)">选</button>' } }

async function upload(wrapper: ReturnType<typeof mount>) {
  await wrapper.get('.pick-supplier').trigger('click')
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { value: [new File(['x'], '报价.xlsx')], configurable: true })
  await input.trigger('change')
  await flushPromises()
}
const fill = async (wrapper: ReturnType<typeof mount>) => wrapper.findAll('button').find(b => b.text() === '核对并填入报价表')!.trigger('click')

it('未税和没写明的价格默认不填，人勾选后才填；没对上的行逐条列出', async () => {
  vi.mocked(read).mockResolvedValue({ ready: false, documents: false })
  vi.mocked(write).mockResolvedValue(found)
  const wrapper = mount(QuoteReader, { props: { inquiryId: 9 }, global: { plugins: [ElementPlus], stubs } })
  await flushPromises()
  expect(wrapper.text()).toContain('请找管理员')
  expect((wrapper.get('input[type=file]').element as HTMLInputElement).disabled).toBe(true)
  await upload(wrapper)
  expect(vi.mocked(write).mock.calls[0]![0]).toBe('/business/inquiries/9/read-quote/')
  expect((vi.mocked(write).mock.calls[0]![1] as FormData).get('supplier')).toBe('5')
  expect(wrapper.text()).toContain('未税 100.00 ×（1＋13%）＝ 含税 113.00')
  expect(wrapper.text()).toContain('轴承（30）：询价明细里没有找到')
  await fill(wrapper)
  const first = wrapper.emitted('fill')![0]![0] as { prices: Record<string, string>; note: string }
  expect(first.prices).toEqual({ 1: '88.00', 2: '', 3: '' })
  expect(first.note).toBe('原报价未税')
  for (const box of wrapper.findAll('input[type=checkbox]')) await box.setValue(true)
  await fill(wrapper)
  const second = wrapper.emitted('fill')![1]![0] as { prices: Record<string, string>; note: string }
  expect(second.prices).toEqual({ 1: '88.00', 2: '113.00', 3: '50.00' })
  expect(second.note).toContain('单价由未税价换算')
})

it('识别结果填进原来的报价表单，不直接保存', async () => {
  const detail = { id: 9, code: 'XJ9', title: 't', status: 'open', can_edit: true, suppliers: [], lines: [{ id: 1, item_code: 'A', item_name: '气缸', quantity: '4', unit: '只' }] }
  vi.mocked(read).mockImplementation(async path => path === '/business/inquiries/' ? [{ id: 9, code: 'XJ9' }] : path === '/business/inquiries/9/' ? detail : { ready: true, documents: true })
  const wrapper = mount(InquiryPanel, { global: { plugins: [ElementPlus], stubs: { ...stubs, ElDialog: { template: '<div><slot /><slot name="footer" /></div>' } } } })
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === 'XJ9')!.trigger('click')
  await flushPromises()
  wrapper.getComponent(QuoteReader).vm.$emit('fill', { supplier: 5, name: '甲供应商', lead_days: 7, note: 'n', prices: { 1: '88.00' }, originals: { 1: '88' } }, '请核对')
  await flushPromises()
  const command = wrapper.getComponent(ActionDialog).props('command') as Command
  expect(command.path).toBe('/business/inquiries/9/quote/')
  expect(command.initial!.lines).toEqual([{ line: 1, label: 'A · 气缸 × 4只（报价单原价 88）', unit_price: '88.00' }])
  expect(command.notice).toEqual({ type: 'warning', text: '请核对' })
  expect(command.prepare!(command.initial!)).toEqual({ supplier: 5, lead_days: 7, note: 'n', lines: [{ line: 1, unit_price: '88.00' }] })
  expect(write).not.toHaveBeenCalled()
})
