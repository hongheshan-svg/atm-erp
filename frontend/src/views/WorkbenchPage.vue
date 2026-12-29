<script setup lang="ts">
import BatchApprovals from '../components/BatchApprovals.vue'
import ApprovalProgress from '../components/ApprovalProgress.vue'
import BusinessTable from '../components/BusinessTable.vue'
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { useNarrow } from '../utils/media'
import { CircleCheck, List, Document, Box, Wallet, ArrowRight, Upload, Download } from '@element-plus/icons-vue'
import { ElMessage, ElSkeleton } from 'element-plus'
import { read, write } from '../api'
import { today } from '../forms'
import { dateTimeText } from '../utils/datetime'
import { BUYER_ROLES, can, operations, productionTaskKinds, user } from '../session'
import AgentSuggestions from '../components/AgentSuggestions.vue'
import AutoRecords from '../components/AutoRecords.vue'
import MailInbox from '../components/MailInbox.vue'
import TaskNotices from '../components/TaskNotices.vue'
import RoleTaskGuide from '../components/RoleTaskGuide.vue'
import ActionDialog from '../components/ActionDialog.vue'
import ExceptionRadarPanel, { type ExceptionRadarData } from '../components/ExceptionRadarPanel.vue'
import { actionCommand, actionNames } from '../business'
import { useRouter } from 'vue-router'
import { message, requestKey } from '../utils/request'
import { money } from '../utils/money'
import { quantityText } from '../utils/quantity'
import type { Command, Row } from '../types'
type Bucket = { reversal_count?: number; count: number; page: number; results: Row[]; overdue_count?: number; overdue_total?: number; today_count?: number }
const work = ref<Record<string, Bucket>>({})
const mentions = ref<Row[]>([])
const exceptions = ref<ExceptionRadarData | null>(null)
const loading = ref(false), initialized = ref(false), error = ref(''), updated = ref('')
const day = ref(today())
let generation = 0
// 手机宽度（与列表组件同一判定）：待办表改为「事项 / 状态 / 处理」三列，类型和截止日期并入事项下方的副行。
const narrow = useNarrow()
const icons = { handover_projects: List, kitting_projects: Box, expiring_warranties: Box, supervised_tasks: List, sales: Document, quoted_sales: Document, sale_receivables: Wallet, tasks: List, production_tasks: List, approvals: CircleCheck, pm_monthly_statements: CircleCheck, pm_reconciliations: CircleCheck, pm_logistics: CircleCheck, boss_approvals: CircleCheck, prepayments: CircleCheck, hr_approvals: CircleCheck, hr_attendance_pending: Document, hr_payroll_tasks: Wallet, hr_lifecycle: Document, expense_claims: Wallet, finance_logistics: Wallet, receipts: Box, drafts: Document, approved_purchases: Document, shortage_projects: Box, low_stock: Box, revision_reviews: Document, contract_updates: Document, obsolete_parts: Box, settlements: Wallet, overdue_purchases: Box, reconciliations: Document, bank_records: Wallet, acceptance_bills: Wallet, inbox_files: Document, partner_bank_changes: CircleCheck }
// 交接待办：签约后待启动的项目、批准后待下单的采购、有缺料的项目、本人合同的逾期应收，各自成类，不再只能逐个项目翻找。
const labels: Record<string, string> = {
  handover_projects: '待启动项目', kitting_projects: '物理齐套与交期预警', expiring_warranties: '设备质保即将到期', supervised_tasks: '我负责确认的任务', tasks: '我的待办', production_tasks: '生产与售后派工', overdue_purchases: '采购明细逾期', approvals: '待批准采购', pm_monthly_statements: '待复核月度对账', pm_reconciliations: '待复核供应商对账', pm_logistics: '待复核快递与物流费', boss_approvals: '待总经理审批', prepayments: '待核准预付款', expense_claims: '待审批 / 核付报销', finance_logistics: '待付款快递与物流费', hr_approvals: '待审批人力行政申请', hr_attendance_pending: '待核销企微月度考勤', hr_payroll_tasks: '待处理月度工资表', hr_lifecycle: '试用期转正 / 合同到期',
  settlements: '到期收付 / 待退款', reconciliations: '待确认业务对账', bank_records: '银行待认领 / 匹配', acceptance_bills: '承兑汇票待认领 / 核销', inbox_files: '收件目录待处理', partner_bank_changes: '供应商收款账号待核实',
  receipts: '待收货', drafts: '采购草稿', approved_purchases: '已批准待下单', shortage_projects: '缺料待采购项目', low_stock: '安全库存低位预警', revision_reviews: '换版改单待确认', contract_updates: '换版待重签合同', obsolete_parts: '旧版待处理',
  sale_receivables: '我的合同逾期应收', quoted_sales: '已报价待签约', sales: '我的销售订单',
}
// 行上的「类型」按这一行的实际情况显示：「到期收付 / 待退款」一类里，应收显示到期待收、应付显示到期待付，只有负余额才是待退款。
function kindLabel(key: string, row: Row) {
  if (key === 'approvals' && row.reversal_request) return row.reversal_request.kind === 'order' ? '整单反审' : '入库冲回'
  if (key === 'settlements' && row.balance != null) {
    if (Number(row.balance) < 0) return '待退款'
    return row.kind === 'receivable' ? '到期待收' : '到期待付'
  }
  return labels[key]
}
const notes: Record<string, string> = {
  handover_projects: '本人负责的新项目，尽快排任务计划、建 BOM、设预算', kitting_projects: '在执行项目的真实物理齐套率（仅计已领+仓库合格在库）与采购交期晚于需求预警', expiring_warranties: '未来 60 天内质保到期的已交付设备，请提前联系客户安排质保巡检或续保', supervised_tasks: '按负责专业确认完成，并按人员和日期登记实际工时', tasks: '按计划推进项目任务', production_tasks: '参与项目的装配、调试、安装与售后任务，安排人员并跟进完成', overdue_purchases: '跟进超出承诺交期的未到货物料', approvals: '确认采购，衔接后续执行', pm_monthly_statements: '采购员提交的供应商月度对账单，复核通过后流转至财务确认', pm_reconciliations: '采购员发起的单笔供应商对账或预付款核准，复核通过后流转至财务或经理', pm_logistics: '采购员登记或导入的快递与物流费，复核通过后自动计入项目/公司费用并流转至财务付款', finance_logistics: '采购经理已复核通过的快递与物流费，可按承运商与账期合并付款并核销银行流水',
  prepayments: '按合同条款核准预付款', expense_claims: '及时审核员工费用报销或办理财务核付入账', hr_approvals: '及时审批历史人力行政申请', hr_attendance_pending: '完成企业微信月度考勤差异核销并锁账，供当月自动算薪', hr_payroll_tasks: '跟进月度工资表核算、财务个税复核与批准发放', hr_lifecycle: '30 天内到期的员工试用期转正与劳动合同续签提醒，请及时核对处理', settlements: '处理到期款项与退款', reconciliations: '核对差异，确认可结算额度',
  inbox_files: '查看没有自动入账的文件和行，逐项处理', partner_bank_changes: '打档案里的电话核实后，再启用新账号', boss_approvals: '付款、签约、有逾期款时的发货和重要改动，批准后才能办',
  bank_records: '核实户名和用途后认领或匹配', acceptance_bills: '收票认领到项目应收，付票批量核销已确认应付对账单', receipts: '核对到货，及时更新库存', drafts: '完善采购明细后提交',
  approved_purchases: '归档采购合同、向供应商下单并跟进到货', shortage_projects: '项目 BOM 仍有缺料，点项目直接打开 BOM 缺料清单，勾选后「从 BOM 多选下单」', low_stock: '常备标准件低于安全库存下限，可一键生成公共备库补货采购单',
  revision_reviews: 'BOM 换版后已批准采购里的新版明细，向供应商确认新图或取消余量，确认前仓库不能收货',
  contract_updates: '已归档合同的采购按新图改单后合同内容变了，与供应商签回后归档新版本',
  obsolete_parts: '换版后多出来的旧版：仓管报废或留作备件，工程师登记已装机报废，采购开返修单',
  sale_receivables: '本人销售合同已过到期日的应收，联系客户回款', quoted_sales: '跟进客户确认，及时签约', sales: '跟进报价、签约、交付和回款',
}
const count = (key: string) => work.value[key]?.count || 0
// 「我的待办」已在「接下来的任务」区块带完整入口和总数，这里不再重复列一类。
const groups = computed(() => Object.keys(labels).filter(key => work.value[key] && key !== 'tasks'))
// Only categories with work are listed; the rest are summarised in one line so the page stays short.
const active = computed(() => groups.value.filter(key => count(key)))
const idleNote = computed(() => {
  const idle = groups.value.filter(key => !count(key))
  if (!idle.length || !active.value.length) return ''
  return idle.length === 1 ? `${labels[idle[0]]}当前没有待办` : `${labels[idle[0]]} 等 ${idle.length} 类当前没有待办`
})
const metrics = computed(() => [
  ...(work.value.tasks || work.value.overdue_purchases || work.value.production_tasks
    // 逾期任务含我负责确认的任务（服务端按任务去重给出 overdue_total），与下方「今天要处理的」同一口径。
    ? [{ label: work.value.overdue_purchases ? '任务 / 到货逾期' : '任务逾期', value: (work.value.tasks?.overdue_total ?? work.value.tasks?.overdue_count ?? 0) + count('overdue_purchases') + (work.value.production_tasks?.overdue_count || 0), note: work.value.production_tasks ? '本人及生产任务分类计数；兼岗任务可能重叠' : work.value.overdue_purchases ? '我的逾期任务与采购到货逾期' : work.value.supervised_tasks ? '我的任务与我负责确认的任务 · 已超过计划完成日期' : '我的任务 · 已超过计划完成日期', tone: 'danger' }] : []),
  ...(work.value.tasks ? [{ label: '我的任务今日截止', value: work.value.tasks.today_count || 0, note: '任务计划完成日期，不含款项到期', tone: 'primary' }] : []),
  ...(work.value.receipts && can(['admin', 'warehouse']) ? [{ label: '待收货采购', value: count('receipts'), note: '已批准，等待到货入库', tone: 'primary' }] : []),
  ...(work.value.approvals || work.value.pm_monthly_statements || work.value.pm_reconciliations || work.value.pm_logistics || work.value.boss_approvals || work.value.prepayments || work.value.hr_approvals || work.value.expense_claims || work.value.finance_logistics ? [{ label: '等待我审批', value: count('approvals') + count('pm_monthly_statements') + count('pm_reconciliations') + count('pm_logistics') + count('boss_approvals') + count('prepayments') + count('hr_approvals') + count('expense_claims') + count('finance_logistics'), note: [work.value.approvals ? '采购审批' : '', work.value.pm_monthly_statements || work.value.pm_reconciliations ? '供应商对账复核' : '', work.value.pm_logistics ? '快递物流复核' : '', work.value.finance_logistics ? '快递物流付款' : '', work.value.boss_approvals ? '总经理审批' : '', work.value.prepayments ? '预付款核准' : '', work.value.expense_claims ? '报销审批/核付' : '', work.value.hr_approvals ? '人力行政审批' : ''].filter(Boolean).join(' + '), tone: 'warning' }] : []),
])
function collection(key: string) {
  if (key === 'hr_attendance_pending') return { path: '/hr', query: { section: 'attendance' } }
  if (key === 'hr_payroll_tasks') return { path: '/hr', query: { section: 'payroll' } }
  if (key === 'hr_lifecycle') return can(['admin']) ? { path: '/settings', query: { section: 'users' } } : { path: '/hr', query: { section: 'payroll' } }
  if (key === 'hr_approvals') return { path: '/hr', query: { section: 'legacy' } }
  if (key === 'expense_claims') return can(['admin', 'general_manager', 'manager', 'finance']) ? { path: '/finance', query: { section: 'expenses' } } : { path: '/hr', query: { section: 'claims' } }
  if (key === 'kitting_projects') return { path: '/bom' }
  if (key === 'expiring_warranties') return { path: '/projects', query: { section: 'equipment' } }
  if (key === 'low_stock') return { path: '/inventory', query: { section: 'low-stock' } }
  if (key === 'bank_records') return { path: '/finance', query: { section: 'bank', project: 'all' } }
  if (key === 'inbox_files') return { path: '/inbox' }
  if (key === 'partner_bank_changes') return { path: '/masterdata', query: { section: 'partners' } }
  if (key === 'boss_approvals') return { path: '/finance', query: { section: 'approvals' } }
  if (key === 'acceptance_bills') return { path: '/finance', query: { section: 'bills', project: 'all' } }
  if (key === 'pm_monthly_statements') return { path: '/purchases', query: { section: 'monthly' } }
  if (key === 'pm_reconciliations') return { path: '/purchases', query: { section: 'reconciliations', project: 'all' } }
  if (key === 'pm_logistics') return { path: '/purchases', query: { section: 'logistics' } }
  if (key === 'finance_logistics') return { path: '/finance', query: { section: 'logistics' } }
  if (['prepayments', 'reconciliations'].includes(key)) return { path: '/finance', query: { section: 'reconciliations', project: 'all' } }
  if (key === 'settlements') return { path: '/finance', query: { section: 'entries', project: 'all' } }
  // 销售列表会沿用本人上次的搜索词，工作台进来必须看到完整清单，所以显式清空。
  if (['sales', 'quoted_sales', 'sale_receivables'].includes(key)) return { path: '/sales', query: { search: '' } }
  if (key === 'handover_projects') return { path: '/projects' }
  // 任务有自己的完整清单：以前这里只能落到项目列表，看自己的活还要逐个项目点进去。
  if (key === 'supervised_tasks') return { path: '/projects', query: { section: 'tasks', supervisor: String(user.value?.id) } }
  // 生产与售后派工按参与项目的装配、调试、安装、售后任务计数（不只本人的），清单要同一口径：不勾「只看我的」并按这几类筛选。
  if (key === 'production_tasks') return { path: '/projects', query: { section: 'tasks', mine: '0', kinds: productionTaskKinds.join(',') } }
  if (key === 'tasks') return { path: '/projects', query: { section: 'tasks' } }
  return { path: '/purchases' }
}
function target(key: string, row: Row) {
  if (key === 'hr_attendance_pending') return { path: '/hr', query: { section: 'attendance' } }
  if (key === 'hr_payroll_tasks') return { path: '/hr', query: { section: 'payroll' } }
  if (key === 'hr_lifecycle') return can(['admin']) ? { path: '/settings', query: { section: 'users' } } : { path: '/hr', query: { section: 'payroll' } }
  if (key === 'hr_approvals') return { path: '/hr', query: { section: 'legacy' } }
  if (key === 'expense_claims') return can(['admin', 'general_manager', 'manager', 'finance']) ? { path: '/finance', query: { section: 'expenses' } } : { path: '/hr', query: { section: 'claims' } }
  if (key === 'kitting_projects') return { path: '/bom', query: { project: String(row.project), view: 'purchase' } }
  if (key === 'expiring_warranties') return { path: '/projects', query: { section: 'equipment' } }
  if (key === 'low_stock') return { path: '/inventory', query: { section: 'low-stock' } }
  if (key === 'inbox_files') return { path: '/inbox', query: { file: String(row.id) } }
  if (['partner_bank_changes', 'boss_approvals'].includes(key)) return collection(key)
  if (key === 'bank_records') return { path: '/finance', query: { section: 'bank', project: 'all', resource: 'bank-records', focus: row.id } }
  if (key === 'acceptance_bills') return { path: '/finance', query: { section: 'bills', project: 'all', resource: 'acceptance-bills', focus: row.id } }
  if (key === 'pm_monthly_statements') return { path: '/purchases', query: { section: 'monthly', supplier: String(row.supplier), month: String(row.month), ...(row.kind ? { kind: String(row.kind) } : {}) } }
  if (key === 'pm_reconciliations') return { path: '/purchases', query: { section: 'reconciliations', project: 'all', resource: 'reconciliations', focus: row.id } }
  if (key === 'pm_logistics') return { path: '/purchases', query: { section: 'logistics' } }
  if (key === 'finance_logistics') return { path: '/finance', query: { section: 'logistics' } }
  if (['prepayments', 'reconciliations'].includes(key)) return { path: '/finance', query: { section: 'reconciliations', project: 'all', resource: 'reconciliations', focus: row.id } }
  if (['sales', 'quoted_sales'].includes(key)) return { path: '/sales', query: { search: row.code } }
  // 销售经理看本人合同的逾期应收：落到该销售单，从「交付与回款」查看；收款由财务登记。
  if (key === 'sale_receivables') return { path: '/sales', query: { search: row.sale_code || '' } }
  if (key === 'handover_projects') return { path: `/projects/${row.project}` }
  // 缺料项目直接打开该项目 BOM 的采购缺料视图（默认只看缺料），勾选后「从 BOM 多选下单」。
  if (key === 'shortage_projects') return { path: '/bom', query: { project: String(row.project), view: 'purchase' } }
  // 旧版待处理在项目 BOM 页上方列出，处理入口也在那里。
  if (key === 'obsolete_parts') return { path: '/bom', query: { project: String(row.project) } }
  // 重签合同直接打开合同预览，页面上方列出自上次归档以来的变化。
  if (key === 'contract_updates') return { path: `/purchases/${row.id}/contract` }
  const resource = ['tasks', 'production_tasks', 'supervised_tasks'].includes(key) ? 'tasks' : key === 'settlements' ? 'entries' : 'purchases'
  if (!row.project) return { ...collection(key), query: { ...collection(key).query, resource, focus: row.id } }
  return { path: `/projects/${row.project}`, query: { tab: resource === 'tasks' ? 'tasks' : resource === 'entries' ? 'finance' : 'purchases', resource, focus: row.id } }
}
function due(key: string, row: Row): string {
  if (key === 'acceptance_bills') return String(row.maturity_date || '')
  if (!['sales', 'tasks', 'production_tasks', 'supervised_tasks', 'receipts', 'overdue_purchases', 'settlements', 'sale_receivables', 'handover_projects', 'shortage_projects'].includes(key)) return ''
  if (['settlements', 'sale_receivables'].includes(key) && Number(row.balance) < 0) return ''
  // 交付逾期只统计执行中/交付中项目：已验收、已结项、已取消项目的销售单不再按交期标逾期。
  if (key === 'sales' && row.project_status && !['active', 'delivering'].includes(String(row.project_status))) return ''
  return row.next_delivery_date || row.due_date || ''
}
function urgency(key: string, row: Row) {
  if (key === 'approvals' && row.reversal_request) return { text: '待反审', tone: 'warning', rank: 1 }
  if (key === 'approvals' && row.change_request) return { text: '修改申请待处理', tone: 'warning', rank: 2 }
  // 审批人退回或反审的本人采购：排进今天要处理的，免得混在草稿里没人发现。
  if (key === 'drafts' && row.returned_action) return { text: row.returned_action === '反审' ? '已反审' : '已退回', tone: 'danger', rank: 1 }
  const date = due(key, row)
  if (key === 'overdue_purchases' || (date && date < day.value)) return { text: '已逾期', tone: 'danger', rank: 0 }
  if (date === day.value) return { text: '今日到期', tone: 'warning', rank: 1 }
  if (['approvals', 'boss_approvals', 'prepayments', 'hr_approvals', 'hr_payroll_tasks', 'expense_claims'].includes(key)) return { text: key === 'hr_payroll_tasks' || key === 'expense_claims' ? String(row.status_label || '待处理') : '待审批', tone: 'warning', rank: 2 }
  if (['pm_monthly_statements', 'pm_reconciliations', 'pm_logistics'].includes(key)) return { text: '待复核', tone: 'warning', rank: 2 }
  if (key === 'finance_logistics') return { text: '待付款', tone: 'warning', rank: 2 }
  if (key === 'kitting_projects') return { text: Number(row.mismatch_lines) > 0 ? '交期冲突' : `齐套 ${row.kitting_pct}%`, tone: Number(row.mismatch_lines) > 0 ? 'danger' : 'warning', rank: Number(row.mismatch_lines) > 0 ? 1 : 3 }
  if (key === 'hr_attendance_pending') return { text: Number(row.pending_count) > 0 ? '待核销差异' : '待锁账', tone: 'warning', rank: 2 }
  if (key === 'partner_bank_changes') return { text: '待核实', tone: 'warning', rank: 2 }
  if (key === 'inbox_files') return row.status === 'rejected' ? { text: '整份未处理', tone: 'danger', rank: 2 } : { text: row.waiting ? `${row.waiting} 行待处理` : '待处理', tone: 'warning', rank: 3 }
  if (key === 'handover_projects') return { text: '待启动', tone: 'warning', rank: 2 }
  if (key === 'approved_purchases') return { text: '待下单', tone: 'warning', rank: 3 }
  if (key === 'shortage_projects') return { text: '缺料', tone: 'warning', rank: 3 }
  if (key === 'low_stock') return { text: '低库存', tone: 'warning', rank: 3 }
  if (key === 'expiring_warranties') return { text: Number(row.days_left) <= 30 ? '30天内过保' : '60天内过保', tone: Number(row.days_left) <= 30 ? 'danger' : 'warning', rank: Number(row.days_left) <= 30 ? 2 : 3 }
  if (key === 'hr_lifecycle') return { text: Number(row.days_left) < 0 ? '已到期' : `${row.days_left}天后到期`, tone: Number(row.days_left) <= 7 ? 'danger' : 'warning', rank: Number(row.days_left) <= 7 ? 2 : 3 }
  if (key === 'revision_reviews') return { text: '待确认新图', tone: 'warning', rank: 2 }
  if (key === 'contract_updates') return { text: '待重签合同', tone: 'warning', rank: 3 }
  if (key === 'obsolete_parts') return { text: '旧版待处理', tone: 'warning', rank: 3 }
  if (key === 'quoted_sales') return { text: '待签约', tone: 'warning', rank: 3 }
  if (key === 'bank_records' && row.needs_review) return { text: '待核实户名', tone: 'warning', rank: 3 }
  return { text: '', tone: '', rank: 4 }
}
// 同一任务、销售单或款项可能同时出现在多个分类里（如我的销售与已报价、到期收付与合同逾期应收），只列最紧急的一次。
function identity(key: string, row: Row) {
  if (['tasks', 'production_tasks', 'supervised_tasks'].includes(key)) return `task:${row.id}`
  if (['sales', 'quoted_sales'].includes(key)) return `sale:${row.id}`
  if (['settlements', 'sale_receivables'].includes(key)) return `entry:${row.id}`
  return `${key}:${row.id}`
}
const priority = computed(() => Object.entries(work.value).flatMap(([key, bucket]) => (bucket.results || []).map(row => ({ key, row, ...urgency(key, row) })))
  .filter(item => item.rank < 4 && item.key !== 'receipts')
  .sort((a, b) => a.rank - b.rank || due(a.key, a.row).localeCompare(due(b.key, b.row)))
  .filter((item, index, all) => all.findIndex(other => identity(other.key, other.row) === identity(item.key, item.row)) === index)
  .slice(0, 7))
