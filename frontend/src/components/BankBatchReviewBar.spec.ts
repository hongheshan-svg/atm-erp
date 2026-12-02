import { flushPromises, shallowMount } from '@vue/test-utils'
import { beforeEach, expect, it, vi } from 'vitest'
import { all, write } from '../api'
import { user } from '../session'
import BankBatchReviewBar from './BankBatchReviewBar.vue'

vi.mock('../api', () => ({ all: vi.fn(), write: vi.fn() }))

beforeEach(() => {
  vi.resetAllMocks()
  user.value = { id: 1, roles: ['finance'] }
})

it('展示待核实户名条数，支持快速筛选手续费并原子批量核实', async () => {
  vi.mocked(all).mockResolvedValue([
    { id: 1, date: '2026-05-01', account: '4000091109100670379', amount: '-10.00', reason: '银行导入；余额变动提醒手续费', needs_review: true, void_reason: '' },
    { id: 2, date: '2026-04-08', account: '4000091109100670379', amount: '-47000.00', reason: '银行导入；备用金', needs_review: true, void_reason: '' },
    { id: 3, date: '2026-03-21', account: '4000091109100670379', amount: '77.81', reason: '银行导入；利息', needs_review: true, void_reason: '' },
  ])
  vi.mocked(write).mockResolvedValueOnce({ count: 2, ids: [1, 3], counterparty: '中国工商银行' })

  const wrapper = shallowMount(BankBatchReviewBar, {
    props: { revision: 1 },
    global: {
      stubs: {
        ElDialog: { props: ['modelValue'], template: '<section v-if="modelValue"><slot /><slot name="footer" /></section>' },
        ElButton: { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' },
        ElAlert: { props: ['title'], template: '<p>{{ title }}</p>' },
      },
    },
  })
  await flushPromises()
  expect(wrapper.text()).toContain('3 笔导入流水缺失对方户名')

  await wrapper.findAll('button').find(b => b.text() === '批量核实户名')!.trigger('click')
  await wrapper.findAll('button').find(b => b.text() === '仅选手续费 / 结息')!.trigger('click')
  await wrapper.findAll('button').find(b => b.text() === '中国工商银行')!.trigger('click')
  await wrapper.findAll('button').find(b => b.text().startsWith('确认批量核实'))!.trigger('click')
  await flushPromises()

  expect(vi.mocked(write)).toHaveBeenCalledWith(
    '/business/bank-records/batch-review/',
    { ids: [1, 3], counterparty: '中国工商银行' },
    expect.any(String),
  )
  expect(wrapper.emitted('changed')).toHaveLength(1)
})
