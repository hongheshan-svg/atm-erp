import { beforeEach, describe, expect, it, vi } from 'vitest'
import { defaults, fieldIssues, payload } from '../forms'
import { actionNames } from '../business'
import { primaryActions } from '../row-actions'
import { receivableDueText, salesColumns, salesCommand } from './sales'
import type { Row } from '../types'
import { user } from '../session'
import { read } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), all: vi.fn(async () => [{ id: 1, name: '张工', roles: ['manager'] }]), download: vi.fn(), write: vi.fn() }))

describe('销售列表与签约对话框', () => {
  beforeEach(() => { user.value = { id: 1, roles: ['admin'] } })

  it('合同金额列：未签约显示报价金额并带标记，未报价显示破折号，已签约显示合同金额', () => {
    const column = salesColumns.find(item => item.key === 'contract_amount')!
    expect(column.label).toBe('报价 / 合同金额')
    expect(column.format!({ status: 'quoted', quote_amount: '500000.00', contract_amount: '0.00' })).toBe('500,000.00 报价')
    expect(column.format!({ status: 'draft', quote_amount: '0.00', contract_amount: '0.00' })).toBe('—')
    expect(column.format!({ status: 'signed', quote_amount: '500000.00', contract_amount: '480000.00' })).toBe('480,000.00')
  })

  it('新建销售可直接填报价金额（选填），编辑时不出现', async () => {
    const create = await salesCommand()
    const quote = create.fields.find(field => field.key === 'quote_amount')!
    expect(quote).toMatchObject({ optional: true, numeric: { scale: 2, min: 0.01 } })
    const edit = await salesCommand({ id: 3, status: 'draft', manager: 1, name: '检测线' }, '编辑销售')
    expect(edit.fields.some(field => field.key === 'quote_amount')).toBe(false)
  })

  it('各阶段的下一步动作排在行内主按钮：草稿报价、已报价签约、已签约交付与回款', () => {
    const primary = (row: Record<string, unknown>) => primaryActions.find(name => actionNames('sales', row).includes(name))
    expect(primary({ status: 'draft', manager: 1 })).toBe('报价')
    expect(primary({ status: 'quoted', manager: 1 })).toBe('签约')
    expect(primary({ status: 'signed', manager: 1 })).toBe('交付与回款')
  })

  it('转签仅提交选中的售前项目，不会覆盖原项目人员或编号', async () => {
    const cmd = await salesCommand({ id: 3, status: 'quoted', manager: 1, quote_amount: '500.00' }, '签约')
    const data = { ...defaults(cmd.fields, cmd.initial), project_code: 'TEMP', manager: 8, members: [5], project_mode: 'presale' }
    expect(fieldIssues(cmd.fields, data).some(issue => issue.path === 'presale_project')).toBe(true)
    const selected = { ...data, presale_project: 7 }
    const result = cmd.prepare!(payload(cmd.fields, selected)) as Row
    expect(result.presale_project).toBe(7)
    for (const key of ['project_code', 'members', 'manager', 'project_mode']) expect(result).not.toHaveProperty(key)
    const normal = cmd.prepare!(payload(cmd.fields, { ...selected, project_mode: 'new' }))
    expect(normal).toMatchObject({ project_code: 'TEMP', manager: 8, members: [5] })
    expect(normal).not.toHaveProperty('presale_project')
  })

  it('签约：成员可搜索多选，收款节点按表格行排列，节点合计与报价不符时前端给出差额', async () => {
    const command = await salesCommand({ id: 3, status: 'quoted', manager: 1, name: '检测线', customer_name: '甲公司', quote_amount: '500000.00', equipment_quantity: 2 }, '签约')
    expect(command.fields.find(field => field.key === 'members')).toMatchObject({ searchableMulti: true })
    expect(command.fields.find(field => field.key === 'milestones')).toMatchObject({ dense: true })
    expect(command.notice?.text).toContain('甲公司 · 检测线 · 报价 500,000.00 元 · 设备 2 台')
    const mismatch = command.fields.find(field => field.key === 'milestone_mismatch')!
    expect(mismatch.visibleWhen!({ milestones: [{ amount: '300000' }, { amount: '100000.50' }] })).toBe(true)
    expect(mismatch.visibleWhen!({ milestones: [{ amount: '300000' }, { amount: '200000.00' }] })).toBe(false)
    expect(() => command.prepare!({ milestones: [{ amount: '300000' }, { amount: '100000.50' }] })).toThrow('差额 -99,999.50 元')
    const ok = { milestones: [{ amount: '300000' }, { amount: '200000' }] }
    expect(command.prepare!(ok)).toEqual(ok)
  })

  it('签约收款节点可按发货、验收起算：未选起算方式不提交天数，选了的天数转为整数', async () => {
    const command = await salesCommand({ id: 3, status: 'quoted', manager: 1, name: '检测线', quote_amount: '500000.00' }, '签约')
    const rows = command.fields.find(field => field.key === 'milestones')!.fields!
    expect(rows.map(field => field.key)).toEqual(['title', 'amount', 'trigger', 'trigger_days', 'due_date'])
    expect(rows.find(field => field.key === 'trigger')!.options!.map(option => option.value)).toContain('all_accepted')
    const prepared = command.prepare!({ milestones: [
      { title: '预付款', amount: '300000', trigger: '', trigger_days: '30', due_date: '2026-09-01' },
      { title: '验收款', amount: '200000', trigger: 'all_accepted', trigger_days: '15', due_date: '2026-12-01' },
    ] }) as Row
    expect(prepared.milestones).toEqual([
      { title: '预付款', amount: '300000', due_date: '2026-09-01' },
      { title: '验收款', amount: '200000', trigger: 'all_accepted', trigger_days: 15, due_date: '2026-12-01' },
    ])
    const reminder = command.fields.find(field => field.key === 'early_due_notice')!
    expect(reminder.visibleWhen!({ date: '2026-09-09', milestones: [{ trigger: 'all_accepted', due_date: '2026-09-01' }] })).toBe(false)
  })

  it('报价测算三项要么都填要么都不填，明细显示测算毛利率', async () => {
    const quote = await salesCommand({ id: 3, status: 'quoted', quote_amount: '100.00', estimate_materials: null }, '报价')
    expect(() => quote.prepare!({ amount: '100', estimate_materials: '50', estimate_labor: '', estimate_expenses: '' })).toThrow('三项')
    expect(quote.prepare!({ amount: '100', estimate_materials: '', estimate_labor: '', estimate_expenses: '', reason: '' })).toEqual({ amount: '100', reason: '' })
    expect(quote.prepare!({ amount: '100', estimate_materials: '50', estimate_labor: '0', estimate_expenses: '10' })).toMatchObject({ estimate_labor: '0' })
    const detail = await salesCommand({ id: 3, status: 'quoted', quote_amount: '100.00', estimate_materials: '50.00', estimate_labor: '20.00', estimate_expenses: '10.00', estimate_total: '80.00', estimated_margin: '20.0', estimated_by_name: '销售甲' }, '查看明细')
    expect(detail.initial!.estimate_text).toContain('测算毛利率 20.0%')
    expect(receivableDueText({ due_date: '2026-12-01', trigger_label: '全部终验收', trigger_days: 15, awaiting_trigger: true })).toBe('预计 2026-12-01（待全部终验收 + 15 天）')
    expect(receivableDueText({ due_date: '2026-12-16', trigger_label: '全部终验收', trigger_days: 15, awaiting_trigger: false })).toBe('2026-12-16（全部终验收 + 15 天）')
    expect(receivableDueText({ due_date: '2026-12-01', trigger_label: '' })).toBe('2026-12-01')
  })

  it('报价说明选填，编辑与取消销售的原因仍必填', async () => {
    const quote = await salesCommand({ id: 3, status: 'draft', manager: 1 }, '报价')
    expect(quote.fields.find(field => field.key === 'reason')).toMatchObject({ label: '报价说明', optional: true })
    const cancel = await salesCommand({ id: 3, status: 'draft', manager: 1 }, '取消销售')
    expect(cancel.fields.find(field => field.key === 'reason')?.optional).toBeUndefined()
  })

  it('销售明细与交付回款的金额统一千分位', async () => {
    const api = await import('../api')
    vi.mocked(api.read).mockResolvedValueOnce({ deliveries: [], receivables: [{ title: '验收款', balance: '150000.00', paid: '0.00', amount: '150000.00', credit_amount: '0.00' }] })
    const progress = await salesCommand({ id: 5, status: 'signed' }, '交付与回款')
    expect(progress.initial?.receivables[0]).toMatchObject({ balance: '150,000.00', amount: '150,000.00', paid: '0.00' })
    const detail = await salesCommand({ id: 5, status: 'signed', quote_amount: '500000.00', contract_amount: '500000.00', original_contract_amount: null }, '查看明细')
    expect(detail.initial).toMatchObject({ quote_amount: '500,000.00', contract_amount: '500,000.00', original_contract_amount: null })
  })

  it('销售经理兼财务查看自己负责的已签约销售单仍保留补充协议记录入口', () => {
    user.value = { id: 8, roles: ['sales_manager', 'finance'] }
    expect(actionNames('sales', { id: 5, status: 'signed', manager: 8 })).toEqual(['查看明细', '打印报价单', '交付与回款', '变更记录', '关联单据', '补充协议记录', '修改需求说明', '附件'])
    expect(actionNames('sales', { id: 6, status: 'signed', manager: 9 })).toEqual(['查看明细', '打印报价单', '交付与回款', '变更记录', '关联单据', '补充协议记录', '附件'])
    user.value = { id: 8, roles: ['sales_manager'] }
    expect(actionNames('sales', { id: 5, status: 'signed', manager: 8 })).toEqual(['查看明细', '打印报价单', '交付与回款', '变更记录', '关联单据', '修改需求说明', '附件'])
  })

  it('更正合同：已收款节点带原节点标识提交，可新增节点；调整工期按原因切换收款顺延默认值', async () => {
    const signed = { id: 9, status: 'signed', manager: 1, name: '焊接机', code: 'S1', can_correct: true, can_delay: true, can_unsign: true }
    expect(actionNames('sales', signed)).toEqual(expect.arrayContaining(['更正合同', '调整工期', '工期调整记录', '撤销签约']))
    vi.mocked(read).mockResolvedValueOnce({ contract_number: 'HT-1', date: '2026-10-01', contract_amount: '100.00', updated_at: 'v1', amended: false, milestones: [{ entry: 5, title: '预付款', amount: '100.00', due_date: '2026-10-20', trigger: '', trigger_days: 0, paid: '34000.00', invoiced: '0.00', reconciled: '0.00', minimum: '34000.00' }] })
    const correct = await salesCommand(signed, '更正合同')
    expect(correct.initial!.milestones[0].facts).toContain('已收 34,000.00')
    const payload = correct.prepare!({ ...correct.initial, reason: '金额填错', milestones: [{ ...correct.initial!.milestones[0], amount: '40000' }, { title: '验收款', amount: '80000', trigger: '', due_date: '2026-12-20' }] })
    expect(payload.milestones).toEqual([{ entry: 5, title: '预付款', amount: '40000', due_date: '2026-10-20' }, { title: '验收款', amount: '80000', due_date: '2026-12-20' }])
    expect(payload.expected_updated_at).toBe('v1')
    vi.mocked(read).mockResolvedValueOnce({ due_date: '2026-12-31', totals: { customer: 0, internal: 0 }, can_internal: false, results: [] })
    const delay = await salesCommand(signed, '调整工期')
    expect(delay.fields.find(field => field.key === 'cause')!.options).toHaveLength(1)
    expect(delay.initial?.shift_tasks).toBe(false)
    expect(await delay.onChange!.run({ cause: 'internal' }, 'cause')).toEqual({ shift_receivables: false })
  })

  it('更正合同：管理员可见并提交客户字段，非管理员隐藏客户字段', async () => {
    const signed = { id: 9, status: 'signed', manager: 1, name: '焊接机', code: 'S1', can_correct: true }
    vi.mocked(read).mockResolvedValueOnce({
      customer: 12,
      customer_name: '华南分公司',
      can_change_customer: true,
      contract_number: 'HT-1',
      date: '2026-10-01',
      contract_amount: '100.00',
      updated_at: 'v1',
      amended: false,
      milestones: [{ entry: 5, title: '预付款', amount: '100.00', due_date: '2026-10-20', trigger: '', trigger_days: 0, paid: '0.00', invoiced: '0.00', reconciled: '0.00', minimum: '0.00' }],
    })
    const adminCmd = await salesCommand(signed, '更正合同')
    expect(adminCmd.fields[0]).toMatchObject({ key: 'customer', label: '客户' })
    expect(adminCmd.initial?.customer).toBe(12)
    expect(adminCmd.prepare!({ ...adminCmd.initial, customer: 15, reason: '分公司填错' }).customer).toBe(15)

    vi.mocked(read).mockResolvedValueOnce({
      customer: 12,
      customer_name: '华南分公司',
      can_change_customer: false,
      contract_number: 'HT-1',
      date: '2026-10-01',
      contract_amount: '100.00',
      updated_at: 'v1',
      amended: false,
      milestones: [{ entry: 5, title: '预付款', amount: '100.00', due_date: '2026-10-20', trigger: '', trigger_days: 0, paid: '0.00', invoiced: '0.00', reconciled: '0.00', minimum: '0.00' }],
    })
    const gmCmd = await salesCommand(signed, '更正合同')
    expect(gmCmd.fields.some(field => field.key === 'customer')).toBe(false)
    expect(gmCmd.prepare!({ ...gmCmd.initial, reason: '改合同号' })).not.toHaveProperty('customer')
  })
})
