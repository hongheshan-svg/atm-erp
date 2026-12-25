import { beforeEach, describe, expect, it, vi } from 'vitest'
import { all, read } from '../api'
import { actionCommand, actionNames, createCommand } from '../business'
import { user } from '../session'
import { defaults, fieldIssues, payload } from '../forms'
import { navigation } from '../navigation'
import { userFields } from './settings'

vi.mock('../api', () => ({ all: vi.fn(), read: vi.fn(), write: vi.fn() }))

describe('模块边界', () => {
  it('兼岗菜单合并，销售写权限仍区分本人和他人', () => {
    user.value = { id: 7, role: 'sales_manager', roles: ['sales_manager', 'purchaser'] }
    expect(navigation().map(n => n.key)).toContain('purchases')
    expect(navigation().map(n => n.key)).not.toContain('finance')
    expect(actionNames('sales', { status: 'quoted', manager: 7 })).toContain('签约')
    user.value = { id: 7, roles: ['sales_manager', 'finance'] }
    expect(actionNames('sales', { status: 'quoted', manager: 8 })).not.toContain('签约')
    expect(actionNames('sales', { status: 'quoted', manager: 7 })).toContain('签约')
    expect(userFields().find(f => f.key === 'roles')?.type).toBe('checks')
  })
  it('销售经理的签约交接与菜单不继承项目管理权限', async () => {
    user.value = { id: 7, role: 'sales_manager' }
    expect(navigation().map(n => n.key)).toEqual(['workbench', 'sales', 'inbox', 'hr', 'masterdata', 'settings'])
    expect(userFields().find(f => f.key === 'roles')?.options).toContainEqual({ value: 'sales_manager', label: '销售经理' })
    vi.mocked(all).mockResolvedValue([{ id: 7, role: 'sales_manager' }, { id: 8, role: 'manager' }, { id: 9, role: 'finance' }])
    const create = await createCommand('sales')
    expect(create.fields.find(f => f.key === 'manager')?.options?.map(o => o.value)).toEqual([7])
    const sign = await actionCommand('sales', { id: 1, manager: 7, status: 'quoted' }, '签约')
    expect(sign.fields.find(f => f.key === 'manager')?.options?.map(o => o.value)).toEqual([8])
    expect(sign.fields.find(f => f.key === 'manager')?.initial).toBeUndefined()
    expect(actionNames('sales', { status: 'signed', manager: 7 })).toEqual(['查看明细', '打印报价单', '交付与回款', '变更记录', '关联单据', '修改需求说明', '附件'])
    expect(actionNames('purchases', { status: 'submitted' })).not.toContain('批准采购')
  })
  it('项目经理只关联待签单，销售签约沿用售前项目，旧暂存不能改绑或重建', async () => {
    user.value = { id: 7, role: 'manager', roles: ['manager', 'purchase_manager'] }
    const project = { id: 5, project_type: 'presale', status: 'active', requires_delivery: false }
    expect(actionNames('projects', project)).toContain('关联待签销售单')
    expect(actionNames('projects', { ...project, project_type: 'sales', has_sale: true })).not.toContain('关联待签销售单')
    const link = await actionCommand('projects', project, '关联待签销售单')
    expect(link.prepare!({ sale_code: ' S8 ', quote_amount: '1', reason: '核对' })).toEqual({ sale_code: 'S8', reason: '核对' })
    const associated = { ...project, pending_sale_code: 'S8' }
    expect(actionNames('projects', associated)).toContain('解除待签关联')
    expect((await actionCommand('projects', associated, '解除待签关联')).prepare!({ reason: '误选' })).toEqual({ unlink: true, sale_code: 'S8', reason: '误选' })
    const sale = { id: 9, manager: 3, status: 'quoted', pending_project: 5, pending_project_code: 'A5', quote_amount: '10' }
    expect(actionNames('sales', sale)).not.toContain('签约')
    user.value = { id: 3, role: 'sales_manager' }
    const sign = await actionCommand('sales', sale, '签约')
    expect(sign.notice?.text).toContain('A5')
    expect(sign.fields.map(f => f.key)).not.toContain('project_mode')
    const body = sign.prepare!({ manager: 8, members: [1], presale_project: 99, milestones: [{ title: '款', amount: '10' }] })
    expect(body).toMatchObject({ expected_pending_project: 5 })
    expect(body).not.toHaveProperty('manager')
    expect(body).not.toHaveProperty('presale_project')
  })
  it('编码规则带版本且无日期可提交，物料仅新建时可手工编码', async () => {
    user.value = { role: 'admin' }
    const c = await actionCommand('codes', { id: 1, revision: 2, date_format: '' }, '编辑')
    expect(c.initial?.date_format).toBe('none')
    expect(c.prepare?.({ date_format: 'none' })).toEqual({ date_format: '', expected_revision: 2 })
    expect((await createCommand('items')).fields.some(f => f.key === 'code')).toBe(true)
    expect((await actionCommand('items', { id: 1 }, '编辑')).fields.some(f => f.key === 'code')).toBe(false)
    expect((await actionCommand('sales', { id: 1, status: 'quoted' }, '签约')).fields.some(f => f.key === 'contract_number')).toBe(true)
    user.value = { role: 'manager' }
    expect(actionNames('codes', { id: 1 })).toEqual([])
  })
  it('项目规范入口只向管理员开放，提交固定规则和原版本且不提交计数', async () => {
    const row = { id: 1, key: 'project', revision: 3, counter: 40, prefix: 'PRJ' }
    user.value = { role: 'admin' }
    expect(actionNames('codes', row)).toContain('应用项目规范')
    const command = await actionCommand('codes', row, '应用项目规范')
    expect(command.prepare?.({ reason: '按公司规范', counter: 0, prefix: 'BAD' })).toEqual({ prefix: 'ATM', date_format: 'YY', padding: 2, reset_cycle: 'year', reason: '按公司规范', expected_revision: 3 })
    expect(actionNames('codes', { ...row, prefix: 'ATM', date_format: 'YY', padding: 2, reset_cycle: 'year' })).not.toContain('应用项目规范')
    expect(actionNames('codes', { ...row, key: 'item' })).not.toContain('应用项目规范')
    user.value = { role: 'manager' }
    expect(actionNames('codes', row)).not.toContain('应用项目规范')
  })
  beforeEach(() => {
    vi.clearAllMocks()
    user.value = { role: 'manager' }
    vi.mocked(all).mockResolvedValue([])
  })

  it('超预算审批明确确认并携带服务端快照，不提交展示金额', async () => {
    vi.mocked(read).mockResolvedValue({ over_budget: true, configured: true, warnings: ['超预算'],
      purchase_amount: '400', occupied_total: '400', purchase_net: '400', snapshot: 'latest' })
    const command = await actionCommand('purchases', { id: 8, status: 'submitted' }, '批准采购')
    expect(command.path).toBe('/business/purchases/8/approve-over-budget/')
    expect(command.fields.find(f => f.key === 'confirmed')?.initial).toBe(false)
    expect(command.prepare?.({ reason: '交期需要', confirmed: true, purchase_amount: '1' })).toEqual({
      reason: '交期需要', confirmed: true, expected_snapshot: 'latest',
    })
    vi.mocked(read).mockResolvedValue({ over_budget: false, configured: false, purchase_amount: '400' })
    const normal = await actionCommand('purchases', { id: 8 }, '批准采购')
    expect(normal.path).toBe('/business/purchases/8/approve/')
    expect(normal.notice?.text).toContain('未设置预算')
  })

  it('采购经理仅使用采购预算摘要，普通与超预算审批不请求项目成本', async () => {
    user.value = { id: 8, roles: ['purchase_manager'] }
    const summary = { scope: 'purchasing', over_budget: true, configured: true, warnings: ['材料预算超额'], purchase_amount: '400', materials_occupied: '600', materials_budget: '500', purchase_net: '600', snapshot: 'procurement-snapshot' }
    vi.mocked(read).mockResolvedValue(summary)
    const command = await actionCommand('purchases', { id: 8, status: 'submitted', can_approve: true }, '批准采购')
    expect(read).toHaveBeenCalledExactlyOnceWith('/business/purchases/8/budget-check/')
    expect(command.notice?.text).toContain('材料占用 ¥600')
    expect(command.notice?.text).toContain('材料预算 ¥500')
    expect(command.notice?.text).not.toContain('实际＋在途')
    expect(command.notice?.text).not.toContain('undefined')
    expect(command.prepare?.({ reason: '确认供应商交期', confirmed: true })).toEqual({ reason: '确认供应商交期', confirmed: true, expected_snapshot: 'procurement-snapshot' })
    vi.mocked(read).mockResolvedValue({ ...summary, over_budget: false, warnings: [] })
    const normal = await actionCommand('purchases', { id: 8, can_approve: true }, '批准采购')
    expect(normal.path).toBe('/business/purchases/8/approve/')
    expect(normal.notice?.text).toContain('预算检查通过')
    expect(vi.mocked(read).mock.calls.every(([path]) => path === '/business/purchases/8/budget-check/')).toBe(true)
  })

  it('工程师项目附件仅开放技术分类，不提供合同或财务凭据', async () => {
    user.value = { id: 8, roles: ['electrical_engineer'] }
    const command = await createCommand('documents', 1)
    expect(command.fields.find(field => field.key === 'category')?.options?.map(option => option.value)).toEqual(['drawing', 'delivery', 'other'])
  })

  it('上传分类名称与附件列表一致，按岗位开放合同和结算凭证', async () => {
    user.value = { id: 1, roles: ['manager', 'finance'] }
    const command = await createCommand('documents', 1)
    expect(command.fields.find(field => field.key === 'category')?.options).toEqual([
      { value: 'drawing', label: '图纸' }, { value: 'contract', label: '合同' }, { value: 'receipt', label: '结算凭证' },
      { value: 'delivery', label: '交付验收' }, { value: 'other', label: '其他' },
    ])
  })

  it('上传项目候选与服务端一致：已结项不可选，已取消项目只能补传结算凭证', async () => {
    user.value = { id: 1, roles: ['manager', 'finance'] }
    const command = await createCommand('documents')
    const field = command.fields.find(item => item.key === 'project')!
    const accept = (category: string) => field.remoteFilterFor!({ category })
    for (const category of ['drawing', 'contract', 'delivery', 'other', '']) {
      expect([{ status: 'active' }, { status: 'cancelled' }, { status: 'closed' }].map(accept(category))).toEqual([true, false, false])
    }
    expect([{ status: 'active' }, { status: 'cancelled' }, { status: 'closed' }].map(accept('receipt'))).toEqual([true, true, false])
    // 同一范围返回同一个函数，远程选择框只在范围真正变化时重新校验已选项目。
    expect(accept('drawing')).toBe(accept('other'))
    expect(accept('receipt')).not.toBe(accept('drawing'))
  })

  it('冲销后保留流水，但不再提供重复冲销和工时更正', () => {
    user.value = { role: 'finance' }
    expect(actionNames('payments', { reversal_of: null, reversed_by: null })).toContain('冲销付款')
    expect(actionNames('payments', { reversal_of: null, reversed_by: 2 })).not.toContain('冲销付款')
    expect(actionNames('payments', { reversal_of: 1, reversed_by: null })).not.toContain('冲销付款')
    expect(actionNames('payments', { reversal_of: null, reversed_by: 2 })).toContain('补录凭证')
    user.value = { role: 'manager' }
    expect(actionNames('time', { hours: '3', reversed_by: null, can_amend: true })).toContain('更正工时')
    expect(actionNames('time', { hours: '3', reversed_by: 4 })).toEqual([])
  })

  it('更正工时沿用原日期与工时，更正原因留空必须由更正人填写', async () => {
    user.value = { id: 3, roles: ['manager'] }
    const entry = { id: 5, task: 2, project: 1, user: 9, date: '2026-11-02', hours: '3.00', reason: '装配二号工位', can_amend: true }
    const command = await actionCommand('time', entry, '更正工时')
    expect(command.path).toBe('/business/time/5/amend/')
    expect(command.fields.map(f => f.key)).toEqual(['date', 'hours', 'reason'])
    expect(command.fields.find(f => f.key === 'reason')?.optional).toBeFalsy()
    expect(command.initial).toEqual({ date: '2026-11-02', hours: '3.00' })
  })

  it('兼任采购经理的项目经理添加安装人员，不提交合同字段或暂存的交期', async () => {
    user.value = { id: 7, roles: ['manager', 'purchase_manager'] }
    vi.mocked(all).mockResolvedValue([])
    const r = { id: 4, status: 'active', has_sale: true, manager: 7, members: [3], kickoff_date: '2026-01-01' }
    const cmd = await actionCommand('projects', r, '编辑项目')
    expect(cmd.fields.map(f => f.key)).toEqual(['manager', 'members', 'kickoff_date', 'plan_due_date', 'reason'])
    const stale = { ...r, name: '暂存项目名', requirements: '旧说明', due_date: '2027-01-01', reason: '派工' }
    expect(cmd.prepare!({ ...stale, members: [3, 8] })).toEqual({ members: [3, 8], reason: '派工' })
    expect(cmd.prepare!({ ...stale, kickoff_date: '' })).toEqual({ kickoff_date: null, reason: '派工' })
    expect(cmd.prepare!({ ...stale, members: [] })).toEqual({ members: [], reason: '派工' })
    expect(cmd.prepare!({ ...stale, plan_due_date: '2027-02-01' })).toEqual({ due_date: '2027-02-01', reason: '派工' })
    const dated = await actionCommand('projects', { ...r, due_date: '2027-02-01' }, '编辑项目')
    const form = { ...dated.initial, members: [3, 8], reason: '派工' }
    expect(dated.prepare!(payload(dated.fields, form))).toEqual({ members: [3, 8], reason: '派工' })
    expect(dated.prepare!(payload(dated.fields, { ...form, plan_due_date: '' }))).toEqual({ members: [3, 8], due_date: null, reason: '派工' })
  })

  it('无销售合同的已交付项目也隐藏交付约定编辑', async () => {
    const command = await actionCommand('projects', { id: 1, status: 'delivering', contract_date: null }, '编辑项目')
    expect(command.fields.map(f => f.key)).not.toContain('equipment_quantity')
    expect(command.fields.map(f => f.key)).not.toContain('warranty_months')
    expect(command.fields.map(f => f.key)).toContain('requirements')
  })

  it('项目负责人只列管理员和项目经理，兼岗按角色集合判断', async () => {
    vi.mocked(all).mockImplementation(async path => path === '/auth/directory/' ? [
      { id: 1, roles: ['member'], display_name: '装配员' },
      { id: 2, roles: ['purchaser', 'manager'], display_name: '兼岗经理' },
      { id: 3, roles: ['admin'], display_name: '管理员' },
    ] : [])
    const command = await createCommand('projects')
    expect(command.fields.find(f => f.key === 'manager')?.options?.map(o => o.value)).toEqual([2, 3])
  })

  it('已完成任务可补录工时，取消任务不提供入口', () => {
    user.value = { role: 'member', id: 7 }
    expect(actionNames('tasks', { status: 'done', assignee: 7, kind: 'test' })).toEqual(['查看工时'])
    expect(actionNames('tasks', { status: 'cancelled', assignee: 7, kind: 'test' })).toEqual(['查看工时'])
    expect(actionNames('tasks', { status: 'done', assignee: 8, kind: 'test' })).toEqual(['查看工时'])
  })

  it('销售表单不依赖项目或库存接口，签约负责交接人员', async () => {
    user.value = { role: 'general_manager' }
    vi.mocked(all).mockImplementation(async (path) => {
      if (path.includes('/projects/') || path.includes('/stocks/'))
        throw new Error('无关模块不可用')
      return []
    })
    const create = await createCommand('sales')
    expect(create.path).toBe('/business/sales/')
    // 只取人员名单；客户走 RemoteSelect 分页搜索，不再预载全量往来单位。
    expect(all).toHaveBeenCalledExactlyOnceWith('/auth/directory/')
    const customerField = create.fields.find(f => f.key === 'customer')!
    expect(customerField.remotePath).toBe('/business/partners/')
    expect(customerField.remoteFilter?.({ kind: 'supplier' })).toBe(false)
    const sign = await actionCommand('sales', { id: 7, manager: 2, quote_amount: '100' }, '签约')
    expect(sign.path).toBe('/business/sales/7/sign/')
    expect(sign.fields.map((f) => f.key)).toEqual(['date', 'contract_number', 'project_mode', 'presale_project', 'project_code', 'manager', 'members', 'milestones', 'milestone_mismatch', 'early_due_notice'])
    expect(actionNames('projects', { status: 'quoted' })).not.toContain('签约')
    expect(actionNames('sales', { status: 'quoted' })).toContain('签约')
  })

  it('基础资料和用户维护不请求业务模块目录', async () => {
    await createCommand('items')
    await createCommand('partners')
    user.value = { role: 'admin' }
    await createCommand('users')
    expect(all).not.toHaveBeenCalled()
  })

  it('设置与基础资料编辑保持各自字段，用户密码可留空', async () => {
    const item = await actionCommand('items', { id: 1 }, '编辑')
    expect(item.fields.map(f => f.key)).toEqual(['name', 'specification', 'drawing_number', 'drawing_revision', 'product_category', 'brand', 'part_type', 'unit', 'safety_stock', 'lead_days', 'purchase_url', 'duplicate_reason', 'is_active'])
    const coded = await actionCommand('items', { id: 1, product_category: '11' }, '编辑')
    expect(coded.fields.filter(f => f.displayOnly).map(f => f.key)).toEqual(['specification', 'drawing_number', 'drawing_revision', 'product_category'])
    const account = await actionCommand('users', { id: 2 }, '编辑')
    expect(account.fields.find(f => f.key === 'password')?.optional).toBe(true)
    expect(account.fields.filter(f => f.key === 'is_active')).toHaveLength(1)
    const company = await actionCommand('company', { id: 1 }, '编辑')
    expect(company.fields.map(f => f.key)).toEqual(['name', 'tax_id', 'bank_name', 'bank_account', 'address', 'phone'])
    await expect(actionCommand('audit', { id: 1 }, '编辑')).rejects.toThrow('不支持')
  })

  it('被连续输错密码锁定的账号显示锁定状态，管理员可解除', async () => {
    user.value = { id: 1, roles: ['admin'] }
    const locked = { id: 2, username: 'zhang', display_name: '张三', login_locked_until: '2026-12-10T00:15:00Z' }
    expect(actionNames('users', locked)).toContain('解除登录锁定')
    expect(actionNames('users', { ...locked, login_locked_until: null })).not.toContain('解除登录锁定')
    const unlock = await actionCommand('users', locked, '解除登录锁定')
    expect(unlock.path).toBe('/auth/users/2/unlock-login/')
    expect(unlock.fields).toEqual([])
    expect(unlock.notice?.text).toContain('2026-12-10 08:15')
    user.value = { id: 3, roles: ['manager'] }
    expect(actionNames('users', locked)).not.toContain('解除登录锁定')
  })

  it('销售编辑保留原值和版本，提示重新报价', async () => {
    const row = { id: 7, name: '原销售', updated_at: '2026-09-09T00:00:00Z' }
    const command = await actionCommand('sales', row, '编辑销售')
    expect(command.initial).toEqual(row)
    // 需求说明、计划交期清空后提交空值，服务端才会清除原值。
    expect(command.prepare?.({ name: '更正' })).toEqual({ name: '更正', requirements: '', due_date: null, expected_updated_at: row.updated_at })
    expect(command.prepare?.({ name: '更正', requirements: '新需求', due_date: '2026-12-01' })).toEqual({ name: '更正', requirements: '新需求', due_date: '2026-12-01', expected_updated_at: row.updated_at })
    expect(command.fields.find(f => f.key === 'reason')?.hint).toContain('重新报价')
  })

  it('新建内部项目不强制客户，不显示交付字段，结项和销售交付入口互斥', async () => {
    user.value = { id: 1, roles: ['manager'] }
    vi.mocked(all).mockResolvedValue([{ id: 1, roles: ['manager'] }])
    const cmd = await createCommand('projects')
    const data = { ...defaults(cmd.fields), name: '研发测试', manager: 1 }
    expect(fieldIssues(cmd.fields, data).some(issue => issue.path === 'customer')).toBe(true)
    const internal = { ...data, project_type: 'research' }
    expect(fieldIssues(cmd.fields, internal)).toEqual([])
    expect(payload(cmd.fields, internal)).toEqual({ name: '研发测试', manager: 1, project_type: 'research', members: [] })
    const row = { status: 'active', requires_delivery: false }
    expect(actionNames('projects', row)).toContain('结项')
    expect(actionNames('projects', row)).not.toContain('发货')
    expect(actionNames('projects', { ...row, status: 'closed' })).not.toContain('登记售后')
    expect(actionNames('projects', { ...row, requires_delivery: true })).not.toContain('结项')
  })

  it('编辑表单清空选填项时提交空值，已编码物料的只读字段不提交', async () => {
    user.value = { id: 1, roles: ['admin'] }
    vi.mocked(all).mockResolvedValue([])
    vi.mocked(read).mockResolvedValue({ id: 3, project: 1, status: 'active', manager: 1, members: [] })
    const project = await actionCommand('projects', { id: 1, status: 'active', manager: 1, requirements: '旧需求', due_date: '2026-12-01' }, '编辑项目')
    expect(project.prepare?.({ name: '项目', reason: '交期未定' })).toEqual({ name: '项目', reason: '交期未定', requirements: '', due_date: null })
    const task = await actionCommand('tasks', { id: 3, project: 1, status: 'open', title: '装配', description: '旧要求' }, '编辑任务')
    expect(task.prepare?.({ title: '装配', reason: '要求作废' })).toEqual({ title: '装配', reason: '要求作废', description: '' })
    const company = await actionCommand('company', { id: 1, name: '公司', address: '旧地址', phone: '123' }, '编辑')
    expect(company.prepare?.({ name: '公司' })).toEqual({ name: '公司', address: '', phone: '', tax_id: '', bank_name: '', bank_account: '' })
    expect((await actionCommand('users', { id: 2 }, '编辑')).prepare).toBeUndefined()
    const item = await actionCommand('items', { id: 1, specification: '旧规格' }, '编辑')
    expect(item.prepare?.({ name: '电机', unit: '台' })).toEqual({ name: '电机', unit: '台', brand: '', part_type: '', purchase_url: '', safety_stock: '0', lead_days: '0', specification: '', drawing_number: '', drawing_revision: '' })
    const coded = await actionCommand('items', { id: 1, product_category: '11' }, '编辑')
    expect(coded.prepare?.({ name: '电机', unit: '台' })).toEqual({ name: '电机', unit: '台', brand: '', part_type: '', purchase_url: '', safety_stock: '0', lead_days: '0' })
  })

  it('签约后仅总经理可签补充协议，项目经理与财务只读', () => {
    expect(actionNames('sales', { status: 'signed', can_transfer: true })).toEqual(['查看明细', '打印报价单', '交付与回款', '变更记录', '关联单据', '补充协议记录', '附件'])
    user.value = { role: 'general_manager' }
    expect(actionNames('sales', { status: 'signed', can_transfer: true })).toEqual(['查看明细', '打印报价单', '交付与回款', '变更记录', '关联单据', '补充协议记录', '修改需求说明', '签订补充协议', '转交负责人', '附件'])
    expect(actionNames('sales', { status: 'signed', can_transfer: false })).toEqual(['查看明细', '打印报价单', '交付与回款', '变更记录', '关联单据', '补充协议记录', '修改需求说明', '签订补充协议', '附件'])
    user.value = { role: 'finance' }
    expect(actionNames('sales', { status: 'signed', can_transfer: true })).toEqual(['查看明细', '打印报价单', '交付与回款', '变更记录', '关联单据', '补充协议记录', '附件'])
    expect(actionNames('sales', { status: 'quoted' })).toEqual(['查看明细', '打印报价单', '附件'])
  })

  it('总经理可撤销填错的已签约合同，项目经理、销售负责人和财务看不到；撤销须填原因', async () => {
    expect(actionNames('sales', { status: 'signed', can_unsign: true })).not.toContain('撤销签约')
    user.value = { role: 'general_manager' }
    expect(actionNames('sales', { status: 'signed', can_unsign: true })).toContain('撤销签约')
    expect(actionNames('sales', { status: 'signed', can_unsign: false })).not.toContain('撤销签约')
    const command = await actionCommand('sales', { id: 3, code: 'SO-3', name: '填错合同', status: 'signed', can_unsign: true }, '撤销签约')
    expect(command.path).toBe('/business/sales/3/unsign/')
    expect(command.fields.find(f => f.key === 'reason')?.optional).toBeFalsy()
    user.value = { id: 7, role: 'sales_manager' }
    expect(actionNames('sales', { status: 'signed', manager: 7, can_unsign: true })).not.toContain('撤销签约')
    user.value = { role: 'finance' }
    expect(actionNames('sales', { status: 'signed', can_unsign: true })).not.toContain('撤销签约')
  })
})

describe('修改项目号', () => {
  it('项目经理可在取消以外的状态修改项目号，提交新号和原因', async () => {
    user.value = { id: 1, role: 'manager' }
    expect(actionNames('projects', { id: 1, status: 'active' })).toContain('修改项目号')
    expect(actionNames('projects', { id: 1, status: 'closed' })).toContain('修改项目号')
    expect(actionNames('projects', { id: 1, status: 'cancelled' })).not.toContain('修改项目号')
    expect(actionNames('projects', { id: 1, status: 'active', can_manage: false })).not.toContain('修改项目号')
    const command = await actionCommand('projects', { id: 7, status: 'active', code: 'ATM2601' }, '修改项目号')
    expect(command.path).toBe('/business/projects/7/change-code/')
    expect(command.fields.map(field => field.key)).toEqual(['code', 'reason'])
    expect(command.initial).toEqual({ code: 'ATM2601' })
    expect(command.fields[0].hint).toContain('原项目号 ATM2601')
  })
})
