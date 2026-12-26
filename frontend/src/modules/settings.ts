import { choices } from './shared'
import { dateTimeText } from '../utils/datetime'
import { select } from './shared'
export const userFields = (current: string[] = []): Field[] => [
  t('username', '用户名'),
  t('display_name', '姓名'),
  { key: 'roles', label: '角色', type: 'checks', initial: ['member'], hint: '勾选可兼任的岗位，至少选择一个。权限按业务合并，报表需单独授权；本人申请仍需他人审批。',
    options: choices(roleChoices(current)),
  },
  { key: 'hourly_cost', label: '小时成本（元）', initial: '0.00' },
  { key: 'department', label: '所属部门', optional: true, placeholder: '如：机械部、电气部、装配车间、采购部' },
  { key: 'hire_date', label: '入职日期', type: 'date', optional: true },
  { key: 'probation_end_date', label: '试用期到期日', type: 'date', optional: true },
  { key: 'contract_end_date', label: '劳动合同到期日', type: 'date', optional: true },
  { key: 'wecom_userid', label: '企业微信 UserId', optional: true, placeholder: '选填，绑定后支持企微扫码登录与审批卡片推送' },
  { key: 'management_reports', label: '经营报表权限（仅项目经理角色，总经理默认可看）', type: 'boolean', initial: false },
  { key: 'password', label: '密码', type: 'password', randomPassword: true, hint: '可随机生成或自行设置，不限制长度和字符组合。请通知用户登录后在“设置 → 我的账户”修改密码；编辑时留空则不修改，重设密码会同时解除登录锁定。' },
  { key: 'is_active', label: '启用', type: 'boolean' },
]
import { can, roleChoices, roleLabels } from '../session'
import type { Command } from '../types'
import type { Field } from '../types'
import type { Row } from '../types'
import type { Column } from '../types'
import { t } from './shared'
import { C } from './shared'
import { endpoint } from './shared'
// 审计操作名为「对象.动作」，对象是后端模型名（小写），动作可能含连字符或多段（如 bank.return-unclaimed.reverse）。
const auditObjects: Record<string, string> = {
  record: '业务记录', sale: '销售', salesorder: '销售单', project: '项目', purchase: '采购', purchaseorder: '采购单', purchaseline: '采购行', purchasewarranty: '质保',
  task: '任务', tasknotice: '任务提醒', bom: 'BOM', bomline: 'BOM 行', document: '附件', stock: '库存', stockmove: '出入库流水', payment: '收付款', paymentevidence: '收付凭证',
  entry: '款项', delivery: '交付单', reconciliation: '对账', bankrecord: '银行流水', bankmatch: '银行匹配', bankoffset: '银行冲抵', timeentry: '工时', contractamendment: '合同变更',
  item: '物料', partner: '往来单位', supplier: '供应商', user: '用户', company: '公司', code: '编号', period: '锁账', import: '导入', module: '业务模块',
  hrrequest: '人力行政申请', hrattendance: '企微月度考勤', hrattendanceperiod: '企微考勤期间', hrattendancerecord: '考勤核对记录',
  hrquota: '年假额度', hrleavequota: '年假额度', hrcompoff: '调休调账', hrcompoffadjustment: '调休调账',
  hrcompensation: '员工薪资方案', hrcompensationprofile: '员工薪资方案', hrpayroll: '月度工资表', hrpayrollperiod: '月度工资表', hrpayrollitem: '工资单明细',
  invoice: '发票台账', companyexpense: '公司费用', expenseclaim: '报销单',
  inbox: '收件目录', inboxfolder: '收件目录', inboxfile: '收件文件', inboxentry: '收件明细', ai: 'AI 识别', importlayout: '导入格式', partner_bank_change: '收款账号改动', partnerbankchange: '收款账号改动',
  timedraft: '工时草稿', time_draft: '工时草稿', stocktakebatch: '批量盘点单', stocktake: '批量盘点',
  autorule: '自动办理', autorecord: '自动办理', chat: '聊天助手', chatitem: '聊天助手', feedback: '问题反馈', system: '系统', upgradejob: '系统升级',
}
const auditActions: Record<string, string> = {
  create: '新增', update: '修改', edit: '编辑', change_code: '修改项目号', delete: '删除', restore: '恢复', purge: '强制清空', quote: '报价', invalidate_quote: '需求变更后重新报价', sign: '签约', amend: '变更合同', transfer: '转交',
  submit: '提交', approve: '批准', reject: '退回', withdraw: '撤回', return_early: '销假（提前返岗）', receive: '收货', quality_accept: '质量验收', quality_return: '质量退货', warranty: '质保登记', cancel: '取消', cancel_remainder: '取消未收余量',
  complete: '完成', start: '开始', 'start-date': '补录或更正开始日期', 'completion-date': '补录或更正完成日期', revise: '变更', milestones: '调整里程碑', supervisors: '调整负责人',
  close: '结项', reopen: '重开', budget: '调整预算', delivery_plan: '交付计划', notice_read: '已读提醒', 'notice-read': '已读提醒', ship: '发货', ship_open: '带遗留发货', finish: '登记全部发完', undo_accept: '撤销验收', undo_return_purchase: '撤销采购退货', unpay: '撤销核付', undo_ship: '撤销发货', undo_finish: '取消全部发完', trigger_undo: '恢复等待起算', punch_edit: '修改整改项', punch_remove: '删除整改项', revoke: '撤回批准', ship_date: '更正发货日期', accept: '验收', due_date: '调整到期日', pay: '登记收付款', reverse: '冲销',
  evidence: '上传付款凭证', match: '匹配', batch_match: '批量核销应付', match_payroll: '核销工资代发', match_company_expense: '核销公司费用', match_non_operating: '非经营往来核销', unmatch: '取消匹配', void: '作废', review: '复核', batch_review: '批量核实户名', issue: '领料', return_material: '项目退料', return_batch: '批量退料', reverse_slip: '冲回领料单', reverse_receipts: '冲回收货', return_purchase: '采购退货', opening: '期初入库', register: '登记现有库存', remark: '修改备注', contract_info: '修改合同信息', contract_archive: '归档合同', count: '盘点',
  ai: 'AI 识别设置', wecom: '企业微信集成配置', wecom_bot: '企业微信聊天助手设置', press: '点卡片按钮', bind: '绑定企业微信账号', wecom_login: '企业微信扫码登录', push_reminders: '推送企微预警提醒',
  setting: '修改规则', done: '办好', apply: '按建议办理', email: '批量填写邮箱', ask: '调用 AI', layout: '确认列对应关系', folder: '设置目录', process: '处理文件', revert: '整份撤销', dismiss: '标为不用处理', request: '登记改动',
  upload: '上传', download: '下载', remove: '移除', confirm: '确认', monthly_confirm: '月度对账确认', monthly_check: '登记已对账', monthly_uncheck: '撤销已对账', configure: '修改规则', lock: '锁账', unlock: '解锁', unlock_login: '解除登录锁定', partners: '往来单位导入', entries: '款项导入',
  'import-evidence': '导入凭证', 'return-unclaimed.reverse': '退回未认领款项冲销', 'return-unclaimed': '退回未认领款项', 'internal-transfer': '内部账户互转核销', 'internal-transfer.reverse': '撤销内部账户互转',
  import_confirm: '企微考勤导入', resolve: '核销差异', upsert: '设置额度', batch_init: '批量初始化', adjust: '登记调账',
  generate: '核算生成', edit_item: '调整明细', import_tax: '批量导入个税', finance_confirm: '财务复核确认', approve_pay: '批准发放',
  'upgrade.start': '发起升级', 'upgrade.complete': '升级完成', 'upgrade.fail': '升级失败',
}
const auditFields: Record<string, string> = {
  adjusted_entries: '重算到期日的款项数', reason: '原因', note: '备注', name: '名称', code: '编号', date: '日期', status: '状态', amount: '金额', quantity: '数量', unit_price: '单价', locked_through: '锁账截止',
  locked: '解除前处于锁定', via: '途径',
  before: '修改前', after: '修改后', from: '原', to: '新', kind: '类型', title: '标题', operation: '操作', month: '月份', year: '年度',
  selected_modules: '勾选模块', cleared_modules: '实际清空模块', cascaded_modules: '级联模块', total_deleted: '共删除记录', deleted_documents: '删除附件', deleted_counts: '各模块删除条数', table_counts: '各表删除条数', unlinked: '解除关联',
  category: '类型', duration_days: '申请天数', duration_hours: '申请小时', before_days: '原天数', after_days: '实际天数', actual_end_date: '实际结束日期',
  over_bom: '超BOM领料', over_bom_excess: '超BOM数量', over_bom_reason: '超BOM原因', pay_date: '发放日期', gross_pay: '税前应发', income_tax: '个税', net_pay: '实发工资', employer_cost: '企业全口径人工',
  has_advances: '含预付负余额', advance_count: '预付负余额单数', direction: '发票方向', invoice_number: '发票号码', tax_amount: '税额', partner: '往来单位',
  payroll_period: '工资表周期', company_expense: '公司费用', entry: '项目费用款项', self_approved: '管理员例外自审', count: '条数', moves: '流水ID',
}
const auditHidden = new Set(['expected_revision', 'revision', 'period_revision', 'fingerprint'])
export function auditOperation(operation: string) {
  const dot = operation.indexOf('.')
  if (dot < 0) return operation
  const object = operation.slice(0, dot), action = operation.slice(dot + 1)
  return auditObjects[object] && auditActions[action] ? `${auditObjects[object]} · ${auditActions[action]}` : operation
}
// 对象显示为「类型 + 业务编号」（后端附带 resource_label），没有编号时显示类型与序号。
export function auditObject(row: Row) {
  const [model = '', id = ''] = String(row.resource ?? '').split(':')
  const name = auditObjects[model]
  if (!name) return String(row.resource ?? '')
  if (row.resource_label) return `${name} ${row.resource_label}`
  return /^\d+$/.test(id) ? `${name} #${id}` : `${name} ${id === 'all' ? '全部业务模块' : id}`
}
// 详情原样是 JSON 对象；这里按「字段：值」逐项展示，未知字段保留原名，避免整段截断的花括号。
export function auditDetail(detail: unknown) {
  if (!detail || typeof detail !== 'object') return detail == null || detail === '' ? '—' : String(detail)
  const entries = Object.entries(detail as Row).filter(([key]) => !auditHidden.has(key))
  if (!entries.length) return '—'
  return entries.map(([key, value]) => {
    const text = value == null || value === '' ? '空' : typeof value === 'boolean' ? (value ? '是' : '否') : typeof value === 'object' ? JSON.stringify(value) : String(value)
    return `${auditFields[key] || key}：${text}`
  }).join('；')
}
// 编号规则的用途、日期格式与重置周期名称，设置页与初次安装向导共用。
export const codeRuleNames: Record<string, string> = { project: '项目', sale: '销售单', purchase: '采购单', delivery: '交付单', item: '物料', partner: '往来单位', reconciliation: '对账单', issue_slip: '领料单', hr_request: '人力行政申请', expense_claim: '报销单' }
export const codeDateFormats: Record<string, string> = { YY: '两位年', YYYY: '年', YYYYMM: '年月', YYYYMMDD: '年月日' }
export const codeResetCycles: Record<string, string> = { never: '不重置', year: '每年', month: '每月', day: '每天' }
export const columns: Record<string, Column[]> = {
  users: [
    C('username', '用户名'),
    C('display_name', '姓名'),
    C('department', '部门'),
    { key: 'roles', label: '角色', format: r => (r.roles ?? [r.role]).map((role: string) => roleLabels[role] || role).join('、') },
    C('wecom_userid', '企微账号'),
    C('hourly_cost', '小时成本'),
    C('hire_date', '入职日期'),
    C('contract_end_date', '合同到期'),
    C('management_reports', '经营报表权限'),
    C('is_active', '启用'),
    // 连续输错密码会暂停该账号的密码登录，管理员可在操作里解除。
    { key: 'login_locked_until', label: '登录状态', format: r => r.login_locked_until ? `已锁定至 ${dateTimeText(r.login_locked_until)}` : '正常' },
  ],
  company: [
    C('name', '公司名称'),
    C('tax_id', '纳税人识别号'),
    C('bank_name', '开户银行'),
    C('bank_account', '银行账号'),
    C('address', '地址'),
    C('phone', '电话'),
    { key: 'locked_through', label: '业务锁账至', format: r => r.locked_through || '未锁账' },
  ],
  codes: [
    { key: 'key', label: '用途', format: r => codeRuleNames[String(r.key)] || r.key },
    C('prefix', '前缀'), { key: 'date_format', label: '日期格式', format: r => r.date_format || '无日期' }, C('padding', '流水位数'),
    { key: 'reset_cycle', label: '重置周期', format: r => codeResetCycles[String(r.reset_cycle)] || r.reset_cycle }, C('counter', '当前序号'),
  ],
  audit: [
    { key: 'actor', label: '操作人', format: r => r.actor_name || (r.actor ? `用户 #${r.actor}` : '系统') },
    { key: 'operation', label: '操作', format: r => auditOperation(r.operation) },
    { key: 'resource', label: '对象', format: r => auditObject(r) },
    { key: 'detail', label: '详情', format: r => auditDetail(r.detail) },
    { key: 'created_at', label: '时间', format: r => dateTimeText(r.created_at) },
  ],
}
export function createLabel(resource: string) {
  return (
    ({ users: can(['admin']) && '新增用户' } as Record<string, string | boolean>)[resource] || ''
  )
}
export async function createCommand(resource: string, projectId?: number): Promise<Command> {
  let fields: Field[] = []
  let path = endpoint(resource)
  if (resource === 'users') fields = userFields()
  return {
    title: String(createLabel(resource)),
    path,
    fields,
    initial: projectId ? { project: projectId } : {},
  }
}
export function actionNames(resource: string, r: Row): string[] {
  const a: string[] = []
  if (['users', 'company', 'codes'].includes(resource) && can(['admin'])) a.push('编辑')
  if (resource === 'codes' && r.key === 'project' && can(['admin']) && !(r.prefix === 'ATM' && r.date_format === 'YY' && Number(r.padding) === 2 && r.reset_cycle === 'year')) a.push('应用项目规范')
  if (resource === 'company' && can(['admin'])) a.push('锁账与重开')
  if (resource === 'users' && can(['admin']) && r.login_locked_until) a.push('解除登录锁定')
  return a
}
export async function actionCommand(resource: string, r: Row, name: string): Promise<Command> {
  if (resource === 'codes' && r.key === 'project' && name === '应用项目规范' && can(['admin'])) return {
    title: '应用项目编号规范', path: `${endpoint(resource)}${r.id}/configure/`,
    fields: [t('reason', '应用原因')],
    prepare: data => ({ prefix: 'ATM', date_format: 'YY', padding: 2, reset_cycle: 'year', reason: data.reason, expected_revision: r.revision }),
    notice: { type: 'warning', text: `设置为 ATM＋两位年＋两位流水，每年01–99。当前已用流水为 ${r.counter ?? 0}，不会重置或改写历史项目编号。当前序号达到99后，本年度将无法继续取号；请先核对实际项目数量。` },
  }
  if (resource === 'users' && name === '解除登录锁定' && can(['admin'])) {
    const who = String(r.display_name || r.username)
    return {
      title: name, path: `${endpoint(resource)}${r.id}/unlock-login/`, fields: [], subject: who,
      notice: { type: 'warning', text: `「${who}」连续输错密码，已暂停密码登录至 ${dateTimeText(r.login_locked_until)}。解除后可立即用原密码登录，不改密码；如果不是本人在尝试，建议同时重设密码。` },
    }
  }
  if (resource === 'company' && name === '锁账与重开') return {
    title: name, path: `${endpoint(resource)}${r.id}/period-lock/`,
    fields: [{ key: 'locked_through', label: '锁账截止日期', type: 'date', optional: true, hint: '截止日及以前禁止补录。调早日期可重开部分期间，清空则全部重开。' }, t('reason', '锁账或重开原因')],
    initial: { locked_through: r.locked_through || '' },
    prepare: data => ({ ...data, locked_through: data.locked_through || null, expected_revision: r.period_revision }),
    notice: { type: 'warning', text: '锁账前请完成收退货、工时、费用及资金核对并备份。变更会记录操作者、前后日期和原因；此功能不替代法定会计结账。' },
  }
  if (name === '编辑' && resource === 'codes') return {
    title: '编辑编号规则', path: `${endpoint(resource)}${r.id}/configure/`,
    fields: [t('prefix', '前缀'), select('date_format', '日期格式', choices({ none: '无日期', ...codeDateFormats })),
      t('padding', '流水位数（1–10）'), select('reset_cycle', '重置周期', choices(codeResetCycles)), t('reason', '修改原因')],
    initial: { ...r, date_format: r.date_format || 'none' }, prepare: data => ({ ...data, date_format: data.date_format === 'none' ? '' : data.date_format, expected_revision: r.revision }),
    notice: { type: 'info', text: '项目规范：ATM＋两位年＋两位流水，按年重置。物料选择产品编码类别后按类别＋年份（无图固定99）＋六位流水生成，未分类才使用这里的普通规则。修改不改变历史编码或回退当前流水。' },
  }
  if (name !== '编辑' || !['users', 'company'].includes(resource)) throw new Error('不支持的设置操作。')
  const fields = resource === 'company'
    ? [
      t('name', '公司名称'),
      t('tax_id', '纳税人识别号（税号）', true),
      t('bank_name', '开户银行', true),
      t('bank_account', '银行账号', true),
      t('address', '地址', true),
      t('phone', '电话', true),
    ]
    : userFields(r.roles ?? [r.role]).map(f => f.key === 'password' ? { ...f, optional: true } : f)
  return { title: name, path: endpoint(resource) + r.id + '/', fields, initial: r, method: 'patch',
    // 公司选填资料清空后也提交空串，否则 PATCH 不带该字段会保留原值。
    ...(resource === 'company' ? { prepare: (data: Row) => ({ ...data, address: data.address ?? '', phone: data.phone ?? '', tax_id: data.tax_id ?? '', bank_name: data.bank_name ?? '', bank_account: data.bank_account ?? '' }) } : {}) }
}
