import { beforeEach, expect, it, vi } from 'vitest'
import { all, read } from '../api'
import { user } from '../session'
import { actionCommand as paymentCommand, actionNames as financeActionNames } from './finance'
import { actionCommand as settlementCommand, actionNames, columns, createCommand, createLabel, reconciliationCommand } from './settlement'
import { draftKey, loadDraft, saveDraft } from '../form-experience'
import { actionNames as purchaseActionNames, purchaseFields } from './purchases'
import { defaults, payload } from '../forms'
import type { Row } from '../types'

vi.mock('../api', () => ({ all: vi.fn(), read: vi.fn(), download: vi.fn() }))
beforeEach(() => { vi.resetAllMocks(); user.value = { id: 1, role: 'finance' }; vi.mocked(all).mockResolvedValue([]) })

it('按原 PO 一次核销已确认结算余额，不带入其他单、预付或失效授权', async () => {
  const row = { id: 8, amount: '-0.30', remaining_amount: '0.30' }
  const base = { id: 1, original_po: 'PO-99', supplier_name: '甲', project_name: '车间', valid: true, remaining_amount: '0.10', kind: 'settlement' }
  vi.mocked(all).mockResolvedValue([base, { ...base, id: 2, remaining_amount: '0.20' },
    { ...base, id: 3, original_po: 'PO-100', remaining_amount: '2.00' }, { ...base, id: 4, kind: 'prepayment' }, { ...base, id: 5, valid: false }])
  const cmd = await settlementCommand('bank-records', row, '按原 PO 付款核销')
  expect(cmd.path).toBe('/business/bank-records/8/batch-match/')
  expect(cmd.fields[0]!.options?.[0]?.label).toContain('¥0.30')
  expect(cmd.prepare!({ original_po: 'PO-99' })).toEqual({ original_po: 'PO-99', items: [
    { reconciliation: 1, amount: '0.10' }, { reconciliation: 2, amount: '0.20' },
  ] })
  expect(() => cmd.prepare!({ original_po: 'PO-100' })).toThrow('超过')
})

it('采购默认继承供应商账期，不偷偷提交当天作为指定付款日', () => {
  const fields = purchaseFields()
  const data = payload(fields, defaults(fields))
  expect(data).not.toHaveProperty('payment_due_date')
  expect(data).not.toHaveProperty('payment_term')
  const supplier = fields.find(f => f.key === 'supplier')!
  expect(supplier.remotePath).toBe('/business/partners/')
  expect(supplier.remoteLabel?.({ id: 1, kind: 'supplier', name: '供应商', code: 'S1', payment_term: 'month30' })).toContain('月结30天')
  expect(fields.find(f => f.key === 'project')?.remotePath).toBe('/business/projects/')
})

it('预付款由经理核准，普通对账由财务确认，银行入口仅财务管理', () => {
  const row = { id: 1, status: 'draft', valid: true, kind: 'prepayment' }
  expect(actionNames('reconciliations', row)).not.toContain('确认对账')
  expect(actionNames('reconciliations', { ...row, kind: 'settlement' })).toContain('确认对账')
  user.value = { id: 2, role: 'manager' }
  expect(actionNames('reconciliations', row)).toContain('确认对账')
  expect(actionNames('reconciliations', { ...row, kind: 'settlement' })).not.toContain('确认对账')
  expect(createLabel('bank-records')).toBe('')
  user.value = { id: 1, roles: ['admin'] }
  expect(actionNames('reconciliations', row)).not.toContain('确认对账')
  expect(actionNames('reconciliations', { ...row, kind: 'settlement' })).not.toContain('确认对账')
})

it('确认对账原因选填；生成人本人不可确认预付款', async () => {
  const statement = { id: 4, status: 'draft', valid: true, kind: 'settlement', created_by: 1 }
  const plain = await settlementCommand('reconciliations', statement, '确认对账')
  expect(plain.fields[0]).toMatchObject({ key: 'reason', label: '原因 / 说明', optional: true })
  expect(plain.notice?.type).toBe('info')
  expect(plain.notice?.text).not.toContain('本对账单由你生成')
  user.value = { id: 7, roles: ['general_manager'] }
  const own = await settlementCommand('reconciliations', { ...statement, kind: 'prepayment', created_by: 7 }, '确认对账')
  expect(own.blocked).toContain('须由其他项目经理或总经理确认')
  const other = await settlementCommand('reconciliations', { ...statement, kind: 'prepayment', created_by: 3 }, '确认对账')
  expect(other.fields[0]?.optional).toBe(true)
  expect(other.blocked).toBeUndefined()
  user.value = { id: 3, roles: ['manager'] }
  expect((await settlementCommand('reconciliations', { ...statement, kind: 'prepayment', created_by: 3 }, '确认对账')).blocked).toContain('须由其他项目经理或总经理确认')
})

