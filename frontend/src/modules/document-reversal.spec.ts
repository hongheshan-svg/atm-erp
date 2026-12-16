import { beforeEach, expect, it, vi } from 'vitest'
import { all, read } from '../api'
import { user } from '../session'
import { reverseReceiptsCommand, reverseSlipCommand } from './document-reversal'
import { actionCommand, actionNames, columns } from './inventory'
import { actionNames as purchaseActions } from './purchases'

vi.mock('../api', () => ({ all: vi.fn(), read: vi.fn() }))
beforeEach(() => {
  user.value = { id: 2, roles: ['warehouse'] }
  vi.mocked(all).mockResolvedValue([])
})

const receipt = { id: 7, item_code: 'M-1', item_name: '气缸', unit: '个', quantity: '4', location: '主仓', received_date: '2026-12-10', mode: 'reverse', mode_reasons: [], problems: [] }

it('反审领料单：按服务端判定的方式提交，跨月说明只能红冲，拦下时列出原因', async () => {
  const lines = [{ id: 1, item_name: '气缸', unit: '个', quantity: '4', location: '主仓' }]
  vi.mocked(read).mockResolvedValue({ allowed: true, mode: 'reverse', mode_reasons: [], problems: [], lines })
  const command = await reverseSlipCommand({ id: 5, code: 'LL5' })
  expect(read).toHaveBeenCalledWith('/business/issue-slips/5/reverse-check/')
  expect([command.title, command.path, command.blocked]).toEqual(['反审领料单', '/business/issue-slips/5/reverse/', undefined])
  expect(command.notice!.text).toContain('气缸 4 个 退回主仓')
  expect(command.prepare!({ reason: '数量填错' })).toEqual({ mode: 'reverse', reason: '数量填错' })
  vi.mocked(read).mockResolvedValue({ allowed: false, mode: 'red', mode_reasons: ['单据不在本月'], problems: ['红冲须由采购经理办理。'], lines })
  const red = await reverseSlipCommand({ id: 5, code: 'LL5' })
  expect(red.title).toBe('红冲领料单')
  expect(red.notice!.text).toContain('只能红冲（单据不在本月）')
  expect(red.blocked).toContain('采购经理')
})

it('反审入库：从流水进入默认勾选该次收货，按次带上办理方式；不能冲回的不列入选项', async () => {
  vi.mocked(read).mockResolvedValue({ code: 'PO1', receipts: [receipt, { ...receipt, id: 8, mode: 'red', mode_reasons: ['本单已有付款'] }, { ...receipt, id: 9, problems: ['现有库存 0'] }] })
  const command = await reverseReceiptsCommand(3, 7)
  expect(command.initial).toEqual({ receipts: [7] })
  expect(command.fields[0]!.options!.map(option => option.value)).toEqual([7, 8])
  expect(command.fields[0]!.options![1]!.label).toContain('红冲（本单已有付款）')
  expect(command.fields[0]!.hint).toContain('现有库存 0')
  expect(command.prepare!({ receipts: [7, 8], reason: '收错' })).toEqual({ receipts: [{ id: 7, mode: 'reverse' }, { id: 8, mode: 'red' }], reason: '收错' })
  expect(() => command.prepare!({ receipts: [], reason: '收错' })).toThrow('请勾选')
  expect((await reverseReceiptsCommand(3, 9)).blocked).toBe('现有库存 0')
  expect((await reverseReceiptsCommand(3, 99)).blocked).toContain('已经冲回')
  expect((await reverseReceiptsCommand(3)).initial).toEqual({ receipts: [] })
})

it('动作按单据状态和岗位显示：已冲回的单子不再反审，仓管可重新领料一次', () => {
  expect(actionNames('issue-slips', { id: 1 })).toContain('反审领料单')
  expect(actionNames('issue-slips', { id: 1, reversal_mode: 'reverse' })).toEqual(['查看 / 打印', '重新领料'])
  expect(actionNames('issue-slips', { id: 1, reversal_mode: 'reverse', replacement: 2 })).toEqual(['查看 / 打印'])
  expect(actionNames('moves', { kind: 'receipt', purchase: 3 })).toEqual(['采购退货', '反审入库'])
  expect(actionNames('moves', { kind: 'receipt', purchase: 3, reversed: true })).toEqual([])
  expect(actionNames('moves', { kind: 'issue', reversed: true })).toEqual([])
  const partial = { status: 'partial', lines: [{ received_quantity: '2', quantity: '5' }] }
  expect(purchaseActions('purchases', partial)).toContain('反审入库')
  expect(purchaseActions('purchases', { ...partial, lines: [{ received_quantity: '0', quantity: '5' }] })).not.toContain('反审入库')
  user.value = { id: 4, roles: ['finance'] }
  expect(actionNames('issue-slips', { id: 1 })).toEqual(['查看 / 打印'])
  const flag = columns['issue-slips']!.find(column => column.key === 'code')!.flag!
  expect(flag({ reversal_label: '已反审', replacement_code: 'LL6' })!.text).toBe('已反审，改为 LL6')
})

it('重新领料带出原单内容并关联原单', async () => {
  vi.mocked(read).mockResolvedValue({ id: 5, code: 'LL5', project: 7, task: null, recipient: '张师傅', reason: '装配', reversal_label: '已反审', lines: [{ stock: 11, quantity: '4.000', remark: '' }] })
  const command = await actionCommand('issue-slips', { id: 5 }, '重新领料')
  expect(command.initial).toMatchObject({ project: 7, recipient: '张师傅', lines: [{ stock: 11, quantity: '4' }] })
  expect(command.prepare!({ project: 8, lines: [{ stock: 12, quantity: '3', remark: '' }] })).toEqual({ project: 8, replaces: 5, lines: [{ stock: 12, quantity: '3' }] })
})
