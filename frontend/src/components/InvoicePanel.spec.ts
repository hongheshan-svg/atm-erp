import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { all, read } from '../api'
import { user } from '../session'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'
import InvoicePanel from './InvoicePanel.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))

const base = {
  direction: 'output', direction_label: '销项开票', invoice_type: 'vat_special', invoice_type_label: '增值税专票',
  invoice_date: '2026-11-20', tax_rate: '13.00', amount: '42500.00', tax_amount: '4889.38', partner: 1, partner_name: '甲客户',
  partner_tax_id: '', sale: 5, sale_code: 'XS2611', purchase: null, purchase_code: '', note: '', voided: false, void_reason: '',
}
const listing = {
  count: 2,
  summary: { active_count: 2, output_amount: '43500.00', output_tax: '4889.38', input_amount: '0.00', input_tax: '0.00', input_special_tax: '0.00', input_other_tax: '0.00', vat_net_estimate: '4889.38' },
  results: [
    { ...base, id: 1, invoice_number: 'INV-NODE', project: 9, project_code: 'ATM2611', project_name: '消声瓶组装', entry: 31, entry_title: '验收款', document: 77, document_name: 'inv-node.pdf' },
    { ...base, id: 2, invoice_number: 'INV-LOOSE', sale: null, sale_code: '', project: null, project_code: '', project_name: '', entry: null, entry_title: '', document: null, document_name: '' },
  ],
}

function mountPanel() {
  return mount(InvoicePanel, {
    global: {
      plugins: [ElementPlus],
      stubs: { RouterLink: RouterLinkStub, TransferTools: { props: ['resource', 'path'], template: '<div class="transfer" :data-resource="resource" :data-path="path" />' }, ActionDialog: { props: ['command'], template: '<div class="dialog" />' } },
    },
  })
}

beforeEach(() => { vi.resetAllMocks(); vi.mocked(read).mockResolvedValue(listing) })
afterEach(() => { user.value = null; document.body.innerHTML = '' })

it('发票按收款节点显示，附件可查看；只有关联项目的有效发票可上传附件', async () => {
  user.value = { id: 4, roles: ['finance'] }
  const wrapper = mountPanel()
  await flushPromises()

  const text = wrapper.get('.el-table__body').text()
  expect(text).toContain('节点 验收款')
  expect(text).toContain('inv-node.pdf')
  const buttons = wrapper.findAll('.el-table__body button').map(b => b.text())
  expect(buttons.filter(label => label === '更换附件')).toHaveLength(1)
  expect(buttons).not.toContain('上传附件')
  expect(wrapper.get('.transfer').attributes('data-resource')).toBe('invoices')
  expect(wrapper.get('.transfer').attributes('data-path')).toBe('/business/invoices/')

  vi.mocked(all).mockResolvedValue([{ id: 77, original_name: 'inv-node.pdf' }, { id: 78, original_name: 'other.pdf' }])
  await wrapper.findAll('.el-table__body button').find(b => b.text() === '更换附件')!.trigger('click')
  await flushPromises()
  expect(all).toHaveBeenCalledWith('/business/documents/', { project: 9, category: 'receipt' })
  const command = wrapper.getComponent(ActionDialog).props('command') as Command
  expect(command.path).toBe('/business/invoices/1/attach/')
  expect(command.fields[0]!.upload).toEqual({ context: { project: 9 }, category: 'receipt' })
  expect(command.initial).toEqual({ document: 77 })
  wrapper.unmount()
})

it('登记销项开票可选收款节点，节点下拉按所选项目收窄；进项收票不显示收款节点', async () => {
  user.value = { id: 4, roles: ['finance'] }
  const wrapper = mountPanel()
  await flushPromises()

  await wrapper.findAll('button').find(b => b.text() === '登记销项开票')!.trigger('click')
  const out = wrapper.getComponent(ActionDialog).props('command') as Command
  const entry = out.fields.find(field => field.key === 'entry')!
  expect(entry.remotePath).toBe('/business/entries/')
  expect(entry.remoteParams).toEqual({ kind: 'receivable' })
  const scoped = entry.remoteFilterFor!({ project: 9 })
  expect(scoped({ project: 9 })).toBe(true)
  expect(scoped({ project: 10 })).toBe(false)
  expect(entry.remoteFilterFor!({ project: 9 })).toBe(scoped)
  expect(entry.remoteFilterFor!({})({ project: 10 })).toBe(true)

  await wrapper.findAll('button').find(b => b.text() === '登记进项收票')!.trigger('click')
  const input = wrapper.getComponent(ActionDialog).props('command') as Command
  expect(input.fields.some(field => field.key === 'entry')).toBe(false)
  wrapper.unmount()
})

it('采购员只读：可看附件，不能上传附件或作废', async () => {
  user.value = { id: 6, roles: ['purchaser'] }
  const wrapper = mountPanel()
  await flushPromises()
  const labels = wrapper.findAll('button').map(b => b.text())
  expect(labels).toContain('inv-node.pdf')
  expect(labels).not.toContain('更换附件')
  expect(labels).not.toContain('登记销项开票')
  wrapper.unmount()
})

it('进项税额分开显示专票和普票，可按发票类型筛选', async () => {
  user.value = { id: 4, roles: ['finance'] }
  vi.mocked(read).mockResolvedValue({ ...listing, summary: { ...listing.summary, input_tax: '136.00', input_special_tax: '130.00', input_other_tax: '6.00' } })
  const wrapper = mountPanel()
  await flushPromises()
  const kpis = wrapper.get('.inv-kpis').text()
  expect(kpis).toContain('专票税额（可抵扣估算）¥ 130.00')
  expect(kpis).toContain('普票及其他税额（不计抵扣）¥ 6.00')
  await wrapper.get('select[aria-label="发票类型"]').setValue('vat_normal')
  await flushPromises()
  expect(read).toHaveBeenLastCalledWith('/business/invoices/', expect.objectContaining({ invoice_type: 'vat_normal' }))
  wrapper.unmount()
})