it('财务看不到预付款确认按钮时，在对账明细中说明须由项目经理或总经理确认', async () => {
  const detail = { id: 4, status: 'draft', valid: true, kind: 'prepayment', snapshot: { project: { name: '上料线' }, entry: { title: '预付款', amount: '100', credit_amount: '0' }, payments: [] } }
  vi.mocked(read).mockResolvedValue(detail)
  user.value = { id: 1, roles: ['finance'] }
  const shown = await settlementCommand('reconciliations', detail, '查看对账明细')
  expect(shown.initial?.confirm_note).toBe('预付款对账须由项目经理或总经理确认')
  expect(shown.fields[0]).toMatchObject({ key: 'confirm_note', label: '确认要求', readonly: true })
  user.value = { id: 2, roles: ['manager'] }
  expect((await settlementCommand('reconciliations', detail, '查看对账明细')).fields.some(f => f.key === 'confirm_note')).toBe(false)
  user.value = { id: 1, roles: ['finance'] }
  vi.mocked(read).mockResolvedValue({ ...detail, kind: 'settlement' })
  expect((await settlementCommand('reconciliations', detail, '查看对账明细')).fields.some(f => f.key === 'confirm_note')).toBe(false)
})

it('采购付款和退款必选有效对账，客户收款可不选', async () => {
  vi.mocked(all).mockImplementation(async path => path.includes('reconciliations') ? [
    { id: 1, code: 'DZ1', kind: 'settlement', valid: true, remaining_amount: '20' },
    { id: 2, code: 'DZ2', kind: 'settlement', valid: false, remaining_amount: '20' },
    { id: 3, code: 'DZ3', kind: 'settlement', valid: true, remaining_amount: '0' },
  ] : [])
  const purchase = await paymentCommand('entries', { id: 5, project: 1, purchase: 2, balance: '20' }, '登记收付款')
  const field = purchase.fields.find(f => f.key === 'reconciliation')!
  expect(field.optional).toBe(false)
  expect(field.options?.map(o => o.value)).toEqual([1])
  expect(purchase.initial?.reconciliation).toBe(1)
  const receipt = await paymentCommand('entries', { id: 6, project: 1, balance: '20' }, '登记收付款')
  expect(receipt.fields.find(f => f.key === 'reconciliation')?.optional).toBe(true)
  const refund = await paymentCommand('entries', { id: 6, project: 1, balance: '-20' }, '退款')
  expect(refund.fields).toEqual([])
  expect(refund.blocked).toContain('尚无可用的已确认退款对账单')
  expect(refund.alternatives?.map(a => a.label)).toEqual(['生成对账单'])
  const next = await refund.alternatives![0]!.open()
  expect(next.prepare?.({}).kind).toBe('refund')
})

it('月结采购不能单张对账付款，引导到供应商月度对账；预付款和退款不受影响', async () => {
  const entry = { id: 7, project: 1, purchase: 9, balance: '20', monthly_settled: true }
  const pay = await paymentCommand('entries', entry, '登记收付款')
  expect(pay.blocked).toContain('请采购先在「供应商月度对账」')
  expect(pay.alternatives).toEqual([])
  expect(pay.links?.[0]?.path).toBe('/purchases?section=monthly')
  user.value = { id: 1, roles: ['finance', 'purchase_manager'] }
  const pmPay = await paymentCommand('entries', entry, '登记收付款')
  expect(pmPay.alternatives?.map(a => a.label)).toEqual(['申请预付款核准'])
  expect((await reconciliationCommand(entry)).blocked).toContain('账期为月结')
  expect((await reconciliationCommand(entry, true)).blocked).toBeUndefined()
  expect((await reconciliationCommand({ ...entry, balance: '-20' })).blocked).toBeUndefined()
  expect((await reconciliationCommand({ ...entry, monthly_settled: false })).blocked).toBeUndefined()
})

