import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import InvoicePurchaseDialog from './InvoicePurchaseDialog.vue'
import { read, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const invoice = { id: 7, invoice_number: '2695', direction_label: '进项收票', partner_name: '虚构五金', amount: '13090.00' }
const order = (id: number, uninvoiced: string, values = {}) => ({
  id, code: `PO${id}`, original_po: `PO${id}`, project_code: `P${id}`, project_name: '装配线', order_date: '2026-11-01',
  amount: uninvoiced, uninvoiced, linked: false, ...values,
})
const open = async (rows: unknown[]) => {
  vi.mocked(read).mockResolvedValue({ results: rows })
  const wrapper = mount(InvoicePurchaseDialog, { props: { invoice }, global: { plugins: [ElementPlus], stubs: {
    ElDialog: { template: '<section><slot /><slot name="footer" /></section>' },
  } } })
  await flushPromises()
  return wrapper
}
const box = (wrapper: any, code: string) => wrapper.get(`input[aria-label="选择 ${code}"]`)
const confirm = (wrapper: any) => wrapper.findAll('button').find((item: any) => item.text().startsWith('确认关联'))!
beforeEach(() => vi.clearAllMocks())

it('勾选几张采购单，按未收票金额带出，合计等于票面才能提交', async () => {
  vi.mocked(write).mockResolvedValue({ count: 1 })
  const wrapper = await open([order(1, '8000.10'), order(2, '5089.90'), order(3, '900.00')])
  expect(read).toHaveBeenCalledWith('/business/invoices/7/purchases/')
  await box(wrapper, 'PO1').trigger('change')
  await box(wrapper, 'PO2').trigger('change')
  expect((wrapper.get('input[aria-label="PO1 金额"]').element as HTMLInputElement).value).toBe('8000.10')
  await wrapper.get('input[aria-label="PO2 金额"]').setValue('5000')
  expect(wrapper.text()).toContain('还差 ¥ 89.90')
  expect(confirm(wrapper).attributes('disabled')).toBeDefined()
  await wrapper.get('input[aria-label="PO2 金额"]').setValue('5089.90')
  await confirm(wrapper).trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/invoices/match/', { links: [{ invoice: 7, allocations: [
    { purchase: 1, amount: '8000.10' }, { purchase: 2, amount: '5089.90' },
  ] }] }, expect.any(String))
  expect(wrapper.emitted('saved')).toHaveLength(1)
})

it('只选一张时按整张票关联，原来关联的默认勾上', async () => {
  const wrapper = await open([order(1, '13090.00', { linked: true }), order(2, '100.00')])
  expect((box(wrapper, 'PO1').element as HTMLInputElement).checked).toBe(true)
  await confirm(wrapper).trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/invoices/match/', { links: [{ invoice: 7, purchase: 1 }] }, expect.any(String))
})

it('已收完票的默认不列出，粘贴几个单号可以一起找出来；超出未收票只提醒', async () => {
  const wrapper = await open([order(1, '100.00'), order(2, '200.00'), order(3, '0.00')])
  expect(wrapper.find('input[aria-label="选择 PO3"]').exists()).toBe(false)
  await wrapper.get('input[type="search"]').setValue('po1，PO3')
  expect(wrapper.find('input[aria-label="选择 PO2"]').exists()).toBe(false)
  await box(wrapper, 'PO1').trigger('change')
  await box(wrapper, 'PO3').trigger('change')
  await wrapper.get('input[aria-label="PO3 金额"]').setValue('12990')
  expect(wrapper.text()).toContain('PO3 超过未收票金额')
  expect(confirm(wrapper).attributes('disabled')).toBeUndefined()
})
