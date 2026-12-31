import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, expect, it, vi } from 'vitest'
import { read, write } from '../api'
import PartnerBankChanges from './PartnerBankChanges.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
const row = { id: 5, partner_name: '某供应商', partner_code: 'S1', old_bank_name: '甲行', old_bank_account: '111', new_bank_name: '乙行', new_bank_account: '999', contact: '老王', phone: '138', phone_changed: true, requested_by: '采购员', requested_at: '2026-07-01T00:00:00Z', can_decide: true, can_cancel: false }
beforeEach(() => vi.resetAllMocks())
async function render(rows: object[]) {
  vi.mocked(read).mockResolvedValue({ results: rows })
  const wrapper = mount(PartnerBankChanges, { props: { revision: 0 }, global: { plugins: [ElementPlus] } })
  await flushPromises()
  return wrapper
}

it('写明核实情况后才能启用新账号', async () => {
  const wrapper = await render([row])
  expect(wrapper.text()).toContain('近 90 天内改过')
  const confirm = wrapper.findAll('button').find(button => button.text() === '已核实，启用新账号')!
  await confirm.trigger('click')
  expect(write).not.toHaveBeenCalled()
  await wrapper.get('article input:not([type="checkbox"])').setValue('打 138 核实')
  await confirm.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/partner-bank-changes/5/confirm/', { note: '打 138 核实' }, expect.any(String))
  expect(wrapper.emitted('changed')).toHaveLength(1)
})

it('支持全选可核实供应商并批量确认或驳回（跳过不可自审项）', async () => {
  const row2 = { ...row, id: 6, partner_name: '乙供应商', partner_code: 'S2' }
  const ownRow = { ...row, id: 7, partner_name: '本人登记供应商', partner_code: 'S3', can_decide: false, can_cancel: true }
  const wrapper = await render([row, row2, ownRow])

  // 全选只勾选可核实的 2 条，不会选中本人登记的项。
  const selectAll = wrapper.get('input[aria-label="全选当前可核实供应商"]')
  await selectAll.setValue(true)
  const batchConfirm = wrapper.findAll('button').find(b => b.text().includes('批量已核实，启用新账号'))!
  expect(batchConfirm.text()).toContain('2')

  // 未填批量核实说明时拦截不发请求。
  await batchConfirm.trigger('click')
  expect(write).not.toHaveBeenCalled()
  expect(wrapper.text()).toContain('请写明批量核实情况')

  // 填写说明后批量确认成功。
  vi.mocked(write).mockResolvedValue({ count: 2, ids: [5, 6], action: 'confirm' })
  await wrapper.get('.bank-changes-batch-note input').setValue('核对历史合同与付款回单无误')
  await batchConfirm.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith(
    '/business/partner-bank-changes/batch/confirm/',
    { ids: [5, 6], note: '核对历史合同与付款回单无误' },
    expect.any(String),
  )
  expect(wrapper.emitted('changed')).toHaveLength(1)

  // 重新勾选后可批量驳回。
  await selectAll.setValue(true)
  await wrapper.get('.bank-changes-batch-note input').setValue('需补充盖章确认函')
  const batchReject = wrapper.findAll('button').find(b => b.text().includes('批量驳回'))!
  vi.mocked(write).mockResolvedValue({ count: 2, ids: [5, 6], action: 'reject' })
  await batchReject.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith(
    '/business/partner-bank-changes/batch/reject/',
    { ids: [5, 6], note: '需补充盖章确认函' },
    expect.any(String),
  )
})

it('登记人只能撤回且不显示批量核实栏；没有改动时整块不显示', async () => {
  const own = await render([{ ...row, can_decide: false, can_cancel: true }])
  expect(own.find('.bank-changes-batch').exists()).toBe(false)
  expect(own.findAll('button').map(button => button.text())).toEqual(['撤回'])
  expect((await render([])).find('section').exists()).toBe(false)
})