// 已排进「今天要处理的」的任务不再重复列出；这里只列接下来要做的。
const ongoing = computed(() => (work.value.tasks?.results || []).filter(task => !priority.value.some(item => identity(item.key, item.row) === `task:${task.id}`)))
// 进入工作台却没有任何待办（多见于新安装）时，岗位指引放到最前面，告诉人从哪里开始。
const idle = computed(() => initialized.value && !priority.value.length && !active.value.length && !ongoing.value.length)
const emptyTaskNote = computed(() => can(['mechanical_engineer', 'electrical_engineer', 'member', 'production_manager'])
  ? '目前没有分配给你的未完成任务。可查看参与项目；如需派工，请联系项目经理。'
  : '目前没有分配给你的未完成任务。可从下方岗位指引继续处理日常工作。')
const taskAction = (task: Row) => task.started_date ? '继续处理' : '查看任务'
function title(key: string, row: Row) {
  if (key === 'hr_attendance_pending') return `${row.month} 企业微信月度考勤`
  if (key === 'hr_payroll_tasks') return `${row.month} ${row.run_type_label || '月度工资表'} · ${row.status_label}`
  if (key === 'hr_lifecycle') return `${row.name} · ${row.kind_label}`
  if (key === 'hr_approvals') return `${row.code} · ${row.applicant_name} · ${row.category_label}${row.leave_type_label ? `（${row.leave_type_label}）` : ''}`
  if (key === 'expense_claims') return `${row.code} · ${row.applicant_name} · ${row.title}`
  if (key === 'low_stock') return `${row.item_code} · ${row.item_name}`
  if (key === 'pm_monthly_statements') return `${row.supplier_name} · ${row.month}（${row.kind_label}）`
  if (key === 'pm_reconciliations') return `${row.code} · ${row.entry_title || '供应商对账'}`
  if (['pm_logistics', 'finance_logistics'].includes(key)) return `${row.carrier} · ${row.description}`
  if (key === 'partner_bank_changes') return row.partner_name
  if (key === 'acceptance_bills') return row.counterparty || row.bill_no || '承兑汇票'
  return key === 'bank_records' ? row.counterparty || '待核实户名' : row.title || row.code || row.reference || '待处理事项'
}

