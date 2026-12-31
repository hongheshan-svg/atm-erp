import { BUYER_ROLES, can, hasRoles, operations, purchaseReader, purchasing, roleLabels } from '../session'
import { today } from '../forms'
import type { Field } from '../types'
import type { Column } from '../types'
import type { Option } from '../types'
import type { Row } from '../types'
export const ledgerStatus = (row: Row) => row.reversal_of ? '冲销记录' : row.reversed_by ? '已冲销' : '有效'
export const t = (key: string, label: string, optional = false): Field => ({ key, label, optional })
export const date = (key = 'date', label = '日期', optional = false): Field => ({
  key,
  label,
  type: 'date',
  initial: ['date', 'received_date'].includes(key) ? today() : '',
  optional,
})
export const select = (key: string, label: string, opts: Option[], optional = false): Field => ({
  key,
  label,
  type: 'select',
  options: opts,
  optional,
})
export const choices = (values: Record<string, string>): Option[] =>
  Object.entries(values).map(([value, label]) => ({ value, label }))
export const rows = (key: string, label: string, fields: Field[]): Field => ({
  key,
  label,
  type: 'rows',
  fields,
})
export const reason = t('reason', '原因 / 说明')
// 收货、领料、登记收付款等正向日常动作的说明选填，不填时服务端按动作名记录（如「采购收货」）；
// 退料、退货、冲销、取消等纠错动作仍用上面必填的 reason。
// 标签默认沿用「原因 / 说明」，只是不再必填。
export const optionalReason = (label = '原因 / 说明', placeholder = '选填；不填按本次操作名称记录'): Field => ({ key: 'reason', label, optional: true, placeholder, type: 'text', wide: false })
// 列表单元格跳到关联单据：项目页、采购单明细（采购页按 focus 打开）。无权查看时只显示文字。
export const projectLink = (row: Row) => row.project && operations() ? `/projects/${row.project}` : undefined
export const purchaseLink = (row: Row) => row.purchase && purchaseReader()
  ? { path: '/purchases', query: { resource: 'purchases', focus: String(row.purchase), project: String(row.project || 'all') } }
  : undefined
export const qty = t('quantity', '数量')
export const price = t('unit_price', '含税单价（元）')
export const buyer = purchasing
export const warehouse = () => can(['admin', 'warehouse'])
export const finance = () => can(['admin', 'finance'])
export const C = (key: string, label: string): Column => ({ key, label })
// 物料、项目、往来单位都会长到几千上万条，一次性灌进 <select> 既要几十个分页请求，
// 也会把几万个 option 节点塞进 DOM；这三类一律走 RemoteSelect 的分页搜索。
export const remote = (key: string, label: string, path: string, extra: Partial<Field> = {}): Field => ({
  key,
  label,
  type: 'select',
  remotePath: path,
  ...extra,
})
export const project = (extra: Partial<Field> = {}): Field =>
  remote('project', '项目', '/business/projects/', {
    remoteFilter: (row) => !['draft', 'quoted', 'closed', 'cancelled'].includes(String(row.status)),
    ...extra,
  })
export const item = (extra: Partial<Field> = {}): Field =>
  remote('item', '物料', '/business/items/', { remoteParams: { is_active: true }, ...extra })
export const customer = (key = 'customer', label = '客户', extra: Partial<Field> = {}): Field =>
  remote(key, label, '/business/partners/', {
    remoteParams: { is_active: true },
    remoteFilter: (row) => row.kind !== 'supplier',
    ...extra,
  })

