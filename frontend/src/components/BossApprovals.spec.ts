import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, expect, it, vi } from 'vitest'
import { read, write } from '../api'
import { installElementPlus } from '../plugins/elementPlus'
import BossApprovals from './BossApprovals.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
const row = { id: 5, kind_label: '供应商付款', title: '某供应商 2026-12 月结', payee: '某供应商', amount: '2500.00', status: 'pending', status_label: '待总经理审批', paid: false, note: '', requested_by: '财务', requested_at: '2026-12-01T00:00:00Z', decided_by: '', decided_at: null, detail: '', lines: [{ entry: 1, title: '货款', project: 'P1 项目', purchase_code: 'PO-1', amount: '2500.00' }], can_decide: true, reason_required: false, can_resubmit: false }
beforeEach(() => vi.resetAllMocks())
async function render(results: object[], extra = {}) {
  vi.mocked(read).mockResolvedValue({ line: '2000.00', can_sweep: false, results, ...extra })
  const wrapper = mount(BossApprovals, { props: { revision: 0 }, global: { plugins: [{ install: installElementPlus }] } })
  await flushPromises()
  const press = async (text: string) => { await wrapper.findAll('button').find(button => button.text() === text)!.trigger('click'); await flushPromises() }
  return { wrapper, press }
}

it('总经理直接批准；不批准要写原因', async () => {
  vi.mocked(write).mockResolvedValue({})
  const { wrapper, press } = await render([row])
  expect(wrapper.text()).toContain('PO-1 · P1 项目 · 2,500.00 元')
  await press('不批准')
  expect(write).not.toHaveBeenCalled()
  expect(wrapper.text()).toContain('请写明不批准的原因')
  await press('批准')
  expect(write).toHaveBeenCalledWith('/business/boss-approvals/5/approve/', {}, expect.any(String))
  expect(wrapper.emitted('changed')).toHaveLength(1)
})

it('需要填写审批原因时拦截提交，补批写明钱已付出', async () => {
  const { wrapper, press } = await render([{ ...row, reason_required: true, paid: true }])
  expect(wrapper.text()).toContain('现在是补批')
  await press('批准')
  expect(write).not.toHaveBeenCalled()
  expect(wrapper.text()).toContain('请写明审批原因')
})

it('财务可以补提和重新提交，不能批', async () => {
  vi.mocked(write).mockResolvedValue({ created: 2 })
  const { wrapper, press } = await render([{ ...row, status: 'rejected', status_label: '未批准', can_decide: false, can_resubmit: true }], { can_sweep: true })
  expect(wrapper.findAll('button').map(button => button.text())).toEqual(['申请其他支出', '补提审批', '重新提交'])
  await press('补提审批')
  expect(write).toHaveBeenCalledWith('/business/boss-approvals/', {}, expect.any(String))
  await wrapper.get('input').setValue('价格已重谈')
  await press('重新提交')
  expect(write).toHaveBeenLastCalledWith('/business/boss-approvals/5/resubmit/', { reason: '价格已重谈' }, expect.any(String))
})

it('财务申请借款等其他支出', async () => {
  vi.mocked(write).mockResolvedValue({ id: 1 })
  const { wrapper, press } = await render([], { can_sweep: true })
  await press('申请其他支出')
  const form = wrapper.get('form')
  await form.trigger('submit')
  expect(write).not.toHaveBeenCalled()
  const inputs = form.findAll('input')
  for (const [index, value] of ['员工借款', '王小明', '3000'].entries()) await inputs[index]!.setValue(value)
  await form.trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/boss-approvals/', { kind: 'other', title: '员工借款', payee: '王小明', amount: '3000' }, expect.any(String))
  expect(wrapper.find('form').exists()).toBe(false)
})

it('没启用时告诉人去哪里设置', async () => {
  expect((await render([], { line: null })).wrapper.text()).toContain('设置 → 审批与管控')
})