function amount(key: string, row: Row) {
  if (key === 'low_stock') return `在库 ${quantityText(row.on_hand)} / 安全库存 ${quantityText(row.safety_stock)}（缺口 ${quantityText(row.deficit)} ${row.unit || ''}）`
  if (key === 'pm_monthly_statements') return `期末应付 ¥ ${money(row.closing)} · ${row.submitted_by || '采购'}提交`
  if (key === 'pm_reconciliations') return `核定 ¥ ${money(row.approved_amount)} · ${row.created_by_name || '采购'}发起`
  if (key === 'pm_logistics') return `¥ ${money(row.amount)} · ${row.scope_label} · ${row.created_by_name || '采购'}登记`
  if (key === 'finance_logistics') return `¥ ${money(row.amount)} · ${row.scope_label} · ${row.billing_month}`
  if (key === 'boss_approvals') return `${row.amount ? `¥ ${money(row.amount)} · ` : ''}${row.kind_label}${row.payee ? ` · ${row.payee}` : ''}`
  if (key === 'partner_bank_changes') return `新账号 ${row.new_bank_name} ${row.new_bank_account || '（清空）'} · ${row.requested_by}登记`
  if (key === 'inbox_files') return row.message || `已入账 ${row.posted} 行，待确认 ${row.ready} 行，待处理 ${row.waiting} 行`
  if (key === 'expiring_warranties') return `质保截止 ${row.due_date}（剩 ${row.days_left} 天）`
  if (key === 'hr_lifecycle') return `${row.department ? `${row.department} · ` : ''}到期日 ${row.due_date}`
  if (key === 'expense_claims') return `¥ ${money(row.amount)} · ${row.project_name || '公司日常费用'}`
  if (key === 'kitting_projects') return `齐套 ${row.kitting_pct}%（${row.ready_lines}/${row.total_lines} 行）${Number(row.mismatch_lines) > 0 ? ` · 交期冲突 ${row.mismatch_lines} 行` : ''}${Number(row.quarantine_lines) > 0 ? ` · 待检 ${row.quarantine_lines} 行` : ''}`
  if (key === 'hr_attendance_pending') return `共 ${row.record_count} 人 · 待核销 ${row.pending_count} 条`
  if (key === 'hr_payroll_tasks') return `共 ${row.employee_count} 人`
  if (key === 'hr_approvals') return [row.category === 'overtime' ? `${row.effective_hours} 小时` : `${row.effective_days} 天`, `${row.start_date} 至 ${row.effective_end_date}`, row.destination || ''].filter(Boolean).join(' · ')
  if (key === 'approvals' && row.reversal_request) return `${row.reversal_request.requested_by}申请${row.reversal_request.kind === 'order' ? '整单反审' : '冲回入库'}：${row.reversal_request.reason}`
  if (key === 'approvals' && row.change_request) return '先处理修改申请，再继续采购审批'
  if (key === 'bank_records') return `${Number(row.amount) >= 0 ? '收入' : '支出'} · 待匹配 ${money(String(row.remaining_amount).replace(/^-/, ''), { currency: true })}`
  if (key === 'acceptance_bills') return `${row.bill_type_label || '承兑'} · ${row.direction === 'in' ? '收票' : '付票'} · 待核销 ${money(row.remaining_amount, { currency: true })}`
  if (['settlements', 'sale_receivables'].includes(key) && row.balance != null) {
    const abs = (value: unknown) => money(String(value).replace(/^-/, ''), { currency: true })
    if (Number(row.balance) < 0) return `待退款 ${abs(row.balance)}`
    // 优先显示当前到期金额，余额同时可见；分期未到期的部分不应被当作已到期待办。
    if (row.due_amount != null && Number(row.due_amount) > 0) return `${row.kind === 'receivable' ? '到期待收' : '到期待付'} ${abs(row.due_amount)} · 余额 ${abs(row.balance)}`
    return `${row.kind === 'receivable' ? '待收' : '待付'}余额 ${abs(row.balance)}`
  }
  if (key === 'handover_projects' && row.missing?.length) return `缺${row.missing.join('、')}`
  if (key === 'shortage_projects') return `缺料 ${row.shortage_lines} 行`
  if (key === 'drafts' && row.returned_note) return row.returned_note
  if (key === 'obsolete_parts') return [Number(row.pending_stock) > 0 ? `在库 ${quantityText(row.pending_stock)}` : '', Number(row.pending_issued) > 0 ? `已装机 ${quantityText(row.pending_issued)}` : '', row.items].filter(Boolean).join(' · ')
  return ''
}
function context(key: string, row: Row) {
  const party = key === 'sale_receivables' ? [row.partner_name, row.project_name].filter(Boolean).join(' · ') : ['handover_projects', 'kitting_projects', 'shortage_projects', 'low_stock', 'obsolete_parts', 'hr_approvals', 'hr_attendance_pending', 'hr_payroll_tasks', 'hr_lifecycle', 'expense_claims', 'pm_monthly_statements', 'pm_logistics', 'finance_logistics'].includes(key) ? (key === 'hr_approvals' ? row.project_name || '' : '') : row.project_name || row.supplier_name || row.customer_name || '—'
  return [party, amount(key, row)].filter(Boolean).join(' · ')
}
// 待办直接办理：审批、提交、完成任务在工作台弹出与列表页同一个操作对话框，不用先跳到模块里再找到这一行。
// 打开前按 ID 重新读取完整记录并用模块自己的动作规则复核；当前不能办理（状态已变、无权限）就跳到原页面。
const quickActions: Record<string, { resource: string; action: string; label: string }> = {
  approvals: { resource: 'purchases', action: '批准采购', label: '批准' },
  pm_reconciliations: { resource: 'reconciliations', action: '采购经理复核通过', label: '复核通过' },
  drafts: { resource: 'purchases', action: '提交采购', label: '提交' },
  tasks: { resource: 'tasks', action: '完成任务', label: '完成' },
  production_tasks: { resource: 'tasks', action: '完成任务', label: '完成' },
  supervised_tasks: { resource: 'tasks', action: '完成任务', label: '完成' },
}
const router = useRouter()
const command = ref<Command | null>(null)
const opening = ref('')
function quick(key: string, row: Row) {
  const config = quickActions[key]
  if (!config) return null
  // 带修改申请的采购先处理申请，草稿只有被退回且说明了原因时也照常可提交；系统同步的验收节点不能直接完成。
  if (key === 'approvals' && row.reversal_request) return { resource: 'purchases', action: '处理反审申请', label: '处理反审' }
  if (key === 'approvals' && row.change_request) return null
  if (config.resource === 'tasks' && (row.kind === 'acceptance' || row.system_managed || (row.status && row.status !== 'open'))) return null
  return config
}
async function runQuick(key: string, row: Row) {
  const config = quick(key, row)
  if (!config || opening.value) return
  opening.value = `${key}:${row.id}`
  try {
    const record = await read(`/business/${config.resource}/${row.id}/`)
    if (!actionNames(config.resource, record).includes(config.action)) {
      ElMessage.info('该事项状态已变化，已打开原页面处理。')
      await router.push(target(key, row))
      return
    }
    command.value = await actionCommand(config.resource, record, config.action)
  } catch (e) { ElMessage.error(message(e)) }
  finally { opening.value = '' }
}
const pushingWecom = ref(false)
const wecomEnabled = ref(false)
async function pushWecomReminders() {
  if (pushingWecom.value) return
  pushingWecom.value = true
  try {
    const res = await write('/business/workbench/push-reminders/', {}, requestKey())
    if (!res.enabled) {
      ElMessage.warning('企业微信集成未启用，请管理员先在「设置 → 公司资料」完成配置。')
    } else if (res.sent_cards > 0) {
      ElMessage.success(`已向企业微信推送 ${res.sent_cards} 类预警卡片（触达 ${res.total_recipients} 人次）。`)
    } else {
      ElMessage.info('当前没有需要推送的逾期/临期预警，或责任人尚未绑定企业微信账号。')
    }
  } catch (e) {
    ElMessage.error(message(e))
  } finally {
    pushingWecom.value = false
  }
}
async function load() {
  const current = ++generation
  loading.value = true; error.value = ''
  try {
    const result = await read('/business/workbench/', { page_size: 7 })
    if (current !== generation) return
    work.value = result; day.value = today(); initialized.value = true
    updated.value = new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
    if (can(['admin', 'finance', 'general_manager', 'manager'])) {
      read('/auth/wecom/config/').then(cfg => { if (current === generation) wecomEnabled.value = Boolean(cfg?.enabled) }).catch(() => {})
    }
    read('/core/comments/mentions/').then(res => {
      if (current === generation) mentions.value = Array.isArray(res?.results) ? res.results : []
    }).catch(() => {})
    read('/business/workbench/exceptions/').then(res => {
      if (current === generation && res && typeof res.total_count === 'number') exceptions.value = res as ExceptionRadarData
    }).catch(() => {})
  } catch (e) { if (current === generation) error.value = message(e) }
  finally { if (current === generation) loading.value = false }
}
// 只刷新当前账号能审批的采购，不覆盖正在处理的单据或较晚发起的全页刷新。
let refreshingApprovals = false
let approvalTimer: ReturnType<typeof setInterval> | undefined
async function refreshApprovals() {
  if (!work.value.approvals || document.hidden || loading.value || refreshingApprovals || opening.value || command.value) return
  const current = generation
  refreshingApprovals = true
  try {
    const result = await read('/business/workbench/', { bucket: 'approvals', page_size: 7 })
    if (generation !== current || command.value || opening.value) return
    if (result.approvals) work.value.approvals = result.approvals
    else delete work.value.approvals
  } catch { /* 后台刷新失败时保留已加载的数据，手动刷新仍显示错误。 */ }
  finally { refreshingApprovals = false }
}
onMounted(() => {
  void load()
  window.addEventListener('focus', refreshApprovals)
  approvalTimer = setInterval(refreshApprovals, 60000)
})
onBeforeUnmount(() => {
  generation++
  window.removeEventListener('focus', refreshApprovals)
  clearInterval(approvalTimer)
})
</script>
<template>
  <div class="workbench-page">
    <header class="page-heading"><div><p class="eyebrow">今日协作 / {{ day }}</p><h1>工作台</h1><p class="muted">{{ user?.display_name }}，先处理紧急事项，再推进今天的工作。</p></div><div class="work-refresh"><span v-if="updated" role="status">{{ updated }} 更新</span><el-button v-if="wecomEnabled && can(['admin', 'finance', 'general_manager', 'manager'])" plain :loading="pushingWecom" @click="pushWecomReminders">推送企微预警</el-button><el-button :loading="loading" @click="load">刷新</el-button></div></header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <div v-if="!initialized && loading" class="panel" role="status" aria-label="正在加载工作台"><el-skeleton :rows="8" animated /></div>
    <RoleTaskGuide v-if="idle" />
    <nav v-if="can(['admin', 'warehouse'])" class="panel warehouse-shortcuts" aria-label="日常库存入口"><span class="shortcut-label">日常库存</span><router-link to="/inventory?section=receipts&project=all"><el-icon aria-hidden="true"><Box /></el-icon>采购收货</router-link><router-link to="/inventory?section=stocks&intent=issue"><el-icon aria-hidden="true"><Upload /></el-icon>项目领料</router-link><router-link to="/inventory?section=moves&intent=return&project=all"><el-icon aria-hidden="true"><Download /></el-icon>项目退料</router-link><router-link to="/inventory?section=stocks&issue=bom&project=all"><el-icon aria-hidden="true"><List /></el-icon>按 BOM 领料</router-link></nav>
    <template v-if="initialized">
      <section v-if="metrics.length" class="work-overview" aria-label="待办概览"><div v-for="metric in metrics" :key="metric.label" class="work-metric" :class="metric.value ? `tone-${metric.tone}` : ''"><span>{{ metric.label }}</span><strong>{{ metric.value }}</strong><small>{{ metric.note }}</small></div></section>
      <el-alert v-if="work.approvals?.reversal_count" role="status" type="warning" show-icon :closable="false"
        :title="`待反审 ${work.approvals.reversal_count} 单 · 请到「采购 → 待反审」查看`" />
      <BatchApprovals v-if="can(['general_manager', 'manager', 'purchase_manager', 'finance', 'hr_admin'])" :revision="updated" @changed="load" />
      <AgentSuggestions />
      <AutoRecords />
      <MailInbox v-if="can(['admin', 'general_manager', 'sales_manager', 'purchase_manager', ...BUYER_ROLES])" />
      <ExceptionRadarPanel :data="exceptions" :wecom-enabled="wecomEnabled" />
      <div class="work-main" :class="{ 'no-priority': !priority.length }">
      <section class="panel work-priority" aria-labelledby="priority-heading">
        <header><h2 id="priority-heading">今天要处理的</h2><span class="muted">按逾期、今日到期、待审批排序，最多 7 项</span></header>
        <BusinessTable label="待办事项" v-if="priority.length" :data="priority" :numbered="!narrow" class="priority-table">
          <el-table-column label="事项 / 关联项目" :min-width="narrow ? 150 : 220"><template #default="{ row: item }"><router-link :to="target(item.key, item.row)">{{ title(item.key, item.row) }}</router-link><small class="record-secondary">{{ narrow ? [kindLabel(item.key, item.row), context(item.key, item.row)].filter(Boolean).join(' · ') : context(item.key, item.row) }}</small><small v-if="narrow && due(item.key, item.row)" class="record-secondary">{{ due(item.key, item.row) }}</small></template></el-table-column>
          <el-table-column v-if="!narrow" label="类型" min-width="110"><template #default="{ row: item }">{{ kindLabel(item.key, item.row) }}</template></el-table-column>
          <el-table-column v-if="!narrow" label="截止 / 到期日期" width="135"><template #default="{ row: item }">{{ due(item.key, item.row) || '—' }}</template></el-table-column>
          <el-table-column label="状态" :width="narrow ? 108 : 132"><template #default="{ row: item }"><span class="work-status" :class="`tone-${item.tone}`">{{ item.text }}</span></template></el-table-column>
          <el-table-column label="操作" :width="narrow ? 96 : 144" fixed="right"><template #default="{ row: item }"><span class="work-actions"><el-button v-if="quick(item.key, item.row)" size="small" type="primary" plain :loading="opening === `${item.key}:${item.row.id}`" :aria-label="`${quick(item.key, item.row)!.label}${title(item.key, item.row)}`" @click="runQuick(item.key, item.row)">{{ quick(item.key, item.row)!.label }}</el-button><router-link :to="target(item.key, item.row)" :aria-label="`处理${title(item.key, item.row)}`">{{ quick(item.key, item.row) ? '详情' : '处理' }}</router-link></span></template></el-table-column>
        </BusinessTable>
        <p v-else class="priority-empty muted">今天没有需要优先处理的事项</p>
      </section>
      <ApprovalProgress :revision="updated" />
      <section v-if="work.tasks" class="panel work-ongoing" aria-labelledby="ongoing-heading">
        <header><h2 id="ongoing-heading">接下来的任务</h2><router-link :to="collection('tasks')">查看我的全部任务（{{ count('tasks') }}）</router-link></header>
        <ul v-if="ongoing.length"><li v-for="task in ongoing" :key="task.id"><div><strong>{{ title('tasks', task) }}</strong><span>{{ task.project_name || '关联项目' }}</span><span>计划完成日期：{{ task.due_date || '未设置' }}</span></div><span class="work-actions"><el-button v-if="quick('tasks', task)" size="small" type="primary" plain :loading="opening === `tasks:${task.id}`" :aria-label="`完成${title('tasks', task)}`" @click="runQuick('tasks', task)">完成</el-button><router-link :to="target('tasks', task)" :aria-label="`${taskAction(task)}${title('tasks', task)}`">{{ taskAction(task) }} →</router-link></span></li></ul>
        <p v-else-if="count('tasks')" class="muted">紧急的任务已列在上方「今天要处理的」。</p>
        <p v-else class="muted">{{ emptyTaskNote }}</p>
      </section>
      </div>
      <!-- 没有任何其他待办时整块不显示，不留一个只写「当前没有其他待办」的空面板。 -->
      <section v-if="mentions.length" class="panel work-mentions" aria-labelledby="mentions-heading">
        <header><h2 id="mentions-heading">评论中提到我</h2><span class="muted">最近 30 天单据评论里 @ 你的记录</span></header>
        <ul>
          <li v-for="item in mentions" :key="item.id">
            <div>
              <strong>{{ item.author_name }}</strong>
              <router-link v-if="item.path" :to="{ path: item.path, query: { tab: 'comments' } }">{{ item.code || item.resource }}</router-link>
              <span v-else>{{ item.code || item.resource }}</span>
              <time>{{ dateTimeText(item.created_at) }}</time>
            </div>
            <p>{{ item.body }}</p>
          </li>
        </ul>
      </section>
      <section v-if="active.length" class="panel work-categories" aria-labelledby="categories-heading">
        <header><h2 id="categories-heading">其他待办</h2><span class="muted">点击进入对应的完整列表</span></header>
        <router-link v-for="key in active" :key="key" :to="collection(key)" class="work-category" :aria-label="`查看全部${labels[key]}`"><el-icon aria-hidden="true"><component :is="icons[key as keyof typeof icons]" /></el-icon><span><strong>{{ labels[key] }}</strong><small>{{ notes[key] }}</small></span><b>{{ count(key) }}</b><el-icon aria-hidden="true"><ArrowRight /></el-icon></router-link>
        <p v-if="idleNote" class="muted work-idle">{{ idleNote }}</p>
      </section>
    </template>
    <ActionDialog :command="command" @replace="command = $event" @close="command = null" @saved="load" />
    <TaskNotices v-if="operations()" />
    <RoleTaskGuide v-if="!idle" />
  </div>
