import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, shallowMount } from '@vue/test-utils'
import InvoiceMatchDialog from './InvoiceMatchDialog.vue'
import { download, read, write } from '../api'
import { user } from '../session'

vi.mock('../api', () => ({ download: vi.fn(), read: vi.fn(), write: vi.fn() }))

const results = [
  { invoice: 1, direction: 'output', direction_label: '销项开票', invoice_number: 'A1', amount: '100', target: 8, target_code: 'SO8', entry: 5, basis: '金额一致' },
  { invoice: 2, direction: 'input', direction_label: '进项收票', invoice_number: 'B2', amount: '50', target: 9, target_code: 'PO9', entry: null, basis: '备注中写有单号' },
]
const mount = () => shallowMount(InvoiceMatchDialog, { props: { modelValue: true }, global: { stubs: {
  ElDialog: { template: '<section><slot /><slot name="footer" /></section>' },
  ElButton: { props: ['disabled'], emits: ['click'], template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>' },
  RouterLink: { props: ['to'], template: '<a :data-focus="to.query.focus"><slot /></a>' },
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

it('已核付原件只读复用，有历史冲突时展开提醒且不提供二次转费用', async () => {
  vi.mocked(read).mockResolvedValue({ results: [], unmatched: [], claim_review: [
    { invoice: 1, invoice_number: '00000000000000000004', claim: 'BX0002', project_cost: true, amount: '33.00', conflict: true },
  ] })
  const wrapper = mount()
  await flushPromises()
  expect(wrapper.get('details').attributes('open')).toBeDefined()
  expect(wrapper.get('summary').text()).toContain('1 张还有其他入账依据')
  expect(wrapper.text()).toContain('BX0002 · 项目费用')
  expect(wrapper.find('input[type="checkbox"]').exists()).toBe(false)
  expect(wrapper.text()).not.toContain('AI 智能归属')
  expect(write).not.toHaveBeenCalled()
})

it('合报逐票核对，缺票展示完整号码，已核付合计只显示一次', async () => {
  vi.mocked(read).mockResolvedValue({ results: [], unmatched: [], claim_review: [
    { invoice: 10, invoice_number: '00000000000000000010', invoice_date: '2026-01-01', claim: 'BX-10', claim_amount: '50.50', amount: '20.00' },
    { invoice: 11, invoice_number: '00000000000000000011', invoice_date: '2026-01-03', claim: 'BX-10', claim_amount: '50.50', amount: '30.50' },
  ], claim_issues: [{ claim: 'BX-11', count: 2, missing: ['00000000000000000002'], reason: '进项台账尚未收齐整组发票' }] })
  const wrapper = mount()
  await flushPromises()
  const cards = wrapper.findAll('article')
  expect(cards).toHaveLength(2)
  expect(cards[0]!.text()).toContain('缺少 1 张 · 00000000000000000002')
  expect(cards[1]!.text()).toContain('2 张 · 核付 ¥ 50.50')
  expect(cards[1]!.text()).toContain('2026-01-03')
  expect(write).not.toHaveBeenCalled()
})

it('切换财务账号时关闭历史发票预览并丢弃已返回的明细', async () => {
  user.value = { id: 1, roles: ['finance'] }
  vi.mocked(read).mockResolvedValue({ results, unmatched: [{ invoice: 7, invoice_number: 'PAST-7', amount: '100' }], claim_review: [{ invoice: 99, claim: 'BX-99', amount: '25' }] })
  const wrapper = mount()
  await flushPromises()
  expect(wrapper.text()).toContain('BX-99')
  expect(wrapper.text()).toContain('PAST-7')
  user.value = { id: 2, roles: ['finance'] }
  await flushPromises()
  expect(wrapper.emitted('update:modelValue')).toContainEqual([false])
  expect(wrapper.text()).not.toContain('PAST-7')
  expect(wrapper.text()).not.toContain('BX-99')
  wrapper.unmount()
})

it('按流水状态交叉筛选，只有唯一流水才给出原记录入口', async () => {
  vi.mocked(read).mockResolvedValue({ results: [], unmatched: [
    { ...results[0], category: '额度不足', funds: { status: '部分核销', label: '流水剩余 ¥20.00', bank: 34 } },
    { ...results[1], category: '缺少原单', funds: { status: '多笔待核', label: '请核对原件' } },
    { invoice: 9, invoice_number: 'NONE', amount: '90' },
  ] })
  const wrapper = mount()
  await flushPromises()
  const filter = wrapper.get('[aria-label="银行流水线索"]')
  await filter.setValue('部分核销')
  expect(wrapper.get('article').text()).toContain('流水剩余 ¥20.00')
  expect(wrapper.get('a').attributes('data-focus')).toBe('34')
  await wrapper.get('[aria-label="待核原因"]').setValue('缺少原单')
  expect(wrapper.text()).toContain('显示 0 张')
  await filter.setValue('多笔待核')
  expect(wrapper.get('article').text()).toContain('请核对原件')
  expect(wrapper.find('a').exists()).toBe(false)
  expect(write).not.toHaveBeenCalled()
})

it('部分核销展示原单、项目和已有票提示，可直接按原单或项目找出发票', async () => {
  vi.mocked(read).mockResolvedValue({ results: [], unmatched: [
    { ...results[0], category: '流水分配待核', funds: { bank: 52, status: '部分核销', label: '部分核销', applied: '80.00', distributions: [
      { match: 10, order: 'PO-TEST-77', project: 'A2614', payment: 17, amount: '50.00', has_invoice: true },
      { match: 11, order: 'PO-TEST-78', project: 'A2615', payment: 21, amount: '30.00' },
    ] } },
    { ...results[1], category: '缺少原单' },
  ] })
  const wrapper = mount()
  await flushPromises()
  for (const name of ['po-test-78', 'A2614']) {
    await wrapper.get('[aria-label="搜索待核发票"]').setValue(name)
    expect(wrapper.findAll('article')).toHaveLength(1)
    const details = wrapper.get('article details')
    expect(details.text()).toContain('2 笔收付款分配')
    expect(details.text()).toContain('收付款 #17')
    expect(details.text()).toContain('原款项已有发票')
    expect(details.text()).toContain('PO-TEST-78')
  }
  expect(write).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('按供应商和票面 PO 聚合，跨单只显示一次，保留锁账提示', async () => {
  const base = { ...results[0], partner: 5, missing_pos: ['PO26030100'], po_status: { PO26030100: '待批准' } }
  vi.mocked(read).mockResolvedValue({ results: [], unmatched: [
    { ...base, invoice: 61, invoice_number: 'INV61', category: '已锁账' },
    { ...base, invoice: 62, invoice_number: 'INV62', missing_pos: ['PO26030100', 'PO26030101'] },
    { ...base, invoice: 63, invoice_number: 'INV63', partner: 9, partner_name: '另一家' },
  ] })
  const wrapper = mount()
  await flushPromises()
  const select = wrapper.get('[aria-label="按待查采购单筛选"]')
  expect(select.text()).toContain('3 组')
  expect(select.text()).toContain('2 张')
  await select.setValue('5:PO26030100')
  expect(wrapper.findAll('article')).toHaveLength(2)
  expect(wrapper.text()).toContain('已锁账')
  expect(wrapper.text()).toContain('待批准')
  expect(wrapper.text()).not.toContain('INV63')
  await wrapper.get('[aria-label="搜索待核发票"]').setValue('po26030101')
  expect(wrapper.findAll('article')).toHaveLength(1)
  expect(wrapper.get('article').text()).toContain('INV62')
  expect(write).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('按原因和往来单位筛选待核票，导出时由服务端重查全表', async () => {
  vi.mocked(read).mockResolvedValue({ results: [], unmatched: [
    { ...results[0], category: '额度不足', partner_name: '甲公司', orders: 1, available: '60.00', gap: '40.00', action_hint: '请核对原合同' },
    { ...results[1], category: '缺少原单', partner_name: '乙公司', orders: 0, available: '0.00', gap: '50.00' },
  ] })
  const wrapper = mount()
  await flushPromises()
  expect(wrapper.text()).toContain('额度不足（1）')
  await wrapper.get('[aria-label="待核原因"]').setValue('额度不足')
  expect(wrapper.text()).toContain('请核对原合同')
  expect(wrapper.text()).toContain('40.00')
  expect(wrapper.text()).not.toContain('乙公司')
  const keyword = wrapper.get('[aria-label="搜索待核发票"]')
  await keyword.setValue('乙公司')
  expect(wrapper.text()).toContain('显示 0 张')
  await wrapper.get('[aria-label="待核原因"]').setValue('')
  expect(wrapper.text()).toContain('乙公司')
  expect(wrapper.text()).not.toContain('甲公司')
  await wrapper.findAll('button').find(b => b.text().includes('导出全部待核'))!.trigger('click')
  await flushPromises()
  expect(download).toHaveBeenCalledWith('/business/invoices/match/', '发票待核清单.xlsx', { file_format: 'xlsx' })
  expect(write).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('没有可交给模型的发票时解释原因，不要求财务重复分析', async () => {
  const unmatched = [{ invoice: 9, category: '已锁账', invoice_number: 'LOCK', amount: '1' }]
  vi.mocked(read).mockResolvedValue({ results: [], unmatched })
  vi.mocked(write).mockResolvedValue({ results: [], unmatched, ai: { submitted: [], ready: true, pending: 0, retry: 0 } })
  const wrapper = mount()
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text().includes('AI 智能归属'))!.trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('没有可送模型的候选')
  expect(wrapper.text()).not.toContain('继续分析未完成项')
  wrapper.unmount()
})
