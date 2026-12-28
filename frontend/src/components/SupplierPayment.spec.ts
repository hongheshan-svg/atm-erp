import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import { allocate, byDue } from '../utils/monthly-payment'
import SupplierPayment from './SupplierPayment.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
const order = (reconciliation: number, code: string, available: string, due: [string, string][]) => ({ reconciliation, purchase_code: code, project_name: '项目', available, due: due.map(([due_date, amount]) => ({ due_date, amount })) })
const info = {
  approved: '500.00', available: '500.00', paid: [], blocked: [], accounts: [],
  orders: [order(1, 'PO-1', '200.00', [['2026-11-30', '50.00'], ['2026-10-31', '150.00']].sort() as [string, string][]), order(2, 'PO-2', '300.00', [['2026-10-15', '300.00']])],
  banks: [{ id: 7, date: '2026-12-01', reference: 'B-7', account: '****0379', project: null, remaining: '300.00' }],
  bills: [{ id: 9, date: '2026-12-02', method: 'bank_acceptance', reference: 'N-9', project: null, remaining: '200.00' }],
}
const start = async (purchases?: number[]) => {
  const wrapper = mount(SupplierPayment, { props: { purchases, supplier: 3, month: '2026-12', name: '甲' }, global: { plugins: [ElementPlus], stubs: { ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' } } } })
  await flushPromises()
  await press(wrapper, '登记付款')
  return wrapper
}
type Panel = Awaited<ReturnType<typeof start>>
const press = async (wrapper: Panel, text: string) => { await wrapper.findAll('button').find(b => b.text() === text)!.trigger('click'); await flushPromises() }

beforeEach(() => { vi.resetAllMocks(); vi.mocked(read).mockResolvedValue(info); vi.mocked(write).mockResolvedValue({ paid_total: '500.00', methods: [], orders: 2 }) })

it('勾选一张 PO 付款时不将金额分给其他到期更早的采购单', async () => {
  vi.mocked(read).mockResolvedValue({ ...info, orders: info.orders.map(row => ({ ...row, purchase: 100 + row.reconciliation })) })
  const wrapper = await start([101])
  expect(wrapper.text()).toContain('已选采购单可付 200.00')
  expect(wrapper.find('[aria-label="PO-1 本次付款"]').exists()).toBe(true)
  expect(wrapper.find('[aria-label="PO-2 本次付款"]').exists()).toBe(false)
  wrapper.unmount()
})

it('按收货批次的到期先后分配，不够时后到期的先留着', () => {
  expect(allocate(info.orders, 48000n)).toEqual({ 1: '180.00', 2: '300.00' })
  expect(allocate(info.orders, 31000n)).toEqual({ 1: '10.00', 2: '300.00' })
  expect(byDue(info.orders).map(row => row.reconciliation)).toEqual([2, 1])
})

it('选已有流水和票据，各付一部分，一次提交', async () => {
  const wrapper = await start()
  await wrapper.findAll('.pay-line select')[1]!.setValue('7')
  expect((wrapper.get('.pay-line input').element as HTMLInputElement).value).toBe('300.00')
  await press(wrapper, '再加一种方式')
  await wrapper.findAll('.pay-line')[1]!.findAll('select')[1]!.setValue('9')
  expect(wrapper.get('.pay-total').text()).toContain('付后还欠 0.00 元')
  await press(wrapper, '确认登记')
  expect(vi.mocked(write).mock.calls[0]![1]).toEqual({
    supplier: 3, month: '2026-12',
    payments: [{ method: 'bank', amount: '300.00', bank: 7 }, { method: 'bank_acceptance', amount: '200.00', bill: 9 }],
    orders: [{ reconciliation: 2, amount: '300.00' }, { reconciliation: 1, amount: '200.00' }],
  })
  expect(wrapper.emitted('saved')).toHaveLength(1)
})

it('缺流水号、超额、分配不平都先拦下；手工改过的分配不会被覆盖', async () => {
  const wrapper = await start()
  await press(wrapper, '确认登记')
  expect(wrapper.text()).toContain('请填写付款账户和银行流水号')
  await wrapper.get('.pay-line select').setValue('cash')
  const amount = wrapper.get('.pay-line input')
  await amount.setValue('600')
  await press(wrapper, '确认登记')
  expect(wrapper.text()).toContain('合计超过还可以付的')
  await amount.setValue('100')
  const parts = () => wrapper.findAll('.pay-orders input').map(input => (input.element as HTMLInputElement).value)
  expect(parts()).toEqual(['100.00', '0.00'])
  await wrapper.findAll('.pay-orders input')[1]!.setValue('60')
  await press(wrapper, '确认登记')
  expect(wrapper.text()).toContain('不一致')
  await amount.setValue('160')
  expect(parts()).toEqual(['100.00', '60'])
  expect(write).not.toHaveBeenCalled()
})

it('网络中断后原样再点一次用同一个标识，改了内容就换新的', async () => {
  vi.mocked(write).mockRejectedValue(new Error('网络中断'))
  const wrapper = await start()
  await wrapper.get('.pay-line select').setValue('cash')
  await press(wrapper, '确认登记')
  await press(wrapper, '确认登记')
  await wrapper.get('.pay-line input').setValue('100')
  await press(wrapper, '确认登记')
  const keys = vi.mocked(write).mock.calls.map(call => call[2])
  expect(keys[0]).toBe(keys[1])
  expect(keys[2]).not.toBe(keys[1])
})

it('没有确认过对账时不显示', async () => {
  vi.mocked(read).mockResolvedValue({ ...info, approved: '0.00', orders: [] })
  const wrapper = mount(SupplierPayment, { props: { supplier: 3, month: '2026-12', name: '甲' }, global: { plugins: [ElementPlus] } })
  await flushPromises()
  expect(wrapper.find('section').exists()).toBe(false)
})

const upload = async (wrapper: Panel, ...names: string[]) => {
  const input = wrapper.get('input[type=file]')
  Object.defineProperty(input.element, 'files', { configurable: true, value: names.map(name => new File(['x'], name, { type: 'application/pdf' })) })
  await input.trigger('change')
  await flushPromises()
}
const found = (extra = {}) => ({ method: 'bank', amount: '300.00', date: '2026-12-01', account: '6222', reference: 'F-1', warnings: [], ...extra })

it('上传凭证替换空白行并填好，重复的不再添加，识别结果不会自动提交', async () => {
  vi.mocked(read).mockImplementation(async path => path.endsWith('/read/') ? { ready: true, documents: true } : info)
  const wrapper = await start()
  vi.mocked(write).mockResolvedValueOnce({ lines: [found({ warnings: ['收款户名不一致'] })], skipped: [] })
    .mockResolvedValueOnce({ lines: [found(), found({ method: 'bank_acceptance', amount: '200.00', reference: '', source: 9 })], skipped: ['银行转账 5：交易失败'] })
    .mockRejectedValueOnce(new Error('看不清'))
  await upload(wrapper, 'a.pdf', 'b.pdf', 'c.pdf')
  expect(wrapper.findAll('.pay-line')).toHaveLength(2)
  expect(wrapper.findAll('.pay-line')[0]!.text()).toContain('收款户名不一致')
  expect((wrapper.findAll('.pay-line')[1]!.findAll('select')[1]!.element as HTMLSelectElement).value).toBe('9')
  for (const text of ['b.pdf：银行转账 5：交易失败', '没有重复添加', 'c.pdf：', '付后还欠 0.00 元']) expect(wrapper.text()).toContain(text)
  expect(vi.mocked(write).mock.calls.every(call => String(call[0]).endsWith('/read/'))).toBe(true)
  await press(wrapper, '确认登记')
  expect((vi.mocked(write).mock.calls.at(-1)![1] as any).payments).toEqual([
    { method: 'bank', amount: '300.00', date: '2026-12-01', account: '6222', reference: 'F-1' },
    { method: 'bank_acceptance', amount: '200.00', bill: 9 },
  ])
})

it('手工填过的行不会被识别结果替换；AI 没启用时不显示上传', async () => {
  const off = await start()
  expect(off.find('input[type=file]').exists()).toBe(false)
  vi.mocked(read).mockImplementation(async path => path.endsWith('/read/') ? { ready: true, documents: true } : info)
  const wrapper = await start()
  await wrapper.get('.pay-line input').setValue('50')
  vi.mocked(write).mockResolvedValueOnce({ lines: [found()], skipped: [] })
  await upload(wrapper, 'a.pdf')
  expect(wrapper.findAll('.pay-line')).toHaveLength(2)
})