</template>
<style scoped>
.work-actions { display: inline-flex; align-items: center; gap: 8px; white-space: nowrap; }
.work-actions .el-button { margin: 0; }
@media (max-width: 600px) {
  .priority-table .work-actions { flex-direction: column; align-items: flex-start; gap: 4px; }
}
.work-refresh { display: flex; align-items: center; gap: 14px; color: var(--ink-4); font-size: 12px; }
.work-main { display: flex; flex-direction: column; }
.no-priority .work-ongoing { order: -1; }
.priority-empty { padding: 16px 20px; margin: 0; font-size: 14px; }
.warehouse-shortcuts { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 12px 20px; }
.shortcut-label { color: var(--ink-4); font-size: 13px; margin-right: 4px; }
.warehouse-shortcuts a { display: inline-flex; align-items: center; gap: 6px; min-height: 34px; padding: 0 14px; border: 1px solid var(--brand-line); border-radius: var(--r-ctl); background: var(--brand-wash-2); color: var(--brand-ink); font-size: 14px; font-weight: 500; }
.warehouse-shortcuts a:hover { background: var(--brand-wash); border-color: var(--brand-soft); }
.work-ongoing header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
.work-ongoing h2 { font-size: 18px; margin: 0; }
.work-ongoing ul { list-style: none; padding: 0; margin-bottom: 0; }
.work-ongoing li { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 9px 0; border-bottom: 1px solid var(--surface-border); }
.work-ongoing li:last-child { border-bottom: 0; }
.work-ongoing li div { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 16px; }
.work-ongoing li span { color: var(--ink-4); font-size: 13px; }
.work-overview { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 16px; margin-bottom: 20px; }
.work-metric { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; padding: 16px 20px; background: var(--panel); border: 1px solid var(--surface-border); border-radius: 8px; color: var(--ink-2); }
.work-metric strong { font-size: 32px; line-height: 1.2; font-variant-numeric: tabular-nums; }
.work-metric small { color: var(--ink-4); font-size: 12px; line-height: 1.5; }
.workbench-page :is(button, a):focus-visible { outline: 3px solid var(--brand-ink); outline-offset: 3px; }
.work-priority, .work-categories, .work-mentions { padding: 0; overflow: hidden; }
.priority-table { border-radius: 0; }
.work-priority > header, .work-categories > header, .work-mentions > header { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 16px 20px; border-bottom: 1px solid var(--line); }
.work-priority h2, .work-categories h2, .work-mentions h2 { margin: 0; font-size: 18px; }
.work-priority > header > span, .work-categories > header > span, .work-mentions > header > span { font-size: 12px; }
.work-mentions ul { list-style: none; margin: 0; padding: 0; }
.work-mentions li { padding: 12px 20px; border-top: 1px solid var(--line-3); }
.work-mentions li:first-child { border-top: 0; }
.work-mentions li > div { display: flex; flex-wrap: wrap; align-items: baseline; gap: 8px 12px; font-size: 13px; }
.work-mentions time { color: var(--ink-5); font-size: 12px; }
.work-mentions p { margin: 6px 0 0; color: var(--ink-2); font-size: 14px; line-height: 1.5; }
.work-status { display: inline-flex; flex-shrink: 0; padding: 4px 8px; border-radius: 5px; font-size: 12px; font-weight: 500; white-space: nowrap; }
.tone-danger { color: var(--risk); }
.tone-warning { color: var(--warn); }
.tone-primary { color: var(--brand-ink); }
.work-status.tone-danger { background: var(--risk-wash); color: var(--risk); }
.work-status.tone-warning { background: var(--warn-wash); color: var(--warn); }
.work-category { display: flex; align-items: center; gap: 12px; padding: 12px 20px; border-top: 1px solid var(--line-3); color: var(--ink); }
.work-category:first-of-type { border-top: 0; }
.work-category:hover { background: var(--brand-wash-2); }
.work-category > span { min-width: 0; flex: 1; }
.work-category strong { display: block; font-size: 14px; font-weight: 500; }
.work-category small { display: block; margin-top: 4px; color: var(--ink-4); font-size: 12px; line-height: 1.4; }
.work-category b { color: var(--brand); font-size: 18px; font-variant-numeric: tabular-nums; }
.work-category > .el-icon { color: var(--brand); }
.work-idle { padding: 12px 20px; margin: 0; font-size: 12px; }
@media (max-width: 900px) { .work-overview { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 640px) {
  .work-overview { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  .work-metric { padding: 16px; }
  .work-metric strong { font-size: 28px; }
  .work-priority > header, .work-categories > header { align-items: flex-start; flex-direction: column; gap: 8px; padding: 16px; }
  .work-category { padding: 14px 16px; }
  .work-refresh { flex-wrap: wrap; gap: 8px; }
}
/* 手机端：列由模板按窄屏判定渲染（事项 / 状态 / 处理），这里只收紧单元格内边距。 */
@media (max-width: 600px) {
  .work-metric { padding: 12px; gap: 4px; }
  .work-metric > span { font-size: 13px; line-height: 1.35; }
  .work-metric strong { font-size: 24px; }
  .warehouse-shortcuts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px 12px; padding: 8px 16px; }
  .warehouse-shortcuts a { min-height: 40px; justify-content: center; }
  .shortcut-label { grid-column: 1 / -1; }
  .work-priority :deep(.el-table__cell) { padding: 8px 0; }
  .work-priority :deep(.el-table__cell .cell) { padding: 0 6px; }
  .work-priority .work-status { padding: 3px 6px; font-size: 11px; white-space: nowrap; }
  .work-priority :deep(td a) { white-space: nowrap; }
  .work-priority :deep(.record-secondary) { white-space: normal; margin-top: 3px; }
}
</style>
