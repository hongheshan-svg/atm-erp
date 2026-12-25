import { projectTypes } from '../resource-ui'
import { money } from '../utils/money'
import { fromScaled, QUANTITY_SCALE, toScaled } from '../utils/decimal'
import { disciplineField } from './milestones'
import { codeField } from './shared'
import { today } from '../forms'
import { daysUntil, executorField, milestoneFields, personField, taskAssignees, taskElapsedLabel, taskVarianceLabel } from './milestones'
import type { Catalog } from '../catalog'
import { customer } from './shared'
import { participants } from './shared'
import { project } from './shared'
const salesProject = (data: Row) => !data.project_type || data.project_type === 'sales'
export const projectFields = (c: Catalog, record?: Row): Field[] => [
  ...(!record || (record.status === 'active' && !record.has_sale && !record.is_stock_pool) ? [{
    ...select('project_type', '项目类型', Object.entries(projectTypes)
      .filter(([value]) => record?.project_type !== 'presale' || value !== 'sales')
      .map(([value, label]) => ({ value, label }))),
    initial: 'sales', hint: '销售项目须交付验收。其他类型可直接内部结项，售前项目签约时可转正式。',
  }] : []),
  { ...t('name', '项目名称'), visibleWhen: salesProject },
  { ...t('name', '项目名称'), visibleWhen: data => data.project_type === 'presale',
    placeholder: '填写售前项目暂定名称', hint: '签约后按销售单更新项目名称，项目编号不变。' },
  { ...t('name', '项目名称'), visibleWhen: data => !salesProject(data) && data.project_type !== 'presale',
    placeholder: '填写内部立项名称', hint: '可使用研发课题、试制样机或自用设备的名称。' },
  customer('customer', '客户', { visibleWhen: salesProject }),
  customer('customer', '客户', { optional: true, visibleWhen: data => !salesProject(data) }),
  select('manager', '负责人', options(c.users.filter(u => hasRoles(u, ['admin', 'general_manager', 'manager'])))),
  // 成员决定谁能看到项目、被派工和当专业主管：用可搜索的多选，单击即可增减，不会误清空原有成员。
  { key: 'members', label: '项目成员', type: 'multi', searchableMulti: true, optional: true, options: options(c.users) },
  t('requirements', '需求说明', true),
  { ...date('kickoff_date', '项目启动日期', true), hint: '按项目排期填写，可早于销售签约日期。' },
  { ...date('due_date', '计划交期', true), hint: '用于项目排期和逾期提醒。调整计划交期不会修改合同交期、任务或收款日期。' },
  { ...qty, key: 'equipment_quantity', label: '设备数量', initial: 1, visibleWhen: salesProject },
  { key: 'warranty_months', label: '质保月数', initial: 12, visibleWhen: salesProject },
]
// 派工只能落在自己有生产管理权限、且仍在执行或交付中的项目上。
const taskProject = (): Field =>
  project({
    remoteFilter: (row: Row) => ['active', 'delivering'].includes(String(row.status)) && productionProject(row),
  })
