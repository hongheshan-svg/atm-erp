import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import { actionCommand, createCommand } from '../business'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'
import ContractReader from './ContractReader.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))
vi.mock('../business', () => ({ actionCommand: vi.fn(), createCommand: vi.fn(), display: vi.fn() }))
beforeEach(() => { vi.resetAllMocks() })
const milestones = [{ title: '预付款', amount: '30.00', trigger: 'signed', trigger_days: '7', due_date: '2026-09-08' }]
const contract = { contract_number: 'HT1', buyer: '甲方', subject: '产线', date: '2026-09-01', total: '100.00', equipment_quantity: 2, warranty_months: 12, milestones, terms: [], customer: 5, sales: [], notices: [], milestone_notices: ['“验收款”请填预计收款日'] }
const recognise = async (values: object) => {
  vi.mocked(read).mockResolvedValue({ ready: true, documents: true, id: 9 })
  vi.mocked(write).mockResolvedValueOnce({ ...contract, ...values })
  const wrapper = mount(ContractReader, { global: { plugins: [ElementPlus], stubs: { ActionDialog: true } } })
  await flushPromises()
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { value: [new File(['x'], '合同.pdf', { type: 'application/pdf' })] })
  await input.trigger('change')
  await flushPromises()
  vi.mocked(actionCommand).mockResolvedValue({ title: '签约', path: '/s/', fields: [], initial: { milestones: [{ title: '合同款' }] } } as Command)
  vi.mocked(createCommand).mockResolvedValue({ title: '新建销售', path: '/s/', fields: [] } as Command)
  return wrapper
}

it('金额一致的销售单可直接签约，签约后合同存到该销售单', async () => {
  const wrapper = await recognise({ sales: [
    { id: 8, code: 'S8', name: '旧', customer: '甲方', quote_amount: '90', can_sign: false, issues: ['报价不一致'] },
    { id: 9, code: 'S9', name: '产线', customer: '甲方', quote_amount: '100', can_sign: true, issues: [] },
  ] })
  expect(wrapper.findAll('button').filter(b => b.text() === '按合同签约')).toHaveLength(1)
  await wrapper.findAll('button').find(b => b.text() === '按合同签约')!.trigger('click')
  await flushPromises()
  const command = wrapper.getComponent(ActionDialog).props('command') as Command
  expect(command.initial).toMatchObject({ contract_number: 'HT1', date: '2026-09-01', milestones })
  expect(command.notice!.text).toContain('请填预计收款日')
  vi.mocked(write).mockResolvedValueOnce({})
  wrapper.getComponent(ActionDialog).vm.$emit('saved', { id: 9 })
  await flushPromises()
  const body = vi.mocked(write).mock.calls[1]![1] as FormData
  expect([body.get('sale'), body.get('category')]).toEqual(['9', 'contract'])
})

it('没有对应的销售单时按合同新建，保存后接着签约', async () => {
  const wrapper = await recognise({})
  await wrapper.findAll('button').find(b => b.text() === '按合同新建销售单')!.trigger('click')
  await flushPromises()
  expect((wrapper.getComponent(ActionDialog).props('command') as Command).initial).toMatchObject({ customer: 5, name: '产线', quote_amount: '100.00', equipment_quantity: 2 })
  wrapper.getComponent(ActionDialog).vm.$emit('saved', { id: 9 })
  await new Promise(done => setTimeout(done))
  await flushPromises()
  expect((wrapper.getComponent(ActionDialog).props('command') as Command).title).toBe('签约')
  expect(write).toHaveBeenCalledTimes(1)
})