it('已核对或支出银行记录不提供认领到账操作', () => {
  const row = { amount: '500', remaining_amount: '0', matches: [], returns: [] }
  expect(actionNames('bank-records', row)).not.toContain('认领到账')
  expect(actionNames('bank-records', { ...row, amount: '-500', remaining_amount: '500' })).not.toContain('认领到账')
  expect(actionNames('bank-records', { ...row, remaining_amount: '100' })).toContain('关联未认领款退回')
})

it('缺失户名必须核实后才能认领、匹配或关联退回', () => {
  const row = { amount: '500', remaining_amount: '500', needs_review: true, matches: [], returns: [] }
  const names = actionNames('bank-records', row)
  expect(names).toContain('核实对方户名')
  for (const action of ['认领到账', '匹配已有收付款', '关联未认领款退回', '内部账户互转', '非经营 / 往来核销']) expect(names).not.toContain(action)
  expect(actionNames('bank-records', { ...row, needs_review: false })).toContain('认领到账')
})

it('银行流水支持内部账户互转、非经营往来智能分类与公司费用全量分页加载', async () => {
  const row = { id: 10, account: '4000091109100670379', date: '2026-01-16', amount: '-100000.00', remaining_amount: '100000.00', counterparty: '本公司', reason: '银行导入；往来款', needs_review: false, matches: [], returns: [] }
  expect(actionNames('bank-records', row)).toEqual(expect.arrayContaining(['内部账户互转', '非经营 / 往来核销']))
  expect(actionNames('bank-records', { ...row, project: 5 })).not.toContain('内部账户互转')
  expect(actionNames('bank-records', { ...row, project: 5 })).not.toContain('非经营 / 往来核销')

  vi.mocked(all).mockResolvedValueOnce([
    { id: 11, account: '10873000000431255', date: '2026-01-20', amount: '50000.00', remaining_amount: '50000.00', counterparty: '本公司', needs_review: false },
    { id: 12, account: '10873000000431255', date: '2026-01-16', amount: '100000.00', remaining_amount: '100000.00', counterparty: '本公司', needs_review: false },
    { id: 13, account: '4000091109100670379', date: '2026-01-16', amount: '100000.00', remaining_amount: '100000.00', counterparty: '本公司', needs_review: false },
  ])
  const xfer = await settlementCommand('bank-records', row, '内部账户互转')
  expect(xfer.path).toBe('/business/bank-records/10/internal-transfer/')
  // 同金额且同日期的跨行流水优先排在第一项，同账户记录被过滤
  expect(xfer.fields[0]?.options?.map(o => o.value)).toEqual([12, 11])

  const interestCmd = await settlementCommand('bank-records', { ...row, amount: '77.81', remaining_amount: '77.81', reason: '银行导入；存款批量结息' }, '非经营 / 往来核销')
  expect(interestCmd.path).toBe('/business/bank-records/10/match-non-operating/')
  expect(interestCmd.initial?.kind).toBe('interest')

  const loanCmd = await settlementCommand('bank-records', { ...row, reason: '银行导入；柜台贷款还款' }, '非经营 / 往来核销')
  expect(loanCmd.initial?.kind).toBe('loan')

  vi.mocked(all).mockResolvedValueOnce([{ id: 301, date: '2026-05-01', title: '房租', bank_unmatched: '10000.00', cancelled: false }])
  const expCmd = await settlementCommand('bank-records', row, '核销公司费用')
  expect(vi.mocked(all)).toHaveBeenLastCalledWith('/business/company-expenses/')
  expect(expCmd.fields[0]?.options?.map(o => o.value)).toEqual([301])

  const withTransfer = { ...row, returns: [{ id: 88, kind: 'transfer', source_id: 12, returned_id: 10, amount: '100000.00' }] }
  expect(actionNames('bank-records', withTransfer)).toContain('撤销内部互转')
  expect(actionNames('bank-records', withTransfer)).not.toContain('撤销退回关联')
})