export const taskFields = (c: Catalog, canDesign = manager(), scope?: Row | null, metadata: Row = { stages: [], nodes: [] }): Field[] => [
  taskProject(),
  ...milestoneFields(c, metadata, scope, canDesign),
]
import { all, read } from '../api'
import { catalog } from '../catalog'
import { options } from '../catalog'
import { deliveryNoteUser, manager, hasRoles, production, productionProject, taskManager, taskConfirmer, timeAmender, serviceRegistrar } from '../session'
import { can, user } from '../session'
import type { Command } from '../types'
import type { Field } from '../types'
import type { Row } from '../types'
import type { Column } from '../types'
import { t } from './shared'
import { date } from './shared'
import { select } from './shared'
import { reason } from './shared'
import { qty } from './shared'
import { C } from './shared'
import { endpoint, ledgerStatus } from './shared'
import { display } from './shared'
// 列表上的任务完成进度；尚未安排任务时明确说明，而不是显示 0/0。
export function taskProgressLabel(row: Row): string {
  if (row.task_total == null) return '—'
  if (!row.task_total) return '未安排任务'
  return `${row.task_done} / ${row.task_total}（${Math.round((row.task_done / row.task_total) * 100)}%）`
}
// 执行中、交付中的项目在交期下方给出剩余天数；已逾期由列表的逾期标记显示天数。
export function projectDueFlag(row: Row) {
  if (!['active', 'delivering'].includes(row.status)) return undefined
  const left = daysUntil(row.due_date)
  if (left == null) return undefined
  return left < 0 ? { text: `已逾期 ${-left} 天`, risk: true } : left === 0 ? { text: '今天到期', risk: true } : { text: `剩 ${left} 天` }
}
// 已开工的待完成任务显示「进行中」；验收和业务同步节点没有开工动作，仍按原状态显示。
export function taskStatusLabel(row: Row): string {
  if (row.status === 'open' && row.started_date && row.kind !== 'acceptance' && !row.system_managed) return '进行中'
  return display(row.status)
}
// 逾期、延期、提前天数并进计划日期格（实际完成日期作为第二行跟在下面），不用横向滚动到「提前／延期」列。
export function taskDueFlag(row: Row) {
  if (row.status === 'done') return taskCompletionFlag(row)
  if (row.status !== 'open' || !(Number(row.schedule_variance_days) > 0)) return undefined
  return { text: `已逾期 ${row.schedule_variance_days} 天`, risk: true }
}
export function taskCompletionFlag(row: Row) {
  const days = Number(row.schedule_variance_days)
  if (row.status !== 'done' || row.schedule_variance_days == null || !days) return undefined
  return days > 0 ? { text: `延期 ${days} 天`, risk: true } : { text: `提前 ${-days} 天` }
}
// 交付批次进度由后端按本批安装、验收任务推导。
const deliveryStages: Record<string, string> = { installing: '待安装', awaiting_acceptance: '待验收', accepted: '已验收' }
export const columns: Record<string, Column[]> = {
  projects: [
    C('code', '项目编号'),
    C('name', '项目名称'),
    { key: 'project_type', label: '项目类型', format: row => row.pending_sale_code ? `售前 · 待签 ${row.pending_sale_code}` : projectTypes[row.project_type] || '销售项目' },
    C('customer_name', '客户'),
    C('manager_name', '负责人'),
    C('status', '状态'),
    { key: 'task_done', label: '任务进度', format: taskProgressLabel, flag: row => Number(row.task_overdue) > 0 ? { text: `${row.task_overdue} 项逾期`, risk: true } : undefined },
    { ...C('due_date', '计划交期'), flag: projectDueFlag },
  ],
  tasks: [
    C('title', '任务名称'),
    C('project_name', '项目'),
    C('stage_label', '阶段'),
    C('milestone_label', '里程碑节点'),
    { key: 'batch_no', label: '交付批次', format: row => (row.batch_no ? `第 ${row.batch_no} 批` : '通用') },
    C('assignee_name', '执行人'),
    C('discipline_label', '负责专业'),
    C('supervisor_name', '负责主管'),
    { key: 'status', label: '状态', format: taskStatusLabel },
    C('logged_hours', '已登记工时'),
    { ...C('due_date', '计划完成日期'), flag: taskDueFlag },
    C('completed_date', '实际完成日期'),
    C('started_date', '实际开始日期'),
    { key: 'elapsed_days', label: '任务历时', format: taskElapsedLabel },
    { key: 'schedule_variance_days', label: '提前／延期', format: taskVarianceLabel },
  ],
  deliveries: [
    C('code', '交付批次'),
    { key: 'stage', label: '批次进度', format: row => deliveryStages[row.stage] || (row.accepted_date ? '已验收' : '待验收') },
    C('quantity', '设备数量'),
    C('shipped_date', '发货日'),
    C('installer_name', '安装人'),
    C('acceptor_name', '验收负责人'),
    C('accepted_date', '验收日'),
    C('warranty_until', '质保截止'),
  ],
  time: [
    C('task_title', '任务'),
    C('project_name', '项目'),
    C('user_name', '人员'),
    C('date', '日期'),
    C('hours', '工时'),
    C('reason', '说明'),
    C('reversal_of', '冲销原记录'),
    { key: 'reversed_by', label: '记录状态', format: ledgerStatus },
  ],
}
export function createLabel(resource: string) {
  return (
    (
      { projects: manager() && '新建项目', tasks: (manager() || production()) && '新建任务' } as Record<
        string,
        string | boolean
      >
    )[resource] || ''
  )
}
export async function createCommand(resource: string, projectId?: number): Promise<Command> {
  // 人员名单很短，仍然一次取回；项目、客户和物料改走远程分页。
  const c = await catalog(['users'])
  let fields: Field[] = []
  const path = endpoint(resource)
  // 负责人默认填当前用户（与新建销售一致），当前用户不在负责人候选里时留空。
  if (resource === 'projects') fields = [codeField('项目编号'), ...projectFields(c).map(field => field.key === 'manager' && field.options?.some(option => option.value === user.value?.id) ? { ...field, initial: user.value?.id } : field)]
  if (resource === 'tasks') {
    const scope = projectId ? await read(`/business/projects/${projectId}/`) : null
    if (scope && !productionProject(scope)) throw new Error('没有当前项目的生产派工权限，请刷新项目后重试。')
    const canDesign = manager() && (scope ? scope.can_manage !== false : true)
    const metadata = await read('/business/tasks/milestone-template/', projectId ? { project: projectId } : {})
    fields = taskFields(c, canDesign, scope, metadata).map(field => field.key === 'project' && projectId ? { ...field, readonly: true } : field)
  }
  return {
    title: String(createLabel(resource)),
    path,
    fields,
    initial: projectId ? { project: projectId } : {},
    // 已签约销售会自动生成执行项目：在表单顶部提醒，避免同一合同再手工建一个重复项目。
    ...(resource === 'projects' ? { notice: { type: 'warning' as const, text: '已签约的销售单会自动关联执行项目，请勿重复建项。签约前已开始设计或采购的，请选「售前项目」，并将经办销售经理加入成员。' } } : {}),
    ...(resource === 'tasks' && projectId ? { prepare: (data: Row) => ({ ...data, project: projectId }) } : {}),
  }
}
export function actionNames(resource: string, r: Row): string[] {
  const a: string[] = []
  if (resource === 'deliveries') {
    a.push('查看配套清单', ...(deliveryNoteUser() ? ['送货单'] : []), '打印发货/验收单', 'FAT/SAT 整改清单')
    if (r.can_edit_metadata !== false && (manager() || production())) a.push('维护交付资料')
    if (r.can_correct_ship_date && manager()) a.push('更正发货日期')
  }
  if (resource === 'projects') {
    if (manager() && r.can_manage !== false) {
      if (!['closed', 'cancelled'].includes(r.status)) a.push('编辑项目')
      if (r.project_type === 'presale' && r.status === 'active' && !r.has_sale) {
        a.push(r.pending_sale_code ? '解除待签关联' : '关联待签销售单')
      }
      if (r.status !== 'cancelled') a.push('修改项目号')
      if (['draft', 'quoted', 'active'].includes(r.status)) a.push('取消项目')
      if (r.requires_delivery !== false && ['active', 'delivering'].includes(r.status)) a.push('发货')
      if (r.status === (r.requires_delivery === false ? 'active' : 'warranty')) a.push('结项')
      if (['closed', 'cancelled'].includes(r.status)) a.push('重新打开')
    }
    if (r.requires_delivery !== false && ((serviceRegistrar(r) && ['delivering', 'warranty'].includes(r.status)) || (manager() && r.can_manage !== false && r.status === 'closed'))) a.push('登记售后')
  }
  if (resource === 'tasks') {
    a.push('查看工时')
    if (!r.system_managed && taskConfirmer(r) && ['open', 'done'].includes(r.status)) {
      a.push('登记工时')
      if (r.status === 'open' && r.kind !== 'acceptance' && !r.started_date) a.push('开始任务')
      if (r.status === 'open' && r.kind !== 'acceptance') a.push('完成任务')
    }
    if (taskConfirmer(r)) {
      if (['open', 'done'].includes(r.status) && !r.system_managed && r.kind !== 'acceptance') {
        if (r.started_date) a.push('更正开始日期')
        else if (r.status === 'done') a.push('补录开始日期')
      }
      if (r.status === 'done' && !r.system_managed && r.kind !== 'acceptance') a.push(r.completed_date ? '更正完成日期' : '补录完成日期')
    }
    if (taskManager(r)) {
      // 改期是最常见的调整，单独给入口；重新分配仍可同时改执行人、专业和日期。
      if (r.status === 'open') a.push('改计划日期', '重新分配')
      // 名称和完成要求写错时直接更正，不必取消重建；业务同步节点按实际记录生成，不在这里改。
      if (['open', 'done'].includes(r.status) && !r.system_managed) a.push('编辑任务')
      if (!['install', 'acceptance'].includes(r.kind) && (r.can_cancel ?? (manager() && r.status === 'open'))) a.push('取消任务')
      if (r.kind !== 'acceptance' && (r.can_reopen ?? (manager() && r.status !== 'open'))) a.push('重开任务')
    }
    // 项目经理或创建人可删除本项目已取消的任务（可一次多选）；管理员另有批量管理。
    if (r.can_remove) a.push('删除任务')
  }
  if (resource === 'deliveries' && manager() && r.can_accept !== false && !r.accepted_date) a.push('验收')
  if (
    resource === 'time' &&
    timeAmender(r) &&
    !r.reversal_of &&
    !r.reversed_by &&
    Number(r.hours) > 0
  )
    a.push('更正工时')
  return a
}
// 发货配套按物料合计校验，同一物料在多个单元出现时合并成一项，并列出全部单元和 BOM 合计，免得只看到其中一个单元。
const thousandths = (value: unknown) => toScaled(value, QUANTITY_SCALE, { excess: 'truncate' }) ?? 0n
export function shipMaterialOptions(lines: Row[]) {
  type Material = { code: string; name: string; units: string[]; total: bigint }
  const grouped = new Map<number, Material>()
  for (const line of lines) {
    const current: Material = grouped.get(line.item) ?? { code: line.item_code, name: line.item_name, units: [], total: 0n }
    const unit = line.assembly_unit || '未分单元'
    if (!current.units.includes(unit)) current.units.push(unit)
    current.total += thousandths(line.quantity)
    grouped.set(line.item, current)
  }
  return [...grouped].map(([value, row]) => ({
    value,
    label: `${row.code} · ${row.name} · ${row.units.join('、')} · BOM 合计 ${fromScaled(row.total, QUANTITY_SCALE)}`,
  }))
}
// 例行动作的说明选填，留空时服务端记为动作名；更正、取消、重开等纠错动作仍必须写原因。
const optionalNote = (label: string): Field => ({ key: 'reason', label, optional: true })
type Check = { key: string; ok: boolean; label: string; detail: string; blocking?: boolean; target?: Row }
// 推进检查的跳转地址：任务类带上阶段筛选，直接落到要处理的那几条。
export function readinessPath(projectId: unknown, target: Row = {}): string {
  const query = new URLSearchParams()
  if (target.tab) query.set('tab', String(target.tab))
  if (target.tab === 'tasks') query.set('section', 'tasks')
  if (target.phase) query.set('phase', String(target.phase))
  if (target.attention) query.set('attention', String(target.attention))
  const search = query.toString()
  return `/projects/${projectId}${search ? `?${search}` : ''}`
}
// 发货成功后的应收提示：服务端只对能看金额的角色返回 receivables，其余角色不带金额也不提示。
export function shipReceivableNote(result: Row): string {
  const rows: Row[] = Array.isArray(result?.receivables) ? result.receivables : []
  if (!rows.length) return ''
  const list = rows.map(row => `${row.title} ${money(row.outstanding, { currency: true })}（${row.overdue ? '已逾期，' : ''}到期 ${row.due_date}）`).join('；')
  return `本项目有未结应收：${list}。如合同约定发货后付款，请通知财务调整到期日。`
}
// 更正发货日期后写明哪些收款到期日跟着变了，便于通知财务和客户。
export function shipDateNote(result: Row): string {
  const rows: Row[] = Array.isArray(result?.entries) ? result.entries : []
  return rows.length ? `收款到期日已重算：${rows.map(row => `${row.title} ${row.before} → ${row.after}`).join('；')}。请告知财务。` : ''
}
// 发货、结项、取消项目前先读同一组推进检查：未满足项一次列全并给出跳转，不必提交后逐条试错；读取失败时仍以服务端校验为准。
async function readinessGate(r: Row, key: 'ship' | 'close' | 'cancel', title: string): Promise<Partial<Command> & { release?: boolean }> {
  let checks: Check[]
  let release = ''
  try {
    const result = await read(`/business/projects/${r.id}/readiness/`)
    checks = Array.isArray(result?.[key]) ? result[key] : []
    if (key === 'ship') release = result?.release || ''
  } catch { return {} }
  const missing = checks.filter(item => item.blocking !== false && !item.ok)
  // 先把缺项办齐，再为逾期款申请放行，免得批准了还发不了货。
  if (!missing.length && release === 'pending') return { blocked: '客户有逾期款，已申请总经理放行，批准后再登记发货。' }
  if (!missing.length && release === 'needed') return { release: true }
  const info = checks.filter(item => item.blocking === false)
  const links = [...new Map(missing.filter(item => item.target?.tab).map(item => {
    const path = readinessPath(r.id, item.target)
    return [path, { label: `查看${item.label}`, path }]
  })).values()]
  return {
    ...(missing.length ? { blocked: `${title}前还差：${missing.map(item => `${item.label}（${item.detail}）`).join('；')}`, links } : {}),
    ...(info.length ? { notice: { type: info.some(item => !item.ok) ? 'warning' as const : 'info' as const, text: info.map(item => `${item.label}：${item.detail}`).join('；') + (info.some(item => !item.ok) ? release ? (release === 'approved' ? '。总经理已放行。' : '。发货前要总经理放行。') : '。仅作提示，不影响发货。' : '') } } : {}),
  }
}
export async function actionCommand(resource: string, r: Row, name: string): Promise<Command> {
  if (resource === 'projects' && (name === '关联待签销售单' || name === '解除待签关联')) {
    const unlink = name === '解除待签关联'
    return {
      title: name, subject: [r.code, r.name].filter(Boolean).join(' · '),
      path: `/business/projects/${r.id}/pending-sale/`,
      fields: unlink ? [reason] : [{ ...t('sale_code', '待签销售单号'), hint: '请填写销售提供的完整销售单号，销售负责人须已加入本项目。' }, reason],
      notice: unlink
        ? { type: 'warning', text: `解除与销售单 ${r.pending_sale_code} 的关联，保留本项目和销售报价。签约后不能解除或改绑。` }
        : { type: 'info', text: '仅关联已报价、未签约的销售单。客户须相同或项目客户未填。由销售签约后沿用本项目及已有业务记录，届时才生成应收。' },
      prepare: data => unlink ? { unlink: true, sale_code: r.pending_sale_code, reason: data.reason }
        : { sale_code: String(data.sale_code || '').trim(), reason: data.reason },
    }
  }
  if (name === '查看配套清单') {
    const detail = await read(`/business/deliveries/${r.id}/`)
    const demand = await read(`/business/projects/${r.project}/demand/`)
    return { title: name, path: '', readonly: true, notice: { type: 'info', text: detail.material_requirements == null ? '历史批次沿用当时按设备数量比例交付的规则，未补造物料快照。' : '本批实际核对的配套数量；退料检查会保留已交付用量。' }, initial: { lines: (detail.material_requirements || []).map((line: Row) => ({ ...line, item_name: demand.lines.find((item: Row) => item.item === line.item)?.item_name || `物料${line.item}` })) }, fields: [{ key: 'lines', label: '配套物料', type: 'rows', fields: [t('item_name', '物料'), t('quantity', '配套数量')] }] }
  }
  if (name === '删除任务') {
    const cancelled = (await all('/business/tasks/', { project: r.project, status: 'cancelled' })).filter((task: Row) => task.can_remove)
    const choices = (cancelled.some((task: Row) => task.id === r.id) ? cancelled : [r, ...cancelled])
      .map((task: Row) => ({ value: task.id, label: `${task.title}${task.assignee_name ? ` · ${task.assignee_name}` : ''}` }))
    return {
      title: '删除已取消的任务', subject: String(r.title || ''), path: '/business/tasks/remove-cancelled/',
      notice: { type: 'warning', text: '只能删除本项目已取消的任务，可多选一次删除。已登记过工时的任务移入已删除记录留痕，工时记录保留，不影响人工成本。' },
      fields: [{ key: 'ids', label: '要删除的任务', type: 'multi', searchableMulti: true, options: choices }, { ...reason, label: '删除原因' }],
      initial: { ids: [r.id], reason: '任务填错，已取消' },
      prepare: (data: Row) => ({ resource: 'tasks', ids: data.ids, reason: data.reason }),
    }
  }
  // 只有真正要选人的操作才取人员名单；任务行只带项目 ID，缺成员名单时补读一次项目。
  const needsPeople = ['编辑项目', '发货', '登记售后', '登记工时', '重新分配', '重开任务'].includes(name)
  const c = needsPeople ? await catalog(['users']) : { projects: [], items: [], partners: [], users: [] }
  const scope =
    !needsPeople || name === '编辑项目'
      ? null
      : resource === 'projects'
        ? r
        : r.project
          ? await read(`/business/projects/${r.project}/`)
          : null
  const inScope = (id: unknown) => participants(c.users, scope).some(u => u.id === id)
  let path = endpoint(resource) + r.id + '/'
  let fields: Field[] = [reason]
  let initial: Row = {}
  let method: 'post' | 'patch' = 'post'
  let readonly = false
  const routes: Record<string, string> = {
    编辑项目: 'edit',
    修改项目号: 'change-code',
    取消项目: 'cancel',
    发货: 'ship',
    登记售后: 'service',
    结项: 'close',
    重新打开: 'reopen',
    登记工时: 'time',
    完成任务: 'complete',
    开始任务: 'start',
    补录开始日期: 'start-date',
    更正开始日期: 'start-date',
    补录完成日期: 'completion-date',
    更正完成日期: 'completion-date',
    重新分配: 'assign',
    改计划日期: 'reschedule',
    取消任务: 'cancel',
    重开任务: 'reopen',
    验收: 'accept',
    维护交付资料: 'metadata',
    更正发货日期: 'ship-date',
    更正工时: 'amend',
    编辑任务: 'edit',
  }
  if (routes[name]) path += routes[name] + '/'
  const teamOnly = name === '编辑项目' && r.has_sale && !can(['admin', 'general_manager'])
  if (name === '编辑项目') {
    fields = [
      ...projectFields(c, r).filter(
        f => teamOnly ? ['manager', 'members', 'kickoff_date'].includes(f.key)
          : !(r.contract_date || ['delivering', 'warranty'].includes(r.status)) ||
            !['customer', 'equipment_quantity', 'warranty_months'].includes(f.key),
      ),
      ...(teamOnly ? [{ ...date('plan_due_date', '计划交期', true), hint: `合同交期${r.contract_due_date ? '为 ' + r.contract_due_date : '未设置'}，调整项目计划不会改变任务或收款日期。` }] : []),
      reason,
    ]
    initial = teamOnly ? { ...r, plan_due_date: r.due_date || '' } : r
  }
  if (name === '修改项目号') {
    fields = [
      { key: 'code', label: '新项目号', type: 'text', hint: `原项目号 ${r.code}。最多 30 个字符；不能与其他项目（含已删除）重复，也不能用其他项目改掉的旧号。` },
      reason,
    ]
    initial = { code: r.code }
  }
  let gate: Partial<Command> & { release?: boolean } = {}
  const gates: Record<string, 'ship' | 'close' | 'cancel'> = { 发货: 'ship', 结项: 'close', 取消项目: 'cancel' }
  if (gates[name]) gate = await readinessGate(r, gates[name], name)
  // 客户有逾期款：先申请总经理放行，批准后再来登记发货。
  if (gate.release) return {
    title: '申请放行发货', subject: [r.code, r.name].filter(Boolean).join(' · '), path: '/business/boss-approvals/',
    fields: [{ ...reason, label: '申请原因', hint: '写明客户什么时候付款、为什么要先发货。' }],
    prepare: data => ({ kind: 'shipment', project: r.id, reason: data.reason }),
    notice: { type: 'warning', text: '这个项目有逾期没收的款，发货前要总经理放行。提交后总经理会收到通知，批准后再点“发货”登记。' },
  }
  if (name === '结项' && r.requires_delivery === false) {
    const labels: Record<string, string> = { research: '研发评审结论', trial: '试制验证结果', self_use: '内部验收结论', presale: '售前终止原因' }
    fields = [{ ...reason, label: labels[r.project_type] || '结项说明', hint: '结项后仍可查看项目记录。需要继续执行时，请先重新打开项目。' }]
    if (r.project_type === 'presale' && !r.pending_sale_code) gate.notice = { type: 'warning', text: '已成交请到销售单签约并选择「售前项目转正式」。仅未成交或停止跟进时在此结项。' }
  }
  if (name === '发货') {
    gate = { ...gate, successNote: shipReceivableNote }
    fields = [
      codeField('交付单号'),
      qty,
      date('date', '实际发货日期'),
      personField(c, 'installer', '安装人', scope),
      personField(c, 'acceptor', '验收负责人', scope),
      { ...date('install_due_date', '计划安装完成日期（最晚）', true), hint: '计划最晚哪天装完，超过会提示逾期；实际完成日期在安装任务里登记。不得早于发货日期，可留空。' },
      { ...date('acceptance_due_date', '计划验收日期（最晚）', true), hint: '计划最晚哪天通过客户验收，超过会提示逾期；实际验收日期在办理验收时填写。不得早于发货日期，可留空。' },
      { key: 'serial_numbers', label: '出厂设备序列号（选填，多台逐行填写）', type: 'textarea', optional: true },
      t('logistics_info', '物流 / 承运与车牌单号', true),
      t('note', '说明', true),
      { key: 'materials', label: '本批配套物料（多单元必填；同配置可留空按比例）', type: 'rows', optional: true, fields: [{ key: 'item', label: '物料', type: 'select', options: shipMaterialOptions((await read(`/business/projects/${r.id}/demand/`)).lines) }, { ...qty, numeric: { scale: 3, min: 0.001 } }] },
    ]
    // 安装人默认取本项目生产专业主管，未指定时回落项目经理。
    const producer = r.task_supervisors?.production
    initial = { quantity: '1', installer: producer && inScope(producer) ? producer : r.manager, acceptor: r.manager, materials: [] }
  }
  if (name === '登记售后') {
    const managesProject = manager() && r.can_manage !== false
    const accepted = (await all('/business/deliveries/', { project: r.id })).filter((d) => d.accepted_date)
    // 与服务端同口径：售后日期不晚于所选批次质保到期日即为质保期内。
    const inWarranty = (data: Row) => {
      const batch = accepted.find((d) => String(d.id) === String(data.delivery))
      return Boolean(batch?.warranty_until && data.date && String(data.date) <= String(batch.warranty_until))
    }
    fields = [
      select('delivery', '交付批次', options(accepted)),
      date(),
      t('title', '售后事项'),
      t('description', '说明', true),
      personField(c, 'assignee', '执行人', scope),
      date('due_date', '维修截止日期', true),
      ...(managesProject ? [{
        key: 'fee',
        label: '收费金额（元）',
        initial: '0',
        hint: '质保内默认免费，确属客户误操作、人为损坏等非质保责任需收费时填正数并写明原因；质保外收费填正数，免费则填 0 并写明免费原因。',
      }, {
        key: 'charge_reason',
        label: '非质保责任原因',
        visibleWhen: (data: Row) => Number(data.fee) > 0 && inWarranty(data),
        hint: '质保期内收费必填，例如客户误操作、人为损坏；原因记入操作审计，应收和客户付款期限按收费售后生成。',
      }, {
        key: 'fee_due_date',
        label: '客户付款到期日',
        type: 'date' as const,
        visibleWhen: (data: Row) => Number(data.fee) > 0,
        hint: '按客户确认的付款期限填写，与维修截止日期分别维护。',
      }, {
        key: 'free_reason',
        label: '过保免费原因',
        optional: true,
        hint: '仅质保外免费时必填，例如商务赠送、延保约定。',
      }] : []),
    ]
    if (!managesProject) return {
      title: name, path, fields,
      notice: { type: 'info', text: '生产经理仅登记质保内免费售后。质保外或收费事项请由项目经理确认创建，再安排执行人员。' },
      prepare: data => ({ ...data, fee: '0' }),
    }
  }
  if (name === '验收') {
    fields = [date(), optionalNote('验收说明')]
    // 客户验收即说明安装已完成：未点完成的安装任务随验收一并完成，不再要求先去任务页逐个完成。
    if (r.stage === 'installing') gate = { notice: { type: 'info', text: '本批安装任务尚未点完成，确认验收后将一并完成（完成日期取验收日期）。如需登记安装工时，可在任务页另行登记。' } }
  }
  if (name === '维护交付资料') {
    fields = [
      { key: 'serial_numbers', label: '出厂设备序列号（多台逐行填写）', type: 'textarea', optional: true },
      t('logistics_info', '物流 / 承运与车牌单号', true),
      optionalNote('更新说明'),
    ]
    initial = { serial_numbers: r.serial_numbers || '', logistics_info: r.logistics_info || '' }
  }
  if (name === '更正发货日期') {
    const check = await read(path)
    const range = [check.earliest && `不早于${check.earliest.label} ${check.earliest.date}`, check.latest && `不晚于${check.latest.label} ${check.latest.date}`].filter(Boolean).join('，')
    const entries: Row[] = check.entries || []
    const movable = entries.filter(row => !row.adjusted)
    const fixed = entries.filter(row => row.adjusted)
    const list = movable.map(row => `${row.title}（${row.trigger_label}后 ${row.trigger_days} 天，现到期 ${row.due_date}）`).join('；')
    const pending = movable.filter(row => row.pending_due_date)
    fields = [
      { ...date('date', '正确的发货日期'), hint: `当前登记为 ${check.shipped_date}。${range ? range + '。' : ''}` },
      ...(movable.length ? [{ key: 'adjust_due_dates', label: '同时按新日期重算收款到期日', type: 'boolean' as const, optional: true, hint: `勾选后重算：${list}。到期日已经通知客户、不想变动的不要勾选。` }] : []),
      reason,
    ]
    initial = { date: check.shipped_date, adjust_due_dates: false }
    gate = {
      submitLabel: '确认更正发货日期',
      notice: { type: 'info', text: '只更正日期，发货数量、配套物料、安装和验收记录不变。已打印的发货单需要重新打印。' + (pending.length ? `${pending.map(row => `${row.title} 现到期 ${row.due_date}，按当前发货日期应为 ${row.pending_due_date}`).join('；')}。只补重算时，发货日期不用改，勾选重算并填写原因即可。` : '') + (fixed.length ? `${fixed.map(row => row.title).join('、')} 的到期日由财务单独调整过，不会改动。` : '') },
      prepare: data => ({ ...data, expected_date: check.shipped_date }),
      successNote: shipDateNote,
    }
  }
  if (name === '编辑任务') {
    fields = [t('title', '任务名称'), { key: 'description', label: '完成要求', type: 'textarea', optional: true, hint: '写明图档版本、交付物或验收标准；修改后会通知执行人。' }, reason]
    initial = { title: r.title || '', description: r.description || '' }
  }
  if (['完成任务', '补录完成日期', '更正完成日期'].includes(name)) {
    fields = [{ ...date('completed_date', '实际完成日期'), hint: '填写实际完成当天，可补录过去的日期，不能填写未来日期；系统另行保留提交时间。' }, name === '完成任务' ? optionalNote('完成说明') : reason]
    // 完成时顺带登记本人工时（选填），日期取实际完成日期；不填则与以前一样只完成任务。
    if (name === '完成任务') fields.push(
      { key: 'hours', label: '本次工时（选填）', optional: true, numeric: { scale: 2, min: 0.01, max: 24 * 62 }, placeholder: '如 3.5', hint: '填写后为你登记工时，省去再点「登记工时」；不超过 24 小时记在完成日期，超过时按实际开始至完成日期平均拆分到每天。替他人登记仍用「登记工时」。' },
      { ...optionalNote('工作内容'), key: 'work', visibleWhen: (data: Row) => data.hours !== '' && data.hours != null },
    )
    if (name === '完成任务' && !r.started_date) fields.unshift({ ...date('started_date', '实际开始日期', true), hint: '忘记点击开始任务时可在此补录；留空则暂不计算历时，不会用任务创建日期代替。' })
    initial = { completed_date: name === '完成任务' ? today() : r.completed_date || '' }
  }
  if (['开始任务', '补录开始日期', '更正开始日期'].includes(name)) {
    fields = [{ ...date('started_date', '实际开始日期'), hint: '按真实开工日期填写，可补录过去日期，不能晚于今天或实际完成日期。' }, name === '开始任务' ? optionalNote('开始说明') : reason]
    initial = { started_date: name === '开始任务' ? today() : r.started_date || '' }
  }
  if (name === '登记工时') {
    // 画图、安装、调试常连续做很多天：勾选「连续多天」填开始、结束日期和合计工时，系统按天平均拆分，每天仍不超过 24 小时。
    const multi = (data: Row) => data.multi === true
    fields = [
      { key: 'multi', label: '连续多天（按天平均拆分）', type: 'boolean', optional: true, hint: '合计工时超过一天时勾选，例如画图 120 小时分布在 10/01～10/14。' },
      { ...date('start_date', '开始日期'), visibleWhen: multi },
      { ...date(), visibleWhen: (data: Row) => !multi(data) },
      { ...date('date', '结束日期'), initial: today(), visibleWhen: multi },
      { ...t('hours', '工时'), visibleWhen: (data: Row) => !multi(data) },
      { key: 'hours', label: '合计工时', numeric: { scale: 2, min: 0.01, max: 24 * 62 }, visibleWhen: multi, hint: '开始至结束日期内的合计小时数；按天平均拆分（含周末），每天不超过 24 小时，最长 62 天。只算工作日时请把日期段拆开登记。' },
      optionalNote('工作内容'),
      personField(c, 'user', '人员', scope),
    ]
    // 原执行人若已被移出项目，就不预选一个注定被服务端拒绝的人。
    initial = { multi: false, user: taskAssignees(r).includes(user.value?.id) ? user.value?.id : inScope(r.assignee) ? r.assignee : '' }
  }
  if (name === '更正工时') {
    fields = [
      date(),
      { key: 'hours', label: '更正后工时', hint: '填 0 撤销原工时，保留纠错记录。' },
      reason,
    ]
    // 更正原因必须由更正人填写：原记录的工作内容不能预填进来，否则不写原因也能提交。
    initial = { date: r.date, hours: r.hours }
  }
  if (name === '改计划日期') {
    fields = [{ ...date('due_date', '新的计划完成日期'), hint: `${r.due_date ? `原计划 ${r.due_date}` : '原未设计划日期'}。执行人和专业不变，保存后通知执行人。` }, reason]
    initial = { due_date: r.due_date || '' }
  }
  if (name === '重新分配') {
    const preShipment = ['design', 'purchase', 'assembly', 'test', 'shipping'].includes(String(r.kind))
    fields = [
      executorField(c, scope),
      disciplineField(),
      date('due_date', '计划完成日期', true),
      ...(preShipment ? [{ key: 'batch_no', label: '计划交付批次（选填）', type: 'text' as const, optional: true, placeholder: '如 1、2；留空表示全项目通用' }] : []),
      reason,
    ]
    initial = { assignees: taskAssignees(r).filter(inScope), discipline: r.discipline, due_date: r.due_date || '', ...(preShipment ? { batch_no: r.batch_no ?? '' } : {}) }
  }
  if (name === '重开任务') {
    // 重开时必须确认执行人：原执行人可能已经被移出项目，沿用旧值只会在服务端被拒。
    fields = [executorField(c, scope), reason]
    initial = { assignees: taskAssignees(r).filter(inScope) }
  }
  return { title: name, path, fields, initial, method, readonly, ...gate,
    ...(['开始任务', '完成任务', '补录开始日期', '更正开始日期', '补录完成日期', '更正完成日期'].includes(name) ? { notice: { type: 'info' as const, text: name === '完成任务' ? '历时按自然日计算，包含开始和完成当天；同日完成为1天。填写本次工时才会登记工时和人工成本。' : '历时按自然日计算，包含开始和完成当天；同日完成为1天，未完成算至今天。仅统计任务进度，不自动生成工时或人工成本。' } } : {}),
    ...(['补录开始日期', '更正开始日期'].includes(name) ? { prepare: (data: Row) => ({ ...data, expected_started_date: r.started_date || null }) } : {}),
    ...(['补录完成日期', '更正完成日期'].includes(name) ? { prepare: (data: Row) => ({ ...data, expected_completed_date: r.completed_date || null }) } : {}),
    // 选填项清空后也要提交空值，否则服务端按「未提交」保留原值：日期传 null，文本传空串，专业留空按阶段自动归属。
    ...(name === '重新分配' ? { prepare: (data: Row) => ({ ...data, discipline: data.discipline || '', due_date: data.due_date || null, ...(Object.prototype.hasOwnProperty.call(data, 'batch_no') ? { batch_no: data.batch_no === '' ? null : data.batch_no } : {}) }) } : {}),
    ...(teamOnly ? {
      notice: { type: 'info' as const, text: '可调整负责人、成员和项目排期。项目排期可提前或延期，不会改动销售合同。' },
      prepare: (data: Row) => {
        // 旧暂存或列表里的合同字段不能随人员调整一起提交。
        const changes: Row = { reason: data.reason }
        if (data.manager && Number(data.manager) !== Number(r.manager)) changes.manager = data.manager
        const memberIds = (ids: unknown[]) => ids.map(Number).sort((a, b) => a - b).join(',')
        if (Array.isArray(data.members) && memberIds(data.members) !== memberIds(r.members || [])) changes.members = data.members
        if ((data.kickoff_date || null) !== (r.kickoff_date || null)) changes.kickoff_date = data.kickoff_date || null
        // 单独的表单键避免旧暂存把原先随合同带出的交期写回项目。
        if ((data.plan_due_date || null) !== (r.due_date || null)) changes.due_date = data.plan_due_date || null
        return changes
      },
    } : name === '编辑项目' ? { prepare: (data: Row) => ({ ...data, ...(!salesProject(data) ? { customer: data.customer || null } : {}), requirements: data.requirements ?? '', due_date: data.due_date || null }) } : {}),
    ...(name === '编辑任务' ? { prepare: (data: Row) => ({ ...data, description: data.description ?? '' }) } : {}),
    // 「连续多天」只是表单开关，不提交给服务端。
    ...(name === '登记工时' ? { prepare: ({ multi: _multi, ...data }: Row) => data } : {}),
    ...(name === '修改项目号' ? { notice: { type: 'info' as const, text: '销售单、采购、库存、收付款等单据都按项目关联显示，修改后各处自动显示新项目号；已打印或导出的纸质单据不会变化，修改记录保留在操作审计中。' } } : {}),
    ...(name === '编辑项目' && !teamOnly && ['draft', 'quoted'].includes(r.status) ? { notice: { type: 'warning' as const, text: '历史未签约项目修改需求后将清除原报价，请到关联销售单重新报价并签约。' } } : {}),
  }
}
