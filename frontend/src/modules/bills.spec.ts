import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { all, read } from '../api'
import { user } from '../session'
import { actionCommand, actionNames, columns, createCommand, createLabel } from './bills'
import { actionCommand as financeActionCommand, createCommand as financeCreateCommand } from './finance'
import AcceptanceBillSummary from '../components/AcceptanceBillSummary.vue'

vi.mock('../api', () => ({ all: vi.fn(), read: vi.fn(), download: vi.fn() }))

beforeEach(() => {
  vi.resetAllMocks()
  user.value = { id: 9, roles: ['finance'] }
  vi.mocked(all).mockResolvedValue([])
})

const inBill = {
  id: 11,
  bill_type: 'bank_acceptance',
  bill_type_label: '银行承兑',
  direction: 'in',
  direction_label: '收票',
  bill_no: '531065300001720250425001576422',
  sub_range: '49500001-58700000',
  amount: '92000.00',
  remaining_amount: '92000.00',
  trade_date: '2026-06-27',
  maturity_date: '2026-10-25',
  counterparty: '福州世昌汽车部件有限公司',
  acceptor: '浦发银行',
  void_reason: '',
  matches: [],
}

const outBill = {
  ...inBill,
  id: 12,
  bill_type: 'commercial_acceptance',
  bill_type_label: '商业承兑',
  direction: 'out',
  direction_label: '付票',
  amount: '50000.00',
  remaining_amount: '50000.00',
}

it('承兑汇票列表列、创建按钮和行动作按收票/付票与核销状态切换', async () => {
  expect(columns['acceptance-bills']?.map(c => c.key)).toContain('bill_no')
  expect(createLabel('acceptance-bills')).toBe('登记承兑汇票')
  expect(actionNames('acceptance-bills', { ...inBill, maturity_date: '2020-01-01' })).toEqual(['查看票据明细', '调整归属项目', '关联到期兑付', '登记背书', '关联已有背书', '认领到账', '匹配已有收付款', '作废误录票据'])
  expect(actionNames('acceptance-bills', outBill)).toEqual(['查看票据明细', '调整归属项目', '批量核销多笔应付', '匹配已有收付款', '作废误录票据'])
  const matched = { ...inBill, remaining_amount: '0.00', matches: [{ id: 1, payment_id: 20, amount: '92000.00', reversal_of: null, reversal__id: null }] }
  expect(actionNames('acceptance-bills', { ...matched, maturity_date: '2099-10-25' })).toEqual(['查看票据明细', '登记背书', '关联已有背书', '撤销票据核销'])
  const cmd = await createCommand('acceptance-bills')
  expect(cmd.path).toBe('/business/acceptance-bills/')
  expect(cmd.fields.find(f => f.key === 'bill_type')?.options?.map(o => o.value)).toEqual(['bank_acceptance', 'commercial_acceptance'])
})

it('付票批量核销与匹配已有收付款仅过滤对应结算方式与方向', async () => {
  vi.mocked(all).mockImplementation(async path => {
    if (path.includes('reconciliations')) {
      return [{ id: 3, code: 'DZ-3', valid: true, kind: 'settlement', remaining_amount: '30000.00', project_name: 'P1', entry_title: '采购应付' }]
    }
    if (path.includes('payments')) {
      return [
        { id: 101, entry_title: '匹配付款', amount: '20000.00', cash_amount: '-20000.00', date: '2026-06-27', bank_matched: false, bill_matched: false },
        { id: 102, entry_title: '方向不对', amount: '20000.00', cash_amount: '20000.00', date: '2026-06-27', bank_matched: false, bill_matched: false },
        { id: 103, entry_title: '已匹配票据', amount: '20000.00', cash_amount: '-20000.00', date: '2026-06-27', bank_matched: false, bill_matched: true },
      ]
    }
    return []
  })
  const batch = await actionCommand('acceptance-bills', outBill, '批量核销多笔应付')
  expect(batch.path).toBe('/business/acceptance-bills/12/batch-match/')
  expect(batch.prepare?.({ items: [{ reconciliation: 3, amount: '25000.00' }], reason: '背书付货款' })).toEqual({
    items: [{ reconciliation: 3, amount: '25000.00' }],
    reason: '背书付货款',
  })

  const matchCmd = await actionCommand('acceptance-bills', outBill, '匹配已有收付款')
  expect(all).toHaveBeenCalledWith('/business/payments/', { method: 'commercial_acceptance' })
  expect(matchCmd.fields.find(f => f.key === 'payment')?.options?.map(o => o.value)).toEqual([101])
})

