import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import { user } from '../session'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'
import ExpenseClaimPanel from './ExpenseClaimPanel.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))

const claim = {
  id: 21, code: 'BX0021', applicant: 5, applicant_name: '张工', category: 'office', category_label: '办公日常',
  project: null, project_name: '公司日常费用', task: null, expense_date: '2026-11-01', amount: '150.00', title: '打印纸', detail: '',
  status: 'rejected', status_label: '已驳回', approval_note: '金额多填了', document_count: 0,
  can_submit: true, can_edit: true, can_cancel: true, can_approve: false, can_pay: false, can_send_back: false,
}

beforeEach(() => { vi.resetAllMocks(); user.value = { id: 5, roles: ['member'] } })
afterEach(() => { user.value = null; document.body.innerHTML = '' })

const mountPanel = async (rows: object[], mode: 'mine' | 'manage' = 'mine') => {
  vi.mocked(read).mockResolvedValue({ count: rows.length, results: rows })
  const wrapper = mount(ExpenseClaimPanel, {
    props: { mode },
    global: { plugins: [ElementPlus], stubs: { ActionDialog: true, AttachmentDialog: true, RemoteSelect: true } },
  })
  await flushPromises()
  return wrapper
}

it('申请人修改被退回的报销单：带出原内容并提示退回原因', async () => {
  const wrapper = await mountPanel([claim])
  await wrapper.findAll('button').find(b => b.text() === '修改')!.trigger('click')
  const command = wrapper.getComponent(ActionDialog).props('command') as Command
  expect(command.path).toBe('/business/expense-claims/21/edit/')
  expect(command.initial).toMatchObject({ amount: '150.00', title: '打印纸', category: 'office' })
  expect(command.notice?.text).toContain('金额多填了')
  expect(command.prepare?.({ amount: '105.00', title: '打印纸', project: '' })).toEqual({ amount: '105.00', title: '打印纸' })
})

it('财务对已审核待核付的报销显示「退回修改」', async () => {
  user.value = { id: 9, roles: ['finance'] }
  const wrapper = await mountPanel([{ ...claim, status: 'approved', can_edit: false, can_submit: false, can_pay: true }], 'manage')
  expect(wrapper.findAll('button').some(b => b.text() === '退回修改')).toBe(true)
  expect(wrapper.findAll('button').some(b => b.text() === '修改')).toBe(false)
})

it('整份原件都报过时不发起空白报销，混合文件只计新票', async () => {
  const wrapper = await mountPanel([claim])
  vi.mocked(read).mockResolvedValue({ count: 1, results: [claim], ai: { ready: true, documents: true } })
  await wrapper.findAll('button').find(b => b.text() === '刷新')!.trigger('click')
  await flushPromises()
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { value: [new File(['x'], '票.pdf', { type: 'application/pdf' })], configurable: true })
  const old = { number: '11111111111111111111', duplicate: '（无权查看单号）', amount: '30.10', warnings: ['已有报销记录'] }
  vi.mocked(write).mockResolvedValueOnce({ tickets: [old] })
  await input.trigger('change')
  await flushPromises()
  expect(wrapper.text()).toContain('这些票据均已有报销记录')
  vi.mocked(write).mockResolvedValueOnce({ tickets: [old, { number: '22222222222222222222', amount: '12.50', date: '2026-09-01', kind: '车票' }], token: 'verified' })
  await input.trigger('change')
  await flushPromises()
  const command = wrapper.getComponent(ActionDialog).props('command') as Command
  expect(command.initial?.amount).toBe('12.50')
  expect(command.initial?.detail).not.toContain(old.number)
  expect(command.prepare!(command.initial!)).toMatchObject({ ticket_tokens: ['verified'] })
})

it('识别票据后填好报销单，提交后原件存为附件；没提交就关掉的原件不会挂到别的单子', async () => {
  const wrapper = await mountPanel([claim])
  vi.mocked(read).mockResolvedValue({ count: 1, results: [claim], ai: { ready: true, documents: true } })
  await wrapper.findAll('button').find(b => b.text() === '刷新')!.trigger('click')
  await flushPromises()
  const recognise = async () => {
    vi.mocked(write).mockResolvedValueOnce({ tickets: [{ kind: '车票', number: '', date: '2026-09-01', seller: '', content: '上海—苏州', amount: '39.50', category: 'travel', warnings: [] }] })
    const input = wrapper.get('input[type=file]')
    Object.defineProperty(input.element, 'files', { value: [new File(['x'], '票.pdf', { type: 'application/pdf' })], configurable: true })
    await input.trigger('change')
    await flushPromises()
  }
  await recognise()
  const dialog = wrapper.getComponent(ActionDialog)
  expect((dialog.props('command') as Command).initial).toMatchObject({ amount: '39.50', title: '上海—苏州', expense_date: '2026-09-01' })
  dialog.vm.$emit('close')
  await flushPromises()
  dialog.vm.$emit('saved', { id: 21 })
  await flushPromises()
  expect(vi.mocked(write)).toHaveBeenCalledTimes(1)
  await recognise()
  dialog.vm.$emit('saved', { id: 33 })
  await flushPromises()
  const [url, body] = vi.mocked(write).mock.calls[2]!
  expect([url, (body as FormData).get('expense_claim'), (body as FormData).get('category')]).toEqual(['/business/documents/', '33', 'receipt'])
})