// 与服务端 execution.is_project_participant 同一口径：
// 1. 已加入本项目成员或项目负责人的在职员工（含销售经理、人事行政等）均可被指派任务、交付验收与整改；
// 2. 跨项目全局岗位（管理员、总经理、采购、仓管、财务）无需重复加入成员即可参与；
// 3. 生产/现场类任务在 workshopOpen=true 时额外放行在职纯普通成员（车间装配/接线员），选中后自动入组。
export const OPERATION_ROLES = [
  'admin',
  'general_manager',
  'manager',
  'purchase_manager',
  ...BUYER_ROLES,
  'warehouse',
  'finance',
  'member',
  'production_manager',
  'mechanical_engineer',
  'electrical_engineer',
]
export const WORKSHOP_TASK_KINDS = ['assembly', 'test', 'install', 'service', 'site']
export function isWorkshopTask(kind?: unknown, discipline?: unknown): boolean {
  return WORKSHOP_TASK_KINDS.includes(String(kind || '')) || String(discipline || '') === 'production'
}
export function isWorkshopMember(u: Row): boolean {
  const list = Array.isArray(u.roles) && u.roles.length ? u.roles : u.role ? [u.role] : []
  return list.length === 1 && list[0] === 'member'
}
const GLOBAL_PROJECT_ROLES = ['admin', 'general_manager', ...BUYER_ROLES, 'purchase_manager', 'warehouse', 'finance']
export function participants(users: Row[], scope?: Row | null, workshopOpen = false): Row[] {
  if (!scope) return users
  const inside = new Set([scope.manager, ...(scope.members ?? [])])
  return users.filter(
    (u) => inside.has(u.id) || hasRoles(u, GLOBAL_PROJECT_ROLES) || (workshopOpen && isWorkshopMember(u)),
  )
}

export function endpoint(resource: string) {
  return `${['users'].includes(resource) ? '/auth/' : ['company', 'codes', 'audit'].includes(resource) ? '/core/' : '/business/'}${resource}/`
}
export const labels: Record<string, string> = {
  bank: '银行转账', bank_acceptance: '银行承兑', commercial_acceptance: '商业承兑', cash: '现金',
  signed: '已签约',
  draft: '草稿',
  quoted: '已报价',
  active: '执行中',
  delivering: '交付中',
  warranty: '已验收',
  closed: '已结项',
  cancelled: '已取消',
  submitted: '待批准',
  approved: '待收货',
  partial: '部分收货',
  received: '已收货',
  open: '待完成',
  done: '已完成',
  design: '设计',
  assembly: '装配',
  test: '调试',
  install: '安装',
  acceptance: '验收',
  service: '售后',
  opening: '期初',
  receipt: '采购收货',
  issue: '项目领料',
  outsource_issue: '委外发料',
  outsource_return: '委外回料',
  transfer: '库位调拨',
  return: '项目退料',
  purchase_return: '采购退货',
  receipt_reversal: '反审冲回',
  scrap: '旧版报废',
  rework: '送修改制',
  count: '盘点',
  receivable: '应收',
  payable: '应付',
  expense: '费用',
  customer: '客户',
  supplier: '供应商',
  both: '客户及供应商',
  ...roleLabels,
  reconciliation: '对账单',
  drawing: '图纸',
  contract: '合同',
  delivery: '交付验收',
  other: '其他',
}
// 附件分类与库存流水共用 receipt 等取值，按列区分，避免「结算凭证」被显示成「采购收货」。
export const categoryLabels: Record<string, string> = {
  drawing: '图纸', contract: '合同', receipt: '结算凭证', delivery: '交付验收', other: '其他',
}
// 只有这些列存的是枚举值。用户名、名称、说明等自由文本即使恰好是 admin、test、other 也要原样显示。
const ENUM_KEYS = new Set(['status', 'kind', 'method', 'role', 'project_status'])
export function display(value: any, key?: string) {
  if (value == null || value === '') return '—'
  if (typeof value === 'boolean') return !key || key === 'is_active' ? (value ? '启用' : '停用') : value ? '是' : '否'
  if (typeof value === 'object') return JSON.stringify(value)
  if (key === 'category') return categoryLabels[String(value)] || String(value)
  if (key && !ENUM_KEYS.has(key)) return String(value)
  return labels[String(value)] || String(value)
}

export const codeField = (label = '编号', key = 'code'): Field => ({ key, label, optional: true, hint: '可自行编号（最多 30 个字符），留空自动生成；编号不能重复，开头的 0 会原样保留（如 007）。' })
