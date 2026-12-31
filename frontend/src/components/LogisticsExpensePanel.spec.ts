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
  count: 4,
  page: 1,
  page_size: 20,
  total_amount: '9103.00',
  pm_review_amount: '40.00',
  approved_amount: '60.00',
  paid_amount: '9003.00',
  carriers: ['顺丰速运', '深圳市鑫宇勋物流有限公司'],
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
      bank_matched: false,
      bank_label: '',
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
      bank_matched: false,
      bank_label: '',
    },
    {
      id: 3,
      kind: 'freight',
      kind_label: '物流货运',
      ship_date: '2026-07-24',
      billing_month: '2026-07',
      carrier: '深圳市鑫宇勋物流有限公司',
      waybill_no: '',
      project: 7,
      project_code: 'ATM2601',
      project_name: '自动装配线',
      scope_label: 'ATM2601 · 自动装配线',
      amount: '8800.00',
      description: '整车运费',
      note: '',
      status: 'paid',
      status_label: '已付款入账',
      created_by: 5,
      created_by_name: '采购甲',
      reviewed_by_name: '采购经理',
      paid_by_name: '黄泽曼',
      paid_at: '2026-12-31T05:57:00Z',
      bank_matched: false,
      bank_label: '',
    },
    {
      id: 4,
      kind: 'courier',
      kind_label: '快递费',
      ship_date: '2026-01-31',
      billing_month: '2026-01',
      carrier: '顺丰速运',
      waybill_no: '',
      project: null,
      project_code: '',
      project_name: '',
      scope_label: '公司公共（未指定项目）',
      amount: '203.00',
      description: '小配件',
      note: '',
      status: 'paid',
      status_label: '已付款入账',
      created_by: 5,
      created_by_name: '采购甲',
      reviewed_by_name: '采购经理',
      paid_by_name: '黄泽曼',
      paid_at: '2026-12-31T05:57:00Z',
      bank_matched: true,
      bank_label: '2026-02-10 · 顺丰速运 · ¥203.00 · SF-BANK-01',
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
  const bankField = payCmd.fields.find(f => f.key === 'bank_record')!
  expect(bankField.remotePath).toBe(`${PATH}bank-options/`)
  expect(bankField.remoteParams).toEqual({ carrier: '顺丰速运', amount: '60.00' })
  expect(payCmd.prepare!({ bank_record: 88, reason: '顺丰月结' })).toEqual({ ids: [2], bank_record: 88, reason: '顺丰月结' })

  // 已付款未核销银行流水的记录显示待核销状态并提供「核销银行流水」按钮；已核销记录仅显示核销信息。
  expect(finW.text()).toContain('银行流水待核销')
  expect(finW.text()).toContain('银行已核销：2026-02-10 · 顺丰速运 · ¥203.00 · SF-BANK-01')
  expect(btn(finW, '核销银行流水')).toHaveLength(1)
  await btn(finW, '核销银行流水')[0]!.trigger('click')
  const matchCmd = finW.getComponent(ActionDialog).props('command') as Command
  expect(matchCmd.path).toBe(`${PATH}match-bank/`)
  const matchBankField = matchCmd.fields.find(f => f.key === 'bank_record')!
  expect(matchBankField.remotePath).toBe(`${PATH}bank-options/`)
  expect(matchBankField.remoteParams).toEqual({ carrier: '深圳市鑫宇勋物流有限公司', amount: '8800.00' })
  expect(matchCmd.prepare!({ bank_record: 851, reason: '补核销鑫宇勋运费' })).toEqual({
    ids: [3],
    bank_record: 851,
    reason: '补核销鑫宇勋运费',
  })
  finW.unmount()
})

it('纯管理员不可复核通过、退回、付款或核销银行流水', async () => {
  user.value = { id: 1, roles: ['admin'] }
  const w = mountPanel()
  await flushPromises()
  expect(btn(w, '复核通过')).toHaveLength(0)
  expect(btn(w, '退回')).toHaveLength(0)
  expect(btn(w, '付款')).toHaveLength(0)
  expect(btn(w, '核销银行流水')).toHaveLength(0)
  w.unmount()
})
