import { roleLabels } from './session'
import { partTypes } from './product-categories'
// Only expose filters implemented by the corresponding list API.
// `params`：个别选项需要带多个查询参数（如「进行中」= 待完成且已开始），没有时就是 { [key]: 选项值 }。
// `allParams`：选「全部」时附带的查询参数（如任务列表默认不显示已取消）。
export type ResourceFilter = { key: string; label: string; options: Record<string, string>; params?: Record<string, Record<string, string>>; allParams?: Record<string, string> }
export const resourceFilters: Record<string, ResourceFilter> = {
  users: { key: 'role', label: '用户角色', options: roleLabels },
  stocks: { key: 'item__part_type', label: '物料类别', options: partTypes },
  sales: { key: 'status', label: '销售状态', options: { draft: '草稿', quoted: '已报价', signed: '已签约', cancelled: '已取消' } },
  projects: { key: 'status', label: '项目状态', options: { active: '执行中', delivering: '交付中', warranty: '已验收', closed: '已结项', cancelled: '已取消' } },
  purchases: { key: 'status', label: '采购状态', params: { pending_reversal: { pending_reversal: 'true' } }, options: { pending_reversal: '待反审', draft: '草稿', submitted: '待批准', approved: '待收货', partial: '部分收货', received: '已收货', cancelled: '已取消' } },
  tasks: { key: 'status', label: '任务状态', options: { open: '待完成', started: '进行中', done: '已完成', cancelled: '已取消' }, params: { started: { status: 'open', started: 'true' } }, allParams: { hide_cancelled: 'true' } },
  items: { key: 'part_type', label: '物料类别', options: partTypes },
  partners: { key: 'kind', label: '往来类型', options: { customer: '客户', supplier: '供应商', both: '客户及供应商' } },
  entries: { key: 'kind', label: '款项类型', options: { receivable: '应收', payable: '应付', expense: '费用' } },
  payments: { key: 'direction', label: '收付方向', options: { in: '收款', out: '付款' } },
  deliveries: { key: 'accepted', label: '验收状态', options: { false: '待验收', true: '已验收' } },
  reconciliations: { key: 'status', label: '对账状态', options: { draft: '待确认', confirmed: '已确认', void: '已作废' } },
  'bank-records': { key: 'state', label: '流水状态', options: { open: '待认领 / 匹配', suggested: '有匹配建议', review: '待核实户名', done: '已核对', void: '已作废' } },
  'acceptance-bills': { key: 'state', label: '核销状态', options: { open: '待认领 / 待核销', suggested: '有匹配建议', done: '已核销', void: '已作废' } },
  documents: { key: 'category', label: '附件分类', options: { drawing: '图纸', contract: '合同', receipt: '结算凭证', delivery: '交付验收', other: '其他' } },
  moves: { key: 'kind', label: '流水类型', options: { opening: '期初', receipt: '采购收货', issue: '项目领料', return: '项目退料', purchase_return: '采购退货', receipt_reversal: '反审冲回', count: '盘点', scrap: '旧版报废', rework: '送修改制' } },
}
export function filterQuery(config: ResourceFilter | undefined, value: string): Record<string, string> {
  if (!config) return {}
  if (!value) return config.allParams || {}
  return config.params?.[value] || { [config.key]: value }
}
// 搜索条上的附加筛选/排序（可选）：person = 从用户目录选一人，check = 勾选，sort = 排序下拉，select = 带「全部」的下拉；值直接作为查询参数。
export type ExtraFilter = { key: string; label: string; kind: 'person' | 'check' | 'sort' | 'select'; roles?: string[]; value?: string; options?: Record<string, string> }
export const projectTypes: Record<string, string> = {
  sales: '销售项目', trade: '代采购项目', research: '内部研发', trial: '试制项目', self_use: '自用项目', presale: '售前项目',
}
export const extraFilters: Record<string, ExtraFilter[]> = {
  projects: [
    { key: 'project_type', label: '项目类型', kind: 'select', options: projectTypes },
    { key: 'manager', label: '负责人', kind: 'person', roles: ['general_manager', 'manager', 'admin'] },
    { key: 'overdue', label: '只看有逾期', kind: 'check', value: 'true' },
    { key: 'ordering', label: '排序', kind: 'sort', options: { '': '默认排序', due_date: '计划交期最近', '-due_date': '计划交期最远', '-task_overdue': '逾期任务最多' } },
  ],
  reconciliations: [{ key: 'kind', label: '对账类型', kind: 'select', options: { settlement: '业务对账', prepayment: '预付款核准', refund: '退款对账' } }],
  purchases: [{ key: 'kind', label: '采购类别', kind: 'select', options: partTypes }],
  'acceptance-bills': [
    { key: 'bill_type', label: '票据种类', kind: 'select', options: { bank_acceptance: '银行承兑', commercial_acceptance: '商业承兑' } },
    { key: 'direction', label: '收付方向', kind: 'select', options: { in: '收票', out: '付票' } },
  ],
  time: [{ key: 'user', label: '人员', kind: 'person' }],
}
export const searchableResources = ['sales', 'projects', 'tasks', 'purchases', 'items', 'partners', 'documents', 'reconciliations', 'bank-records', 'acceptance-bills', 'users', 'stocks', 'entries', 'audit', 'issue-slips', 'payments', 'deliveries', 'time', 'moves']
// 带开始、结束日期筛选的列表（查询参数 date_from / date_to）。
export const datedResources = ['audit', 'issue-slips', 'payments', 'acceptance-bills', 'time', 'moves']
// 项目与销售同一套：长表单（新建项目）占满工作区，短操作在右侧面板，不再单独弹居中对话框。
export const sidePanelResources = ['projects', 'sales', 'purchases', 'items', 'partners', 'users', 'company', 'codes', 'audit', 'stocks', 'tasks', 'deliveries', 'entries', 'reconciliations', 'bank-records', 'acceptance-bills', 'payments']

// 未完成且早于今天（上海业务日期）的计划日期，与工作台逾期口径一致；只改展示，不改数据。
export function isOverdueCell(resource: string, key: string, row: Record<string, unknown>, day: string) {
  const date = String(row[key] || '')
  if (!date || date >= day) return false
  if (resource === 'purchases' && key === 'next_delivery_date') return !['received', 'cancelled', 'void'].includes(String(row.status))
  if (resource === 'tasks' && key === 'due_date') return row.status === 'open'
  // 项目交期：验收前（执行中、交付中）才算逾期；草稿、已验收、结项、取消不提示。
  if (resource === 'projects' && key === 'due_date') return ['active', 'delivering'].includes(String(row.status))
  return false
}
// 可点表头排序的列，与后端各列表的 sortable 一一对应（其余列由前端计算或合并显示，服务端不能排序）。
export const sortableColumns: Record<string, string[]> = {
  purchases: ['code', 'supplier_name', 'project_name', 'status', 'payment_due_date'],
  sales: ['code', 'name', 'customer_name', 'status'],
  entries: ['title', 'project_name', 'due_date', 'kind'],
  stocks: ['item_code', 'item_name', 'specification', 'brand', 'location', 'quantity', 'last_received_date'],
  items: ['code', 'name', 'specification', 'brand', 'drawing_number', 'unit', 'is_active'],
  partners: ['code', 'name', 'kind', 'contact', 'is_active'],
  tasks: ['title', 'status', 'due_date', 'assignee_name', 'project_name'],
  'issue-slips': ['code', 'project_name', 'issued_on', 'recipient'],
}
// 有独立单据页的资源：列表里可「在单据页打开」。
export const recordPages: Record<string, string> = { purchases: '/purchases', sales: '/sales' }

