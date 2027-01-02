import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import AutoRules from './AutoRules.vue'
import AutoRecords from './AutoRecords.vue'
import { read, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const rule = {
  name: 'purchase', label: '小额采购自动批准', brief: '限额以内自动批准', about: '单价不高于协议价', actor_label: '以谁的名义批准', enabled: false, actor: null, problem: '',
  options: [{ name: 'order_limit', label: '单张限额（元）', kind: 'amount', value: '2000.00' }],
  candidates: [{ id: 1, name: '管理员' }, { id: 7, name: '李经理' }], suggested: 7, done: 3, left: 1,
}
const global = { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' } } }

beforeEach(() => { vi.clearAllMocks(); vi.mocked(write).mockResolvedValue({}) })

it('列出还差什么，并能直接去补', async () => {
  vi.mocked(read).mockResolvedValue({ rules: [], gaps: [{ title: '没有配置公司邮箱', effect: '订单不能自动发', link: '/settings?section=company' }] })
  const wrapper = mount(AutoRules, { global })
  await flushPromises()
  expect(wrapper.get('[aria-label="还差什么"]').text()).toContain('没有配置公司邮箱（订单不能自动发）')
})

it('写明不会办什么，保存时提交名义和限额', async () => {
  vi.mocked(read).mockResolvedValue({ rules: [rule] })
  const wrapper = mount(AutoRules, { global })
  await flushPromises()
  expect(wrapper.text()).toContain('付款、改收款账号、选供应商、签约、收发货和验收不在这里')
  expect(wrapper.find('form').exists()).toBe(false)
  await wrapper.get('input[aria-label="启用小额采购自动批准"]').setValue(true)
  expect(write).not.toHaveBeenCalled()
  expect((wrapper.get('select').element as HTMLSelectElement).value).toBe('7')
  await wrapper.get('.auto-amount').setValue('800')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/auto-rules/purchase/', { enabled: true, actor: 7, options: { order_limit: '800' } }, expect.any(String))
  // 关掉即时生效，不带没保存的改动。
  vi.mocked(read).mockResolvedValue({ rules: [{ ...rule, enabled: true, actor: 7 }] })
  const running = mount(AutoRules, { global })
  await flushPromises()
  expect(running.text()).toContain('李经理 · 单张限额 2000.00 元 · 已自动办 3 件 · 留给人 1 件')
  await running.get('input[aria-label="启用小额采购自动批准"]').setValue(false)
  await flushPromises()
  expect(write).toHaveBeenLastCalledWith('/business/auto-rules/purchase/', { enabled: false, actor: 7, options: { order_limit: '2000.00' } }, expect.any(String))
})

it('工作台先列留给人的并写明原因，没有内容时不显示', async () => {
  const row = { rule: 'purchase', rule_label: '小额采购自动批准', link: '/purchases?focus=1', at: '2026-09-30T01:00:00Z' }
  vi.mocked(read).mockResolvedValue({ results: [
    { ...row, id: 1, done: false, title: 'PO-1', detail: '没有自动批准：第一次向这家供应商采购。' },
    { ...row, id: 2, done: true, title: 'PO-2', detail: '已自动批准，500.00 元。' },
  ] })
  const wrapper = mount(AutoRecords, { global })
  await flushPromises()
  expect(wrapper.get('h2').text()).toBe('自动办理（1 件留给人）')
  expect(wrapper.text()).toContain('第一次向这家供应商采购')
  vi.mocked(read).mockResolvedValue({ results: [] })
  const empty = mount(AutoRecords, { global })
  await flushPromises()
  expect(empty.find('section').exists()).toBe(false)
})

it('按建议改期前列出每一项的新旧日期，失败时写明原因', async () => {
  const row = { id: 9, rule: 'delay', rule_label: '来料推迟自动预警', done: false, title: 'P-1 来料推迟', detail: '最多晚 7 天。', link: '/projects/1', at: '2026-09-30T01:00:00Z',
    apply_label: '按建议改期', proposal: [{ label: '安装', before: '2026-10-12', after: '2026-10-19' }] }
  vi.mocked(read).mockResolvedValue({ results: [row] })
  vi.mocked(write).mockRejectedValueOnce(new Error('任务已经改过')).mockResolvedValueOnce({ detail: '已把 1 项任务顺延。' })
  const wrapper = mount(AutoRecords, { global })
  await flushPromises()
  expect(wrapper.text()).toContain('安装：2026-10-12 → 2026-10-19')
  await wrapper.get('.auto-actions button').trigger('click')
  await flushPromises()
  expect(wrapper.find('[role="alert"]').exists()).toBe(true)
  await wrapper.get('.auto-actions button').trigger('click')
  await flushPromises()
  expect(write).toHaveBeenLastCalledWith('/business/auto-records/9/apply/', {}, expect.any(String))
  expect(wrapper.find('[role="alert"]').exists()).toBe(false)
})

it('一次启用只含岗位上只有一个人的规则，先确认清单', async () => {
  const many = { ...rule, name: 'claim', label: '小额报销', suggested: null }
  vi.mocked(read).mockResolvedValue({ rules: [rule, { ...rule, name: 'plan', label: '排计划' }, many] })
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockResolvedValueOnce('confirm' as never)
  const wrapper = mount(AutoRules, { global })
  await flushPromises()
  const button = wrapper.findAll('button').find(b => b.text().includes('一次启用 2 条'))!
  await button.trigger('click')
  await flushPromises()
  expect(write).not.toHaveBeenCalled()
  await button.trigger('click')
  await flushPromises()
  expect(confirm.mock.calls[0]![0]).toContain('小额采购自动批准：李经理，单张限额（元） 2000.00')
  expect(vi.mocked(write).mock.calls.map(call => call[0])).toEqual(['/business/auto-rules/purchase/', '/business/auto-rules/plan/'])
})

it('仅试算历史发票不启用规则，外发和历史范围须分开选择', async () => {
  const config = { ...rule, name: 'invoice_filing', label: '发票自动归单', suggested: null, last_analysis: { time: '2026-12-10 16:00', requested: 4, received: 3, offered: 2, failed: false }, options: [
    { name: 'history', label: '包含历史', kind: 'bool', value: false },
    { name: 'assist', label: '主动分析', kind: 'bool', value: false },
  ] }
  vi.mocked(read).mockResolvedValue({ rules: [config] })
  const wrapper = mount(AutoRules, { global })
  await flushPromises()
  await wrapper.get('[aria-label="启用发票自动归单"]').setValue(true)
  vi.mocked(read).mockResolvedValueOnce({ count: 2, ready: 1, results: [
    { ready: true, invoice_number: 'TEST-1', target_code: 'PO1234', amount: '100.00' },
    { ready: false, invoice_number: 'TEST-2', reason: '需核对原件' },
  ] })
  await wrapper.findAll('button').find(b => b.text() === '试算全部未关联票')!.trigger('click')
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/auto-rules/', { preview: 'invoice_filing' })
  expect(wrapper.text()).toContain('PO1234')
  expect(wrapper.text()).toContain('需核对原件')
  expect(wrapper.text()).toContain('请求分析 4 张，返回 3 张，列入核对卡 2 张')
  expect(write).not.toHaveBeenCalled()
  await wrapper.get('select').setValue('7')
  const inputs = wrapper.findAll('form input')
  await inputs[0]!.setValue(true)
  expect(wrapper.text()).not.toContain('可能产生费用')
  await inputs[1]!.setValue(true)
  expect(wrapper.text()).toContain('发送范围包含历史')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/auto-rules/invoice_filing/', { enabled: true, actor: 7, options: { history: true, assist: true } }, expect.any(String))
  wrapper.unmount()
})

it('每日资金分析写明候选范围，主动选择历史后才能包含存量流水', async () => {
  const config = { ...rule, name: 'fund_review', label: '每日 AI 资金对账', suggested: null,
    options: [{ name: 'history', label: '包含历史', kind: 'bool', value: false }],
    last_analysis: { time: '2027-01-02 16:00', requested: 15, received: 4, offered: 2, failed: false } }
  vi.mocked(read).mockResolvedValue({ rules: [config] })
  const wrapper = mount(AutoRules, { global })
  await flushPromises()
  await wrapper.get('[aria-label="启用每日 AI 资金对账"]').setValue(true)
  expect(wrapper.text()).toContain('候选可含历史业务单据')
  expect(wrapper.text()).toContain('通过校验 4 笔，列入核对卡 2 笔')
  expect(wrapper.text()).not.toContain('发送范围包含历史未匹配流水和承兑')
  await wrapper.get('form select').setValue('7')
  await wrapper.get('form input[type="checkbox"]').setValue(true)
  expect(wrapper.text()).toContain('发送范围包含历史未匹配流水和承兑')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/auto-rules/fund_review/', { enabled: true, actor: 7, options: { history: true } }, expect.any(String))
})

it('同单多票单独选择后可试算，关闭后清掉旧结果，不会启用历史或外发', async () => {
  const config = { ...rule, name: 'invoice_filing', label: '发票自动归单', suggested: null, options: [
    { name: 'grouped', label: '同单多票', kind: 'bool', value: false },
  ] }
  vi.mocked(read).mockResolvedValue({ rules: [config] })
  const wrapper = mount(AutoRules, { global })
  await flushPromises()
  await wrapper.get('[aria-label="启用发票自动归单"]').setValue(true)
  await wrapper.get('form input').setValue(true)
  expect(wrapper.text()).toContain('有一张不符')
  vi.mocked(read).mockResolvedValueOnce({ count: 2, ready: 2, grouped: true, batches: 1, results: [] })
  await wrapper.findAll('button').find(b => b.text() === '试算全部未关联票')!.trigger('click')
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/auto-rules/', { preview: 'invoice_filing', grouped: '1' })
  expect(wrapper.text()).toContain('1 组同单多票符合条件')
  expect(write).not.toHaveBeenCalled()
  await wrapper.get('form input').setValue(false)
  expect(wrapper.find('.filing-sample').exists()).toBe(false)
  await wrapper.get('form input').setValue(true)
  await wrapper.get('select').setValue('7')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/auto-rules/invoice_filing/', { enabled: true, actor: 7, options: { grouped: true } }, expect.any(String))
  wrapper.unmount()
})

it('按采购账期试算只提交当前选项，取消后清空旧结果', async () => {
  const config = { ...rule, name: 'invoice_filing', label: '发票自动归单', suggested: null, options: [
    { name: 'monthly', label: '按账期', kind: 'bool', value: false },
    { name: 'history', label: '包含历史', kind: 'bool', value: false },
  ] }
  vi.mocked(read).mockResolvedValue({ rules: [config] })
  const wrapper = mount(AutoRules, { global })
  await flushPromises()
  await wrapper.get('[aria-label="启用发票自动归单"]').setValue(true)
  await wrapper.get('form input').setValue(true)
  expect(wrapper.text()).toContain('完整年月')
  vi.mocked(read).mockResolvedValueOnce({ count: 3, ready: 2, monthly: true, by_month: 1, results: [] })
  await wrapper.findAll('button').find(b => b.text() === '试算全部未关联票')!.trigger('click')
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/auto-rules/', { preview: 'invoice_filing', monthly: '1' })
  expect(wrapper.text()).toContain('1 张可按已复核采购账期归单')
  expect(write).not.toHaveBeenCalled()
  await wrapper.get('form input').setValue(false)
  expect(wrapper.find('.filing-sample').exists()).toBe(false)
  wrapper.unmount()
})

it('已核销凭证追溯独立试算，调整开关后清除过期预览，不连带启用历史和模型', async () => {
  const config = { ...rule, name: 'invoice_filing', label: '发票自动归单', suggested: null, options: [
    { name: 'settled', label: '凭证追溯', kind: 'bool', value: false },
    { name: 'history', label: '包含历史', kind: 'bool', value: false },
    { name: 'assist', label: '模型建议', kind: 'bool', value: false },
  ] }
  vi.mocked(read).mockResolvedValue({ rules: [config] })
  const wrapper = mount(AutoRules, { global })
  await flushPromises()
  await wrapper.get('[aria-label="启用发票自动归单"]').setValue(true)
  await wrapper.get('form input').setValue(true)
  expect(wrapper.text()).toContain('20 位发票号')
  vi.mocked(read).mockResolvedValueOnce({ count: 3, ready: 2, settled: true, verified: 1, results: [] })
  await wrapper.findAll('button').find(b => b.text() === '试算全部未关联票')!.trigger('click')
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/auto-rules/', { preview: 'invoice_filing', settled: '1' })
  expect(wrapper.text()).toContain('1 张可按已核销凭证追溯原单')
  expect(write).not.toHaveBeenCalled()
  await wrapper.get('form input').setValue(false)
  expect(wrapper.find('.filing-sample').exists()).toBe(false)
  await wrapper.get('form input').setValue(true)
  await wrapper.get('select').setValue('7')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/auto-rules/invoice_filing/', {
    enabled: true, actor: 7, options: { settled: true, history: false, assist: false },
  }, expect.any(String))
  wrapper.unmount()
})
