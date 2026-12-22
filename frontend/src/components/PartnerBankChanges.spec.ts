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
  const confirm = wrapper.findAll('button').find(button => button.text().includes('启用新账号'))!
  await confirm.trigger('click')
  expect(write).not.toHaveBeenCalled()
  await wrapper.get('input').setValue('打 138 核实')
  await confirm.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/partner-bank-changes/5/confirm/', { note: '打 138 核实' }, expect.any(String))
  expect(wrapper.emitted('changed')).toHaveLength(1)
})

it('登记人只能撤回；没有改动时整块不显示', async () => {
  const own = await render([{ ...row, can_decide: false, can_cancel: true }])
  expect(own.findAll('button').map(button => button.text())).toEqual(['撤回'])
  expect((await render([])).find('section').exists()).toBe(false)
})
