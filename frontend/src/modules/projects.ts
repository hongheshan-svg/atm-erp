import { projectTypes } from '../resource-ui'
import { money } from '../utils/money'
import { fromScaled, QUANTITY_SCALE, toScaled } from '../utils/decimal'
import { disciplineField } from './milestones'
import { codeField } from './shared'
import { today } from '../forms'
import { daysUntil, executorField, milestoneFields, personField, projectPeople, taskAssignees, taskElapsedLabel, taskVarianceLabel } from './milestones'
import type { Catalog } from '../catalog'
import { customer, isWorkshopTask, participants, project } from './shared'
// 有客户合同、要发货签收的两类：设备项目和代采购项目；代采购没有台数，也不走设计、装配和调试。
const salesProject = (data: Row) => !data.project_type || ['sales', 'trade'].includes(data.project_type)
const equipmentProject = (data: Row) => salesProject(data) && data.project_type !== 'trade'
// 签约后只在这两类之间更正，且须在首次发货前。
const typeOptions = (record?: Row) => Object.entries(projectTypes)
  .filter(([value]) => record?.has_sale ? ['sales', 'trade'].includes(value) : record?.project_type !== 'presale' || !['sales', 'trade'].includes(value))
  .map(([value, label]) => ({ value, label }))
const correctable = (record: Row) => record.status === 'active' && !record.is_stock_pool && (!record.has_sale || ['sales', 'trade'].includes(record.project_type))
export const projectFields = (c: Catalog, record?: Row): Field[] => [
  ...(!record || correctable(record) ? [{
    ...select('project_type', '项目类型', typeOptions(record)),
    initial: 'sales', hint: record?.has_sale ? '选错类型可在首次发货前更正，合同、应收和采购不变。' : '自己设计、装配的设备选销售项目；只代买货物、不做设计装配的选代采购项目。其他类型可直接内部结项，售前项目签约时可转正式。',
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
  { ...qty, key: 'equipment_quantity', label: '设备数量', initial: 1, visibleWhen: equipmentProject },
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
    { key: 'engineering_done', label: '设计 / 装配 / 调试', format: row => row.engineering_total ? row.engineering_done + ' / ' + row.engineering_total + ' 项完成' : '未排工程任务' },
    { key: 'shipped_units', label: '交付与售后', format: row => row.requires_delivery === false ? '无需交付' : row.shipped_units == null ? '—' : '已发 ' + row.shipped_units + ' / ' + row.equipment_quantity + ' · 验收 ' + row.accepted_units + (row.service_open ? ' · 售后待办 ' + row.service_open : '') },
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
    { key: 'stage', label: '批次进度', format: row => row.is_trade ? (row.accepted_date ? '客户已签收' : '待客户签收') : deliveryStages[row.stage] || (row.accepted_date ? '已验收' : '待验收') },
    { key: 'quantity', label: '设备数量', format: row => row.is_trade ? (row.direct ? '供应商直发' : '仓库发货') : String(row.quantity ?? '—') },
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
    a.push('查看配套清单', ...(deliveryNoteUser() ? ['送货单'] : []), '打印发货/验收单', '整改与遗留清单')
    if (r.can_edit_metadata !== false && (manager() || production())) a.push('维护交付资料')
    if (r.can_correct_ship_date && manager()) {
      a.push('更正发货日期')
      // 登记错了退回上一步重新登记；能不能撤由服务端逐条说明。
      if (r.accepted_date && !r.direct) a.push('撤销验收')
      else a.push('撤销发货')
      if (r.is_trade && Number(r.quantity) > 0) a.push('取消全部发完')
    }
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
    if (can(['admin']) && r.requires_delivery !== false && !r.is_trade && ['active', 'delivering', 'warranty', 'closed'].includes(r.status)) a.push('接续历史质保')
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
type Gate = Partial<Command> & { release?: boolean; goods?: Row; leftovers?: Row[] }
async function readinessGate(r: Row, key: 'ship' | 'close' | 'cancel', title: string, withLeftovers = false): Promise<Gate> {
  let checks: Check[]
  let release = ''
  let extra: Pick<Gate, 'goods' | 'leftovers'> = {}
  try {
    const result = await read(`/business/projects/${r.id}/readiness/`)
    checks = Array.isArray(result?.[key]) ? result[key] : []
    if (key === 'ship') {
      release = result?.release || ''
      extra = { goods: result?.goods, leftovers: Array.isArray(result?.open_items) ? result.open_items : [] }
    }
  } catch { return {} }
  const missing = checks.filter(item => item.blocking !== false && !item.ok)
  // 先把缺项办齐，再为逾期款申请放行，免得批准了还发不了货。
  const ready = !missing.length || (withLeftovers && Boolean(extra.leftovers?.length))
  if (ready && release === 'pending') return { blocked: '客户有逾期款，已申请总经理放行，批准后再登记发货。' }
  if (ready && release === 'needed') return { release: true }
  const info = checks.filter(item => item.blocking === false)
  const links = [...new Map(missing.filter(item => item.target?.tab).map(item => {
    const path = readinessPath(r.id, item.target)
    return [path, { label: `查看${item.label}`, path }]
  })).values()]
  return {
    ...extra,
    ...(missing.length && !ready ? { blocked: `${title}前还差：${missing.map(item => `${item.label}（${item.detail}）`).join('；')}`, links } : {}),
    ...(info.length ? { notice: { type: info.some(item => !item.ok) ? 'warning' as const : 'info' as const, text: info.map(item => `${item.label}：${item.detail}`).join('；') + (info.some(item => !item.ok) ? release ? (release === 'approved' ? '。总经理已放行。' : '。发货前要总经理放行。') : '。仅作提示，不影响发货。' : '') } } : {}),
  }
}
// 代采购发货：从仓库发已领出的货，或供应商直发时登记客户签收（系统同时完成收货和出库）。
function tradeShipFields(c: Catalog, r: Row, goods: Row): { fields: Field[]; initial: Row; prepare: (data: Row) => Row } {
  const direct = (data: Row) => data.mode === 'direct'
  const stocked = (data: Row) => !direct(data)
  const amount: Field = { ...qty, label: '本次数量', optional: true, numeric: { scale: 3, min: 0 } }
  const mustSign = (goods.direct || []).some((line: Row) => line.document_required)
  const fields: Field[] = [
    { ...select('mode', '发货方式', [{ value: 'warehouse', label: '从我们仓库发' }, { value: 'direct', label: '供应商直接发给客户' }]),
      hint: '直发选“供应商直接发给客户”：登记客户签收后，系统同时完成这批采购的收货和出库，不用仓库再办。' },
    { ...date('date', '实际发货 / 签收日期'), hint: '直发填客户签收的日期。' },
    { key: 'lines', label: '本次发出的货物（已领料出库）', type: 'rows', readonly: true, dense: true, visibleWhen: stocked, hint: '数量填 0 或留空表示这次不发。',
      fields: [{ ...t('item_name', '货物'), readonly: true, displayOnly: true, width: '55%' }, amount] },
    { key: 'purchase_lines', label: '客户已签收的采购货物', type: 'rows', readonly: true, dense: true, visibleWhen: direct, hint: '只填客户已经签收的数量，没有送到的留空。',
      fields: [{ ...t('source', '采购单 / 供应商'), readonly: true, displayOnly: true, width: '28%' }, { ...t('item_name', '货物'), readonly: true, displayOnly: true, width: '28%' }, { ...t('left', '未到货数量'), readonly: true, displayOnly: true, width: '16%' }, { ...amount, label: '客户签收数量' }] },
    { ...t('signed_by', '客户签收人姓名'), visibleWhen: direct },
    { key: 'document', label: '客户签收单', type: 'select', upload: { context: { project: r.id }, category: 'delivery' }, options: [], optional: true, visibleWhen: direct,
      hint: mustSign ? '你批准过其中的采购单，要上传客户签收单才能登记。登记后签收单不能删除。' : '有签收单请一并上传，登记后不能删除。' },
    { key: 'backfill_reason', label: '补录原因', optional: true, visibleWhen: direct, hint: '签收日期早于采购下单日期时填写。' },
    { ...personField(c, 'acceptor', '签收跟进人', r), visibleWhen: stocked },
    { ...date('acceptance_due_date', '计划签收日期（最晚）', true), visibleWhen: stocked },
    { ...select('final', '合同货物是否已全部发完', [{ value: 'yes', label: '已全部发完，这是最后一批' }, { value: 'no', label: '还有货没发' }]), hint: '全部发完并由客户签收后，项目进入“已验收”。' },
    codeField('交付单号'),
    { key: 'serial_numbers', label: '货物序列号（多个逐行填写）', type: 'textarea', optional: true },
    t('logistics_info', '物流 / 承运与车牌单号', true),
    t('note', '说明', true),
  ]
  const initial = {
    mode: goods.warehouse?.length || !goods.direct?.length ? 'warehouse' : 'direct',
    acceptor: r.manager,
    lines: (goods.warehouse || []).map((line: Row) => ({ ...line })),
    purchase_lines: (goods.direct || []).map((line: Row) => ({ ...line, left: line.quantity, quantity: '', source: `${line.purchase_code} ${line.supplier_name}` })),
  }
  const prepare = (data: Row) => {
    const { lines, purchase_lines: purchases, ...rest } = data
    const key = direct(data) ? 'line' : 'item'
    const source: Row[] = direct(data) ? initial.purchase_lines : initial.lines
    const chosen = ((direct(data) ? purchases : lines) || [])
      .map((line: Row, index: number) => ({ [key]: source[index]?.[key], quantity: line.quantity }))
      .filter((line: Row) => Number(line.quantity) > 0)
    if (!chosen.length) throw new Error('请填写本次发出的数量。')
    if (direct(data) && !data.document && chosen.some((line: Row) => source.find(row => row.line === line.line)?.document_required)) {
      throw new Error('你批准过其中的采购单，请上传客户签收单，或由没有批准过这张采购的同事登记。')
    }
    return { ...rest, final: data.final === 'yes', [direct(data) ? 'purchase_lines' : 'lines']: chosen }
  }
  return { fields, initial, prepare }
}
// 带遗留发货：每一项都有负责人和期限，登记后进入「整改与遗留清单」。
function leftoverFields(c: Catalog, scope: Row | null, rows: Row[]): Field[] {
  return [
    { ...reason, key: 'open_reason', label: '带遗留发货的原因', hint: '会通知总经理。例如客户急等上线，剩余问题到现场处理。' },
    { ...personField(c, 'open_owner', '遗留项负责人', scope), hint: '下面没有单独指定的，都由这个人负责。' },
    { ...date('open_due_date', '遗留项完成期限'), hint: '不能早于发货日期。' },
    { key: 'open_lines', label: '带到现场的遗留项', type: 'rows', readonly: true, dense: true, hint: `共 ${rows.length} 项，按发 1 台核算；台数不同时，提交后按实际重算。缺的物料不算已交付，到货后照常领料，领够自动关闭。`,
      fields: [{ ...t('title', '遗留项'), readonly: true, displayOnly: true, width: '50%' }, { ...personField(c, 'owner', '另行指定负责人', scope), optional: true }, date('due_date', '另行指定期限', true)] },
  ]
}
function leftoverPayload(data: Row, rows: Row[]): Row {
  const { open_reason: why, open_owner: owner, open_due_date: due, open_lines: lines, ...rest } = data
  return { ...rest, open_items: { reason: why, owner, due_date: due, lines: (lines || []).flatMap((line: Row, index: number) =>
    rows[index] && (line.owner || line.due_date) ? [{ key: rows[index].key, ...(line.owner ? { owner: line.owner } : {}), ...(line.due_date ? { due_date: line.due_date } : {}) }] : []) } }
}
export const shipNote = (result: Row) => [
  result?.open_items ? `已登记 ${result.open_items} 项遗留，在“交付与售后”的整改与遗留清单里跟进；全部关闭后才能结项。` : '',
  shipReceivableNote(result),
].filter(Boolean).join('')
export async function actionCommand(resource: string, r: Row, name: string, withLeftovers = false): Promise<Command> {
  if (name === '接续历史质保') {
    const batches = (await all('/business/deliveries/', { project: r.id })).filter(d => d.accepted_date && !d.historical_reference)
    return {
      title: name, path: '/business/projects/' + r.id + '/carry_delivery/', subject: r.code,
      onChange: { keys: ['delivery'], run: async data => {
        const batch = batches.find(d => d.id === data.delivery)
        if (batch) return {
          quantity: batch.quantity, shipped_date: batch.shipped_date, accepted_date: batch.accepted_date,
          warranty_until: batch.warranty_until || '', serial_numbers: batch.serial_numbers || '',
        }
      } },
      notice: { type: 'warning', text: '仅限建档前已验收设备。已有批次请选原单，数量与日期须一致。新增批次会计入交付进度，全部验收后转已验收。不会补记出库、收款或应收。' },
      fields: [
        { ...select('delivery', '已有验收批次', batches.map(d => ({ value: d.id, label: [d.code, d.quantity + ' 台', d.shipped_date, d.accepted_date].join(' · ') })), true), hint: '台账中确实没有该批次时才留空。' },
        t('historical_reference', '原发货或验收凭证号'), { ...qty, label: '本批台数' },
        date('shipped_date', '原发货日'), date('accepted_date', '原验收日'), date('warranty_until', '保修截止日'),
        { ...t('serial_numbers', '设备序列号', true), type: 'textarea', hint: '每台一行，同日多批请填写以防重复。' }, reason,
      ],
    }
  }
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
    撤销验收: 'undo-accept',
    撤销发货: 'undo-ship',
    取消全部发完: 'undo-finish',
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
  let gate: Gate = {}
  const gates: Record<string, 'ship' | 'close' | 'cancel'> = { 发货: 'ship', 结项: 'close', 取消项目: 'cancel' }
  if (gates[name]) gate = await readinessGate(r, gates[name], name, withLeftovers)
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
  let prepare: Command['prepare']
  const { goods, leftovers = [], ...commandGate } = gate
  gate = commandGate
  if (name === '发货' && r.project_type === 'trade' && goods?.can_finish) return {
    title: '登记全部发完', subject: [r.code, r.name].filter(Boolean).join(' · '), path, fields: [], ...gate,
    notice: { type: 'info', text: '已登记的货都已发走，也没有等待到货的采购。确认后不能再登记发货；还要再发货的，请先下采购单。' },
    prepare: () => ({ mode: 'finish' }),
  }
  if (name === '发货' && r.project_type === 'trade') {
    ({ fields, initial, prepare } = tradeShipFields(c, r, goods || {}))
    gate = { ...gate, successNote: shipReceivableNote }
  } else if (name === '发货') {
    gate = { ...gate, successNote: shipNote }
    fields = [
      codeField('交付单号'),
      qty,
      date('date', '实际发货日期'),
      personField(c, 'installer', '安装人', scope, true),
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
    if (withLeftovers && leftovers.length) {
      fields = [...leftoverFields(c, scope, leftovers), ...fields]
      initial = { ...initial, open_owner: r.manager, open_lines: leftovers.map(row => ({ title: row.title, owner: '', due_date: '' })) }
      prepare = data => leftoverPayload(data, leftovers)
    } else if (gate.blocked && leftovers.length) {
      gate.alternatives = [{ label: '带遗留发货', open: () => actionCommand(resource, r, name, true) }]
    }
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
      personField(c, 'assignee', '执行人', scope, true),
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
    if (r.is_trade) fields = [date('date', '客户签收日期'), optionalNote('签收说明')]
    if (r.stage === 'installing') gate = { notice: { type: 'info', text: '本批安装任务尚未点完成，确认验收后将一并完成（完成日期取验收日期）。如需登记安装工时，可在任务页另行登记。' } }
  }
  if (['撤销验收', '撤销发货', '取消全部发完'].includes(name)) {
    const step = { 撤销验收: 'undo_accept', 撤销发货: 'undo_ship', 取消全部发完: 'undo_finish' }[name]!
    const check = await read(`/business/deliveries/${r.id}/corrections/`)
    const problems: string[] = check[step] || []
    const effects = {
      撤销验收: '这一批退回待验收，随验收自动完成的安装任务也退回未完成；之后按正确日期重新登记验收。',
      撤销发货: r.direct
        ? '这一批直发作废，登记时同时办的采购收货和出库一起冲回，采购单恢复为未到货；之后按正确内容重新登记。'
        : '这一批发货作废，安装和验收任务、随发货登记的遗留项一并撤下；已领料的货仍在项目名下。之后按正确内容重新登记，交付单号会重新编。',
      取消全部发完: '这一批保留，只取消“已全部发完”，项目可以继续发货。',
    }[name]!
    fields = [reason]
    gate = {
      submitLabel: `确认${name}`,
      ...(problems.length ? { blocked: problems.join('；') + '。' } : {}),
      notice: { type: 'warning', text: effects
        + (name === '撤销发货' && check.manual_punch ? `另有 ${check.manual_punch} 条手工登记的整改项也会撤下，重新发货后请重新登记。` : '')
        + (check.receivables?.length ? `${check.receivables.join('、')} 已按发货或验收起算：起算不再成立的会恢复为等待起算，到期日先不动，重新登记后按新日期计算。` : '')
        + '会通知总经理。' },
      prepare: data => ({ ...data, expected_updated_at: check.updated_at }),
    }
  }
  if (name === '维护交付资料') {
    const signs = r.direct && manager() && r.can_accept !== false
    fields = [
      { key: 'serial_numbers', label: '出厂设备序列号（多台逐行填写）', type: 'textarea', optional: true },
      t('logistics_info', '物流 / 承运与车牌单号', true),
      t('note', '发货说明', true),
      ...(signs ? [
        { ...t('signed_by', '客户签收人姓名'), hint: '改签收人或换签收单时，请在下面写明原因。' },
        { key: 'document', label: '换一份客户签收单', type: 'select' as const, upload: { context: { project: r.project }, category: 'delivery' }, options: [], optional: true, hint: '传错时重新上传，留空则不变。换下来的可在附件里删除。' },
      ] : []),
      optionalNote('更新说明'),
    ]
    initial = { serial_numbers: r.serial_numbers || '', logistics_info: r.logistics_info || '', note: r.note || '', ...(signs ? { signed_by: r.signed_by } : {}) }
    // 清空也要提交；签收信息没改就不提交，免得要求填写原因。
    prepare = data => {
      const { signed_by: signer, ...rest } = data
      return { ...rest, serial_numbers: data.serial_numbers ?? '', logistics_info: data.logistics_info ?? '', note: data.note ?? '', ...(signs && signer !== r.signed_by ? { signed_by: signer } : {}) }
    }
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
    // 支持一次勾选多人批量登记（按人数平摊或每人各计），且生产/现场类任务免先加成员直接选在职车间成员；
    // 画图、安装、调试连续多天时按天平均拆分，每人每天仍严格校验不超过 24 小时。
    const workshopOpen = isWorkshopTask(r.kind, r.discipline)
    const multi = (data: Row) => data.multi === true
    const multiPeople = (data: Row) => Array.isArray(data.users) && data.users.length > 1
    const inTimeScope = (id: unknown) => participants(c.users, scope, workshopOpen).some(u => u.id === id)
    const defaultPerson = taskAssignees(r).includes(user.value?.id)
      ? user.value?.id
      : inTimeScope(r.assignee)
        ? r.assignee
        : null
    fields = [
      {
        key: 'users',
        label: '人员',
        type: 'multi',
        searchableMulti: true,
        options: projectPeople(c, scope, true, workshopOpen),
        hint: workshopOpen
          ? '可一次勾选多人批量登记；生产类任务可直接选在职车间成员，提交后自动加入本项目成员。'
          : '可一次勾选多人批量登记，按每人各自时薪核算人工成本。',
      },
      {
        key: 'split_mode',
        label: '多人分配方式',
        type: 'select',
        options: [
          { value: 'split', label: '合计总工时按人数平摊（如 3 人共 24 小时 → 每人 8 小时）' },
          { value: 'each', label: '每人各计填写工时（如 3 人各 8 小时 → 共 24 小时）' },
        ],
        initial: 'split',
        visibleWhen: multiPeople,
        hint: '按人数平摊可避免多人工时堆在一人名下导致每日 24 小时冲突；每人每天仍各自校验不超过 24 小时。',
      },
      { key: 'multi', label: '连续多天（按天平均拆分）', type: 'boolean', optional: true, hint: '合计工时超过一天时勾选，例如画图 120 小时分布在 10/01～10/14。' },
      { ...date('start_date', '开始日期'), visibleWhen: multi },
      { ...date(), visibleWhen: (data: Row) => !multi(data) },
      { ...date('date', '结束日期'), initial: today(), visibleWhen: multi },
      {
        ...t('hours', '工时'),
        visibleWhen: (data: Row) => !multi(data),
        hint: '单人登记为当天小时数（≤24）；选多人时按上方分配方式拆到每人（每人当天 ≤24 小时）。',
      },
      {
        key: 'hours',
        label: '合计工时',
        numeric: { scale: 2, min: 0.01, max: 24 * 62 * 50 },
        visibleWhen: multi,
        hint: '开始至结束日期内的合计小时数；按天平均拆分（含周末），每人每天不超过 24 小时，最长 62 天。只算工作日时请把日期段拆开登记。',
      },
      optionalNote('工作内容'),
    ]
    // 原执行人若已被移出项目，就不预选一个注定被服务端拒绝的人。
    initial = { multi: false, split_mode: 'split', users: defaultPerson != null ? [defaultPerson] : [] }
    gate = {
      ...gate,
      successNote: (result: Row) => {
        const notes: string[] = []
        if (Number(result?.people_count) > 1) {
          notes.push(
            result.split_mode === 'each'
              ? `已为 ${result.people_count} 人每人各登记 ${result.per_person_hours} 小时（合计 ${result.hours} 小时）。`
              : `已按 ${result.people_count} 人平摊登记合计 ${result.hours} 小时（人均 ${result.per_person_hours} 小时）。`,
          )
        }
        if (Array.isArray(result?.auto_added_members) && result.auto_added_members.length) {
          notes.push(`已自动将 ${result.auto_added_members.join('、')} 加入本项目成员。`)
        }
        return notes.join('')
      },
    }
  }
  if (name === '更正工时') {
    fields = [
      date(),
      { key: 'hours', label: '更正后工时', hint: '填 0 撤销原工时，保留纠错记录。' },
      reason,
    ]
    if (can(['admin']) && r.hourly_cost != null && Number(r.hourly_cost) === 0) {
      fields.splice(2, 0, {
        key: 'verified_hourly_cost', label: '补正历史小时成本（元）', optional: true, numeric: { scale: 2, min: 0.01 },
        hint: '留空沿用原费率。仅当原工时当天适用标准与人员档案一致时填写，并保留原日期、工时，在原因中注明依据。系统冲销原行并重记一次。',
      })
    }
    // 更正原因必须由更正人填写：原记录的工作内容不能预填进来，否则不写原因也能提交。
    initial = { date: r.date, hours: r.hours }
  }
  if (name === '改计划日期') {
    fields = [{ ...date('due_date', '新的计划完成日期'), hint: `${r.due_date ? `原计划 ${r.due_date}` : '原未设计划日期'}。执行人和专业不变，保存后通知执行人。` }, reason]
    initial = { due_date: r.due_date || '' }
  }
  if (name === '重新分配') {
    const preShipment = ['design', 'purchase', 'assembly', 'test', 'shipping'].includes(String(r.kind))
    const workshopOpen = isWorkshopTask(r.kind, r.discipline)
    const inAssignScope = (id: unknown) => participants(c.users, scope, workshopOpen).some(u => u.id === id)
    fields = [
      {
        ...executorField(c, scope, workshopOpen),
        optionsFor: data => projectPeople(c, scope, false, isWorkshopTask(r.kind, data.discipline || r.discipline)),
      },
      disciplineField(),
      date('due_date', '计划完成日期', true),
      ...(preShipment ? [{ key: 'batch_no', label: '计划交付批次（选填）', type: 'text' as const, optional: true, placeholder: '如 1、2；留空表示全项目通用' }] : []),
      reason,
    ]
    initial = { assignees: taskAssignees(r).filter(inAssignScope), discipline: r.discipline, due_date: r.due_date || '', ...(preShipment ? { batch_no: r.batch_no ?? '' } : {}) }
  }
  if (name === '重开任务') {
    // 重开时必须确认执行人：原执行人可能已经被移出项目，沿用旧值只会在服务端被拒。
    const workshopOpen = isWorkshopTask(r.kind, r.discipline)
    const inReopenScope = (id: unknown) => participants(c.users, scope, workshopOpen).some(u => u.id === id)
    fields = [executorField(c, scope, workshopOpen), reason]
    initial = { assignees: taskAssignees(r).filter(inReopenScope) }
  }
  return { title: name, path, fields, initial, method, readonly, ...gate, ...(prepare ? { prepare } : {}),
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
    // 「连续多天」只是表单开关，不提交给服务端；单人仍传 user 保持兼容，多人传 users + split_mode。
    ...(name === '登记工时'
      ? {
          prepare: ({ multi: _multi, users, split_mode, ...data }: Row) => {
            const list = Array.isArray(users) ? users : []
            return list.length === 1
              ? { ...data, user: list[0] }
              : { ...data, users: list, split_mode: split_mode || 'split' }
          },
        }
      : {}),
    ...(name === '修改项目号' ? { notice: { type: 'info' as const, text: '销售单、采购、库存、收付款等单据都按项目关联显示，修改后各处自动显示新项目号；已打印或导出的纸质单据不会变化，修改记录保留在操作审计中。' } } : {}),
    ...(name === '编辑项目' && !teamOnly && ['draft', 'quoted'].includes(r.status) ? { notice: { type: 'warning' as const, text: '历史未签约项目修改需求后将清除原报价，请到关联销售单重新报价并签约。' } } : {}),
  }
}