it('采购付款缺少核准时纯财务只给提示与链接，具备采购岗才给发起入口；客户到账保持可直接登记', async () => {
  const blocked = await paymentCommand('entries', { id: 5, project: 3, purchase: 2, balance: '80' }, '登记收付款')
  expect(blocked.blocked).toContain('须先由采购发起对账')
  expect(blocked.fields).toEqual([])
  expect(blocked.alternatives).toEqual([])
  expect(blocked.links?.[0]?.path).toContain('/projects/3?tab=finance')
  user.value = { id: 1, roles: ['finance', 'purchaser'] }
  const dualBlocked = await paymentCommand('entries', { id: 5, project: 3, purchase: 2, balance: '80' }, '登记收付款')
  const next = await dualBlocked.alternatives![1]!.open()
  expect(next.prepare?.({}).entry).toBe(5)
  expect(next.prepare?.({}).kind).toBe('prepayment')
  expect(next.fields.find(f => f.key === 'document')?.upload).toEqual({ context: { project: 3 }, category: 'receipt' })
  user.value = { id: 1, roles: ['finance'] }
  const receipt = await paymentCommand('entries', { id: 6, project: 3, balance: '80' }, '登记收付款')
  expect(receipt.blocked).toBeUndefined()
  expect(receipt.fields.find(f => f.key === 'document')?.upload?.context).toEqual({ project: 3 })
})

it('供应商对账必经采购经理复核：待复核阶段仅采购经理可复核/退回，纯财务不可发起供应商对账', async () => {
  const pmRow = { id: 11, code: 'DZ-PM', status: 'pm_review', valid: true, kind: 'settlement', created_by: 5 }
  user.value = { id: 1, roles: ['finance'] }
  expect(actionNames('reconciliations', pmRow)).toEqual(['查看对账明细'])
  expect(financeActionNames('entries', { id: 5, purchase: 2, balance: '100' })).not.toContain('生成对账单')
  expect(financeActionNames('entries', { id: 5, purchase: 2, balance: '100' })).not.toContain('申请预付款核准')
  expect(financeActionNames('entries', { id: 6, purchase: null, balance: '100' })).toContain('生成对账单')

  user.value = { id: 5, roles: ['purchaser'] }
  expect(actionNames('reconciliations', pmRow)).toEqual(['查看对账明细', '撤回对账'])
  expect(purchaseActionNames('purchases', { id: 2, status: 'received' })).toEqual(expect.arrayContaining(['发起供应商对账', '申请预付款核准']))

  user.value = { id: 8, roles: ['purchase_manager'] }
  expect(actionNames('reconciliations', pmRow)).toEqual(['查看对账明细', '采购经理复核通过', '退回对账'])
  const review = await settlementCommand('reconciliations', pmRow, '采购经理复核通过')
  expect(review.path).toBe('/business/reconciliations/11/pm-review/')
  const reject = await settlementCommand('reconciliations', pmRow, '退回对账')
  expect(reject.path).toBe('/business/reconciliations/11/void/')
})

it('对账附件只按分类读取合同、结算凭证和单据附件，不整批下载图纸；选项顺序与服务端一致', async () => {
  const docs: Row[] = [
    { id: 9, category: 'drawing', original_name: '总装图.pdf' },
    { id: 8, category: 'other', original_name: '项目备忘.docx' },
    { id: 7, category: 'other', purchase: 4, original_name: '采购报价.pdf' },
    { id: 6, category: 'receipt', original_name: '付款回单.pdf' },
    { id: 5, category: 'contract', sale: 2, original_name: '销售合同.pdf' },
    { id: 4, category: 'delivery', original_name: '验收单.pdf' },
    { id: 3, category: 'contract', original_name: '项目合同.pdf' },
  ]
  vi.mocked(all).mockImplementation(async (_path, params) => docs.filter(d => !params?.category || d.category === params.category))
  const command = await reconciliationCommand({ id: 7, project: 3, title: '采购款', balance: '80' })
  expect(vi.mocked(all).mock.calls.map(([path, params]) => [path, params])).toEqual(['contract', 'receipt', 'other'].map(category => ['/business/documents/', { project: 3, category }]))
  expect(command.fields.find(f => f.key === 'document')?.options).toEqual([
    { value: 7, label: '采购报价.pdf' }, { value: 6, label: '付款回单.pdf' }, { value: 5, label: '销售合同.pdf' }, { value: 3, label: '项目合同.pdf' },
  ])
})

it('余额和名称相同的两笔款项，对账草稿仍按款项身份隔离', async () => {
  const first = await reconciliationCommand({ id: 7, project: 3, title: '采购款', balance: '80' })
  const second = await reconciliationCommand({ id: 9, project: 3, title: '采购款', balance: '80' })
  saveDraft(draftKey(first, 1), first, { reason: '仅适用第一笔款项' })
  expect(loadDraft(draftKey(second, 1), second)).toBeNull()
  expect(loadDraft(draftKey(first, 1), first)?.reason).toBe('仅适用第一笔款项')
})

