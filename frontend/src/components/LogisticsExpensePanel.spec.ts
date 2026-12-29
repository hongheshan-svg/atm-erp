import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read } from '../api'
import { user } from '../session'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'
import LogisticsExpensePanel from './LogisticsExpensePanel.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))

const PATH = '/business/logistics-expenses/'
const sampleList = {
  count: 2,
  page: 1,
  page_size: 20,
  total_amount: '100.00',
  pm_review_amount: '40.00',
  approved_amount: '60.00',
  paid_amount: '0.00',
  carriers: ['顺丰速运'],
  results: [
    {
      id: 1,
      kind: 'courier',
      kind_label: '快递费',
      ship_date: '2026-12-10',
      billing_month: '2026-12',
      carrier: '顺丰速运',
      waybill_no: 'SF-001',
      project: 7,
      project_code: 'ATM2601',
      project_name: '自动装配线',
      scope_label: 'ATM2601 · 自动装配线',
      amount: '40.00',
      description: '寄送气缸加急件',
      note: '',
      status: 'pm_review',
      status_label: '待采购经理复核',
      created_by: 5,
      created_by_name: '采购甲',
      reviewed_by_name: '',
      paid_by_name: '',
    },
    {
      id: 2,
      kind: 'freight',
      kind_label: '物流货运',
      ship_date: '2026-12-12',
      billing_month: '2026-12',
      carrier: '顺丰速运',
      waybill_no: 'SF-002',
      project: null,
      project_code: '',
      project_name: '',
      scope_label: '公司公共（未指定项目）',
      amount: '60.00',
      description: '公司展品物流',
      note: '',
      status: 'approved',
      status_label: '待财务付款',
      created_by: 5,
      created_by_name: '采购甲',
      reviewed_by_name: '采购经理',
      reviewed_at: '2026-12-12T10:00:00Z',
      paid_by_name: '',
    },
  ],
}

const mountPanel = () => mount(LogisticsExpensePanel, {
  global: {
    plugins: [ElementPlus],
    stubs: {
      RouterLink: RouterLinkStub,
      TransferTools: true,
      ActionDialog: { props: ['command'], emits: ['saved', 'close'], template: '<div />' },
    },
  },
})

const btn = (w: ReturnType<typeof mountPanel>, text: string) => w.findAll('button').filter(b => b.text() === text)

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(read).mockImplementation(async (path) => {
    if (path === PATH) return sampleList
    if (path === `${PATH}summary/`) return { results: [{ billing_month: '2026-12', carrier: '顺丰速运', count: 2, project_count: 1, public_count: 1, total: '100.00', pm_review: '40.00', approved: '60.00', paid: '0.00' }] }
    if (path === `${PATH}bank-options/`) return { results: [{ id: 88, label: '2026-12-15 · 顺丰速运 · 支出 ¥100.00（剩余 ¥100.00）' }] }
    return {}
  })
})

afterEach(() => { user.value = null; document.body.innerHTML = '' })

it('采购员可登记快递费（提交采购经理复核），不可复核或付款', async () => {
  user.value = { id: 5, roles: ['standard_purchaser'] }
  const w = mountPanel()
  await flushPromises()
  expect(btn(w, '登记快递 / 物流费')).toHaveLength(1)
  expect(btn(w, '复核通过')).toHaveLength(0)
  expect(btn(w, '付款')).toHaveLength(0)
  await btn(w, '登记快递 / 物流费')[0]!.trigger('click')
  const cmd = w.getComponent(ActionDialog).props('command') as Command
  expect(cmd.path).toBe(PATH)
  expect(cmd.submitLabel).toContain('提交采购经理复核')
  w.unmount()
})

it('采购经理可复核通过或退回待复核记录，财务可合并付款并关联银行支出流水', async () => {
  user.value = { id: 2, roles: ['purchase_manager'] }
  const pmW = mountPanel()
  await flushPromises()
  expect(btn(pmW, '复核通过')).toHaveLength(1)
  expect(btn(pmW, '退回')).toHaveLength(1)
  expect(btn(pmW, '付款')).toHaveLength(0)
  await btn(pmW, '复核通过')[0]!.trigger('click')
  const reviewCmd = pmW.getComponent(ActionDialog).props('command') as Command
  expect(reviewCmd.path).toBe(`${PATH}review/`)
  expect(reviewCmd.prepare!({ reason: '账单无误' })).toEqual({ ids: [1], reason: '账单无误' })
  pmW.unmount()

  user.value = { id: 3, roles: ['finance'] }
  const finW = mountPanel()
  await flushPromises()
  expect(btn(finW, '登记快递 / 物流费')).toHaveLength(0)
  expect(btn(finW, '复核通过')).toHaveLength(0)
  expect(btn(finW, '付款')).toHaveLength(1)
  await btn(finW, '付款')[0]!.trigger('click')
  await flushPromises()
  const payCmd = finW.getComponent(ActionDialog).props('command') as Command
  expect(payCmd.path).toBe(`${PATH}pay/`)
  expect(payCmd.prepare!({ bank_record: 88, reason: '顺丰月结' })).toEqual({ ids: [2], bank_record: 88, reason: '顺丰月结' })
  finW.unmount()
})

it('纯管理员不可复核通过、退回或付款', async () => {
  user.value = { id: 1, roles: ['admin'] }
  const w = mountPanel()
  await flushPromises()
  expect(btn(w, '复核通过')).toHaveLength(0)
  expect(btn(w, '退回')).toHaveLength(0)
  expect(btn(w, '付款')).toHaveLength(0)
  w.unmount()
})
