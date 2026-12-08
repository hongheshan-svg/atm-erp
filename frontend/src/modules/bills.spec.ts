import { beforeEach, expect, it, vi } from 'vitest'
import { all } from '../api'
import { user } from '../session'
import { actionCommand, actionNames, columns, createCommand, createLabel } from './bills'
import { actionCommand as financeActionCommand, createCommand as financeCreateCommand } from './finance'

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
  expect(actionNames('acceptance-bills', inBill)).toEqual(['查看票据明细', '调整归属项目', '认领到账', '匹配已有收付款', '作废误录票据'])
  expect(actionNames('acceptance-bills', outBill)).toEqual(['查看票据明细', '调整归属项目', '批量核销多笔应付', '匹配已有收付款', '作废误录票据'])
  const matched = { ...inBill, remaining_amount: '0.00', matches: [{ id: 1, payment_id: 20, amount: '92000.00', reversal_of: null, reversal__id: null }] }
  expect(actionNames('acceptance-bills', matched)).toEqual(['查看票据明细', '撤销票据核销'])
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