it('收付款与费用登记的结算方式支持银行承兑和商业承兑', async () => {
  const expenseCmd = await financeCreateCommand('entries', 3)
  expect(expenseCmd.fields.find(f => f.key === 'method')?.options?.map(o => o.value)).toEqual([
    'bank', 'bank_acceptance', 'commercial_acceptance', 'cash', 'other',
  ])
  const payCmd = await financeActionCommand('entries', { id: 7, project: 3, purchase: null, kind: 'receivable', balance: '500.00' }, '登记收付款')
  expect(payCmd.fields.find(f => f.key === 'method')?.options?.map(o => o.value)).toEqual([
    'bank', 'bank_acceptance', 'commercial_acceptance', 'cash', 'other',
  ])
})

it('在手承兑汇票汇总条展示银承/商承在手余额、30天内到期与待核销笔数', async () => {
  vi.mocked(read).mockResolvedValue({
    as_of: '2026-04-20',
    in_total: '170000.00',
    out_total: '70000.00',
    on_hand_total: '130000.00',
    on_hand_bank: '80000.00',
    on_hand_commercial: '50000.00',
    on_hand_count: 3,
    unmatched_in: '90000.00',
    unmatched_in_count: 2,
    unmatched_out: '30000.00',
    unmatched_out_count: 1,
    expiring_30d: '110000.00',
    matured_on_hand: '20000.00',
  })
  const wrapper = mount(AcceptanceBillSummary, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/acceptance-bills/summary/')
  expect(wrapper.text()).toContain('在手未背书票据')
  expect(wrapper.text()).toContain('130,000.00')
  expect(wrapper.text()).toContain('3 包')
  expect(wrapper.text()).toContain('已过到期日未结清 20,000.00')
  expect(wrapper.text()).toContain('2 笔收票待认领到应收')
  expect(wrapper.text()).toContain('1 笔付票待核销应付')
  wrapper.unmount()
})

it('票据列表补取匹配建议，有可入账建议时提供确认操作', async () => {
  const { read } = await import('../api')
  vi.mocked(read).mockResolvedValueOnce({ 7: { action: 'allocate', label: '认领到 P1 · 销售单 SO1', exact: true } })
  const [row, done] = await (await import('./bills')).enrichRows('acceptance-bills', [
    { id: 7, remaining_amount: '10', amount: '10', direction: 'in' }, { id: 8, remaining_amount: '0', amount: '5', direction: 'in' },
  ])
  expect(read).toHaveBeenLastCalledWith('/business/acceptance-bills/suggestions/', { ids: '7' })
  expect((await import('./bills')).actionNames('acceptance-bills', row!)).toContain('确认匹配建议')
  expect((await import('./bills')).actionNames('acceptance-bills', done!)).not.toContain('确认匹配建议')
})

it('已核销收款后仍能按票额兑付，历史背书只关联原付票', async () => {
  vi.mocked(read).mockResolvedValueOnce({ available: '60.00' })
  const command = await actionCommand('acceptance-bills', { ...inBill, remaining_amount: '0.00' }, '关联到期兑付')
  expect(command.fields.find(f => f.key === 'amount')?.numeric?.max).toBe(60)
  expect(command.path).toBe('/business/acceptance-bills/11/redeem/')
  vi.mocked(read).mockResolvedValueOnce({ rows: [{ id: 8, amount: '40.00', counterparty: '乙' }] })
  const link = await actionCommand('acceptance-bills', inBill, '关联已有背书')
  expect(link.fields.map(f => f.key)).toEqual(['outgoing', 'reason'])
  expect(link.fields[0].options?.[0].value).toBe(8)
  user.value = { id: 10, roles: ['warehouse'] }
  expect(actionNames('acceptance-bills', inBill)).toEqual([])
})