it('本公司银行账户：新增时个人卡可留空开户行按卡头识别，编辑时开户行必选；流水按账号显示开户行', async () => {
  vi.mocked(read).mockResolvedValue([{ value: 'ICBC', label: '中国工商银行' }, { value: 'HZB', label: '杭州银行' }])
  expect(createLabel('bank-accounts')).toBe('新增银行账户')
  const create = await createCommand('bank-accounts')
  expect(create.fields.map(field => field.key)).toEqual(['account', 'bank', 'alias', 'opening_balance', 'opening_date'])
  expect(create.fields.find(field => field.key === 'bank')).toMatchObject({ optional: true })
  expect(actionNames('bank-accounts', { id: 3 })).toEqual(['编辑'])
  const edit = await settlementCommand('bank-accounts', { id: 3, account: '6222021234567890123', bank: '', alias: '', is_active: true }, '编辑')
  expect(edit).toMatchObject({ path: '/business/bank-accounts/3/', method: 'patch' })
  expect(edit.fields.map(field => field.key)).toEqual(['bank', 'alias', 'opening_balance', 'opening_date', 'is_active'])
  expect(edit.fields[0]).toMatchObject({ optional: false })
  const account = columns['bank-records']!.find(column => column.key === 'account')!
  expect(account.format!({ account: '123456789', account_label: '杭州银行 一般户 ****6789' })).toBe('杭州银行 一般户 ****6789')
  // 登记流水：已登记账号作为候选，仍可输入新账号。
  vi.mocked(all).mockResolvedValue([{ account: '6222021234567890123', label: '中国工商银行 ****0123' }])
  const record = await createCommand('bank-records')
  expect(record.fields.find(field => field.key === 'account')).toMatchObject({ suggestions: ['6222021234567890123'] })
})

it('银行流水补取匹配建议：有入账建议才可确认，未占用的流水可调整或清空归属项目', async () => {
  const rows = [
    { id: 1, amount: '100.00', remaining_amount: '100.00', matches: [], returns: [] },
    { id: 2, amount: '50.00', remaining_amount: '0.00', matches: [], returns: [] },
  ]
  vi.mocked(read).mockResolvedValue({ 1: { action: 'allocate', label: '认领到 P1', exact: true, basis: '户名一致' } })
  const { enrichRows } = await import('./settlement')
  const enriched = await enrichRows('bank-records', rows)
  expect(read).toHaveBeenCalledWith('/business/bank-records/suggestions/', { ids: '1' })
  expect(enriched[0]!.suggestion.label).toBe('认领到 P1')
  expect(actionNames('bank-records', enriched[0]!)).toEqual(expect.arrayContaining(['确认匹配建议', '调整归属项目']))
  expect(actionNames('bank-records', enriched[1]!)).not.toContain('调整归属项目')
  const edit = await settlementCommand('bank-records', { ...enriched[0]!, project: 7, date: '2026-09-01', counterparty: '甲' }, '调整归属项目')
  expect(edit.prepare!({})).toEqual({ project: null })
  expect(edit.prepare!({ project: 9, reason: '核对' })).toEqual({ project: 9, reason: '核对' })
})

it('核销月度工资：实发工资与社保、公积金、个税代缴分别可选，提交拆成工资表和核销内容', async () => {
  vi.mocked(read).mockResolvedValue({ results: [{
    id: 7, month: '2026-05', net_total: '12000.00', bank_unmatched: '0.00',
    remittances: {
      social_security: { label: '社保', total: '4500.00', unmatched: '4500.00' },
      housing_fund: { label: '公积金', total: '1500.00', unmatched: '0.00' },
      income_tax: { label: '个税', total: '150.00', unmatched: '150.00' },
    },
  }] })
  const command = await settlementCommand('bank-records', { id: 3, amount: '-4500.00', remaining_amount: '4500.00' }, '核销月度工资')
  const target = command.fields.find(field => field.key === 'target')!
  expect(target.options!.map(option => option.value)).toEqual(['7:social_security', '7:income_tax'])
  expect(target.options![0].label).toBe('2026-05 社保代缴（单位加个人 ¥4,500.00 · 待核销 ¥4,500.00）')
  expect(command.prepare!({ target: '7:social_security', amount: '4500.00' })).toEqual({ amount: '4500.00', payroll_period: 7, part: 'social_security' })
  expect(command.prepare!({ target: '7:', amount: '1' })).toEqual({ amount: '1', payroll_period: 7, part: '' })
})
