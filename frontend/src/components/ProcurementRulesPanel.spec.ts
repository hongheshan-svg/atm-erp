import { expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { installElementPlus } from '../plugins/elementPlus'
import ProcurementRulesPanel from './ProcurementRulesPanel.vue'
import { read, write } from '../api'
// 与应用相同的按需注册：漏注册的组件在测试里同样无法解析。
const ElementPlus = { install: installElementPlus }

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const stored = {
  second_approval_amount: null, invoice_match: 'off', invoice_tolerance: '1.00', reserve_lead_days: 30,
  payment_separation_amount: '50000.00',
  remittance_keywords: { social_security: ['社保', '社会保险'], housing_fund: ['公积金'], income_tax: [] },
  match_modes: { off: '不校验' }, editable: true,
}

it('审付分离金额与代缴关键词随规则一起保存，关键词按顿号编辑', async () => {
  vi.mocked(read).mockResolvedValue(stored)
  vi.mocked(write).mockResolvedValue({ ...stored, payment_separation_amount: null })
  const wrapper = mount(ProcurementRulesPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  const social = wrapper.get('input[aria-label="社保代缴流水关键词"]')
  expect((social.element as HTMLInputElement).value).toBe('社保、社会保险')
  expect((wrapper.get('input[aria-label="个税代缴流水关键词"]').element as HTMLInputElement).value).toBe('')
  await wrapper.get('input[aria-label="审付分离金额"]').setValue('')
  await social.setValue('社保、医保')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  const body = vi.mocked(write).mock.calls[0][1] as Record<string, unknown>
  expect(body).toMatchObject({
    payment_separation_amount: '',
    remittance_keywords: { social_security: '社保、医保', housing_fund: '公积金', income_tax: '' },
  })
  // 不启用的只剩开关，打开才出现金额框，没改动就没有保存条。
  expect(wrapper.find('input[aria-label="审付分离金额"]').exists()).toBe(false)
  expect(wrapper.find('.settings-save').exists()).toBe(false)
  await wrapper.get('input[aria-label="启用二级审批金额线"]').setValue(true)
  await wrapper.get('input[aria-label="二级审批金额线"]').setValue('8000')
  await wrapper.get('input[aria-label="启用长周期件预留天数"]').setValue(false)
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[1]![1]).toMatchObject({ second_approval_amount: '8000', reserve_lead_days: '0' })
  wrapper.unmount()
})

it('勾选重要改动随规则保存；总经理和管理员以外只能看', async () => {
  vi.mocked(write).mockClear()
  vi.mocked(read).mockResolvedValue({ ...stored, boss_people: false })
  vi.mocked(write).mockResolvedValue({ ...stored, boss_people: true })
  const wrapper = mount(ProcurementRulesPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  await wrapper.get('input[aria-label="调薪、年假额度和调休调账"]').setValue(true)
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]![1]).toMatchObject({ boss_people: true, boss_admin: false })
  vi.mocked(read).mockResolvedValue({ ...stored, editable: false })
  const reader = mount(ProcurementRulesPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  expect(reader.text()).toContain('仅管理员和总经理可修改')
  expect(reader.findAll('input, select').every(item => (item.element as HTMLInputElement).disabled)).toBe(true)
})
