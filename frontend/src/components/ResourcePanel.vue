<script setup lang="ts">
import BusinessTable from './BusinessTable.vue'
import { taskSyncHint } from '../modules/milestones'
import { computed, inject, nextTick, onBeforeUnmount, ref, toRaw, useId, watch, type Ref } from 'vue'
import { useNarrow } from '../utils/media'
import type { Row, Command } from '../types'
import { all, read, download } from '../api'
import {
  columns,
  endpoint,
  display,
  createLabel,
  createCommand,
  actionNames,
  actionCommand,
  enrichRows,
} from '../business'
import { message } from '../utils/request'
import { money } from '../utils/money'
import { quantityText } from '../utils/quantity'
import { sessionStore } from '../utils/storage'
import { savedTarget, wideCommand } from '../form-experience'
import ActionDialog from './ActionDialog.vue'
import TaskTimeRecords from './TaskTimeRecords.vue'
import ListPagination from './ListPagination.vue'
import TransferTools from './TransferTools.vue'
import BOMPurchasePicker from './BOMPurchasePicker.vue'
import AttachmentDialog from './AttachmentDialog.vue'
import DeliveryPunchDialog from './DeliveryPunchDialog.vue'
import { pageSize as globalPageSize } from '../pagination'
import { Refresh } from '@element-plus/icons-vue'
import { useRoute, useRouter } from 'vue-router'
import { user, operations, hasRoles, customerReader, supplierWriter } from '../session'
import StatusBadge from './StatusBadge.vue'
import RecordContext from './RecordContext.vue'
import RemoteSelect from './RemoteSelect.vue'
import { scopedImportProject } from '../utils/import-context'
import { datedResources, projectTypes, extraFilters, filterQuery, isOverdueCell, recordPages, resourceFilters, searchableResources, sidePanelResources, sortableColumns } from '../resource-ui'
import { preference, preferencesReady, setPreference } from '../preferences'
import { overlayOpen, typing } from '../shortcuts'
import { ElMessage, ElMessageBox } from 'element-plus'
import { today } from '../forms'
import {
  actionGroup,
  actionGroups,
  actionHint,
  COLLAPSE_THRESHOLD,
  collapsibleGroupKeys,
  isDangerAction,
  primaryActions,
} from '../row-actions'
import { flowFor } from '../flows'
import { buyer, labels, warehouse } from '../modules/shared'
import { issueSelectable, issueSelectionLimit, slipRoute, stockIssueCommand } from '../modules/inventory'
import { canDeleteRecords, deletionLimit, deletionLabel } from '../modules/deletions'
import { useBatchSelection } from '../utils/batch-selection'
import RecordDeletionDialog from './RecordDeletionDialog.vue'
import { openDocumentPreview } from '../document-preview'
import { batchMode, setBatchMode } from '../batch-mode'
const route = useRoute()
const router = useRouter()
const props = withDefaults(defineProps<{
  resource: string
  title: string
  params?: Row
  projectId?: number
  revision?: number
  allowCreate?: boolean
  // 覆盖内置的空状态说明；页面在别处提供了入口（如页签内的按钮）时用它给出准确指引。
  emptyHint?: string
  // 不显示「可联系负责此业务的同事处理」（页面已提供其他入口，或联系同事没有意义）。
  hideContactHint?: boolean
}>(), { allowCreate: true })
// 每页条数下限（全局设置更小时按它显示）：项目内任务表至少 50 条，免得六阶段任务翻页。
const pageFloor = computed(() => props.resource === 'tasks' && props.projectId ? 50 : 0)
const pageSize = computed(() => Math.max(globalPageSize.value, pageFloor.value))
// 手机宽度下任务表改成「名称格内带主操作」，不依赖横向滑动。
const mobile = useNarrow()
// 手机宽度的窄屏列表：只留名称、状态和操作，其余信息并入名称格的副行（完整信息在详情里）。
const mobileTasks = computed(() => mobile.value && (sidePanelResources.includes(props.resource) || ['projects', 'moves', 'issue-slips'].includes(props.resource)))
const emit = defineEmits<{ changed: [] }>()
const records = ref<Row[]>([])
const count = ref(0)
const page = ref(1)
const searchKey = () => `resource-search-${user.value?.id}-${props.resource}-${JSON.stringify(props.params || {})}`
const initialSearch = () => props.resource === 'sales' && typeof route.query.search === 'string' ? route.query.search : sessionStore.get(searchKey()) || ''
const search = ref(initialSearch())
const appliedSearch = ref(search.value)
const loading = ref(false)
// 第一次读取返回前，计数、分页与空表提示都还没有意义：显示加载中，不显示「0 / 暂无记录 / 共 0 条」。
const loaded = ref(false)
const error = ref('')
const command = ref<Command | null>(null)
const actionDialog = ref<{ confirmLeave: () => Promise<boolean> }>()
const wide = computed(() => wideCommand(command.value))
const savedRecord = ref<{ title: string; resource: string; id: number; project?: number; timeTask?: number; slip?: boolean } | null>(null)
const timeTask = ref<number | null>(null)
const hasFilter = computed(() => !!(appliedSearch.value || filterValue.value || Object.keys(appliedExtra.value).length))
// 只有默认的「仅看未结」生效、没有别的筛选时，空列表说的是「都结清了」，而不是「筛选太严」。
const onlyUnsettled = computed(() => props.resource === 'entries' && !appliedSearch.value && !filterValue.value && Object.keys(appliedExtra.value).join() === 'unsettled')
const fallbackHint = computed(() => ({
  purchases: '按项目缺料可从 BOM 多选下单；零星物料可新建采购。',
  projects: '已签约销售请从销售单生成项目，避免重复创建。',
  entries: '签约、批准采购会自动产生应收应付；费用通过登记费用添加。',
  stocks: '采购收货后自动增加库存；首次启用可登记期初库存。',
  'issue-slips': '每次领料（单行领料、勾选批量领料、按 BOM 领料）都会生成一张领料单。',
  documents: '上传图纸、合同或业务凭证，便于项目成员协作。',
  tasks: '先新增任务，选择执行人和计划完成日期，任务会出现在执行人的工作台。',
} as Record<string, string>)[props.resource] || (createLabel(props.resource) && props.allowCreate ? '可通过页面上方的新增或导入入口建立记录。' : '当前账号可查看的业务尚无记录。'))
async function leaveCurrent() { return !actionBusy.value && (!actionDialog.value?.confirmLeave || await actionDialog.value.confirmLeave()) }
async function openBom() { if (await leaveCurrent()) { command.value = null; pickingBom.value = true } }
const pickingBom = ref(false)
const moduleFocusedFlow = inject<Ref<boolean>>('moduleFocusedFlow', ref(false))
watch(pickingBom, value => { moduleFocusedFlow.value = value })
onBeforeUnmount(() => { moduleFocusedFlow.value = false })
const bomTrigger = ref<{ $el: HTMLElement }>()
async function closeBom() { pickingBom.value = false; await nextTick(); bomTrigger.value?.$el.focus() }
function savedBom() { void closeBom(); saved() }
const actionBusy = ref(false)
const filterValue = ref('')
const enabledFilter = ref(''), locationFilter = ref(''), brandFilter = ref('')
const dateFrom = ref(''), dateTo = ref('')
const supplierFilter = ref<string | number>()
// 供应商选择框点 × 清空后是空字符串，不能算作生效的筛选。
const supplierActive = computed(() => supplierFilter.value != null && supplierFilter.value !== '')
const notCustomer = (partner: Row) => partner.kind !== 'customer'
watch(supplierFilter, (value, before) => { if (value !== before) searchRecords() })
// 收付款页默认只看未结：财务进来先看到要处理的款项。带搜索词或定位某条记录进来时不加这个限制，免得已结清的找不到；
// 项目内的款项是这个项目的完整台账，条数不多，已付的费用也可能还要取消退款，照旧全部显示。
const unsettledDefault = props.resource === 'entries' && !props.projectId && !route.query.search && !route.query.focus
const appliedExtra = ref<Row>(unsettledDefault ? { unsettled: 'true' } : {})
const unsettled = ref(unsettledDefault)
const extraConfig = computed(() => extraFilters[props.resource] || [])
const filterId = useId()
const filtersOpen = ref(false)
// 窄屏下筛选控件多于 2 个时收起，只留搜索框和「筛选 · N」；N 为已填写的筛选数。
const datedResource = computed(() => datedResources.includes(props.resource))
const filterControls = computed(() => (props.resource === 'users' && filterConfig.value ? 1 : 0) + (['users', 'items', 'partners'].includes(props.resource) ? 1 : 0) + (props.resource === 'stocks' ? 1 : 0) + (['stocks', 'items'].includes(props.resource) ? 1 : 0) + (['purchases', 'entries'].includes(props.resource) ? 1 : 0) + (datedResource.value ? 2 : 0) + extraConfig.value.length)
const collapsible = computed(() => mobile.value && filterControls.value > 2)
const activeFilters = computed(() => [
  props.resource === 'users' && filterValue.value, enabledFilter.value, locationFilter.value, brandFilter.value, unsettled.value, dateFrom.value, dateTo.value, supplierActive.value && props.resource === 'purchases',
  ...Object.values(extraValues.value),
].filter(Boolean).length)
const blankExtra = () => Object.fromEntries(extraConfig.value.map(item => [item.key, '']))
const extraValues = ref<Record<string, string>>(blankExtra())
const directory = ref<Row[]>([])
watch(() => props.resource, async () => {
  if (!extraConfig.value.some(item => item.kind === 'person')) return
  try { directory.value = await all('/auth/directory/') } catch { directory.value = [] }
}, { immediate: true })
const personOptions = (roles: string[] = []) => directory.value.filter(u => !roles.length || hasRoles(u, roles)).map(u => ({ value: u.id, label: String(u.display_name || u.username) }))
const filterConfig = computed(() => {
  const config = resourceFilters[props.resource]
  if (props.resource !== 'partners' || !config) return config
  const options = { ...config.options }
  if (!customerReader()) delete options.customer
  if (!operations() && !supplierWriter()) delete options.supplier
  return { ...config, options }
})
const ordering = ref('')
const filterParams = computed(() => ({
  ...filterQuery(filterConfig.value, filterValue.value),
  ...appliedExtra.value,
  ...(ordering.value ? { ordering: ordering.value } : {}),
}))
// ── 表头排序：只对服务端能排的列开放；同一排序不重复请求。 ──
const sortable = computed(() => new Set(sortableColumns[props.resource] || []))
const table = ref<{ sort: (prop: string, order: string) => void; clearSort: () => void }>()
function sortChange({ prop, order }: { prop: string; order: string | null }) {
  const next = order && prop ? `${order === 'descending' ? '-' : ''}${prop}` : ''
  if (next === ordering.value) return
  ordering.value = next
  page.value = 1
  void load()
}
function syncSortIndicator() {
  const value = ordering.value
  if (!value) table.value?.clearSort()
  else table.value?.sort(value.replace(/^-/, ''), value.startsWith('-') ? 'descending' : 'ascending')
}
// ── 列显示：个人隐藏的列，存服务端，换电脑也一样。首列（名称/编号）不能隐藏。 ──
const columnKey = computed(() => `cols:${props.resource}`)
const hiddenByUser = computed(() => new Set(preference<{ hidden?: string[] }>(columnKey.value, {}).hidden || []))
const configurableColumns = computed(() => (columns[props.resource] || []).filter((col, index) => index > 0 && !secondaryKeys.value.has(col.key) && (!props.projectId || col.key !== 'project_name')))
function toggleColumn(key: string, visible: boolean) {
  const hidden = new Set(hiddenByUser.value)
  if (visible) hidden.delete(key); else hidden.add(key)
  setPreference(columnKey.value, { hidden: [...hidden] })
}
// ── 保存的视图：搜索词、筛选和排序一起存成命名视图，可设一个默认视图。 ──
type SavedView = { name: string; default?: boolean; state: Row }
const viewKey = computed(() => `views:${props.resource}`)
const savedViews = computed(() => preference<SavedView[]>(viewKey.value, []))
const currentView = ref('')
function viewState(): Row {
  return { search: search.value, filter: filterValue.value, enabled: enabledFilter.value, location: locationFilter.value, brand: brandFilter.value, unsettled: unsettled.value, from: dateFrom.value, to: dateTo.value, supplier: supplierActive.value ? supplierFilter.value : null, extra: { ...extraValues.value }, ordering: ordering.value }
}
function applyView(view: SavedView) {
  const state = view.state || {}
  search.value = String(state.search || ''); filterValue.value = String(state.filter || ''); enabledFilter.value = String(state.enabled || '')
  locationFilter.value = String(state.location || ''); brandFilter.value = String(state.brand || ''); unsettled.value = Boolean(state.unsettled)
  dateFrom.value = String(state.from || ''); dateTo.value = String(state.to || ''); extraValues.value = { ...blankExtra(), ...(state.extra || {}) }
  ordering.value = String(state.ordering || '')
  currentView.value = view.name
  void nextTick(syncSortIndicator)
  const supplier = state.supplier ?? undefined
  // 供应商变化由它自己的 watch 触发查询，避免同一视图读两遍。
  if (supplier !== supplierFilter.value) supplierFilter.value = supplier
  else searchRecords()
}
async function saveView() {
  try {
    const { value } = await ElMessageBox.prompt('给当前的搜索、筛选和排序起个名字，例如「本月待收货」。', '保存为视图', { inputValue: currentView.value, inputValidator: (text: string) => Boolean(text.trim()) && text.trim().length <= 20 || '请输入 1~20 个字', confirmButtonText: '保存', cancelButtonText: '取消' })
    const name = value.trim()
    const rest = savedViews.value.filter(view => view.name !== name)
    if (rest.length >= 20) { ElMessage.warning('每个列表最多保存 20 个视图，请先删除不用的。'); return }
    const previous = savedViews.value.find(view => view.name === name)
    setPreference(viewKey.value, [...rest, { name, default: previous?.default, state: viewState() }], 0)
    currentView.value = name
    ElMessage.success(`已保存视图「${name}」`)
  } catch { /* 取消 */ }
}
function viewCommand(command: string) {
  const [kind, ...rest] = command.split(':')
  const name = rest.join(':')
  const view = savedViews.value.find(item => item.name === name)
  if (kind === 'apply' && view) applyView(view)
  else if (kind === 'save') void saveView()
  else if (kind === 'reset') { currentView.value = ''; ordering.value = ''; void nextTick(syncSortIndicator); resetFilters() }
  else if (kind === 'default' && view) setPreference(viewKey.value, savedViews.value.map(item => ({ ...item, default: item.name === name ? !item.default : false })), 0)
  else if (kind === 'delete' && view) { setPreference(viewKey.value, savedViews.value.filter(item => item.name !== name), 0); if (currentView.value === name) currentView.value = '' }
}
const defaultView = () => savedViews.value.find(view => view.default)
const routeDriven = () => Boolean(route.query.focus || (props.resource === 'sales' && typeof route.query.search === 'string' && route.query.search))
let defaultApplied = false
watch(preferencesReady, ready => {
  const view = defaultView()
  if (ready && view && !defaultApplied && !routeDriven() && !appliedSearch.value) { defaultApplied = true; applyView(view) }
})
const approvalModelMap: Record<string, string> = {
  purchases: 'purchaseorder',
  reconciliations: 'reconciliation',
  'hr-requests': 'hrrequest',
  sales: 'salesorder',
}
const approvalResourceFor = (row: Row) => {
  const model = approvalModelMap[props.resource]
  return model && row.id ? `${model}:${row.id}` : undefined
}
const sidePanel = computed(() => sidePanelResources.includes(props.resource))
const compactList = computed(() => sidePanel.value && Boolean(command.value) && !wide.value && !mobile.value)
const selectedId = ref<number | null>(null)
const selectedRow = ref<Row | null>(null)
const deletionAllowed = computed(() => canDeleteRecords(props.resource))
// 勾选口径（与 BOMDemand 一致）：批量删除是破坏性勾选，只针对当前看得到的范围——翻页保留，
// 换搜索、筛选、项目或重新读取（保存后）即清空（load）。领料勾选是收集型，见下方 issueSelection。
const deletionSelection = ref<Row[]>([])
const batchVisible = computed(() => deletionAllowed.value && batchMode.value)
watch(batchVisible, visible => { if (!visible) { selectionGeneration++; selectingAll.value = false; deletionSelection.value = [] } })
const batch = useBatchSelection(deletionSelection, 'id', () => deletionLimit(props.resource))
const selectingAll = ref(false)
let selectionGeneration = 0
onBeforeUnmount(() => { selectionGeneration++ })
watch(deletionAllowed, allowed => {
  if (!allowed) { selectionGeneration++; selectingAll.value = false; deletionSelection.value = [] }
})
// 库存勾选批量领料（仓管、管理员）：收集型勾选，跨页、跨搜索保留（边搜边勾），一次领出并生成一张领料单；
// 重新读取后只按最新数量更新或剔除领完的行（load），批量领料成功才清空（saved）。
// 与管理员「批量管理」互斥：开批量管理时让出勾选列和领料条，退出后恢复原勾选，不会两列勾选并排。
const issueSelection = ref<Row[]>([])
const issuePicking = computed(() => props.resource === 'stocks' && warehouse() && !batchVisible.value)
const issueBatch = useBatchSelection(issueSelection, 'id', () => issueSelectionLimit)
const issuePage = computed(() => records.value.filter(issueSelectable))
async function openIssueBatch() {
  if (!issuePicking.value || !issueSelection.value.length || !(await leaveCurrent())) return
  selectedId.value = null
  selectedRow.value = null
  const current = ++commandGeneration
  preparing.value = true
  try {
    const next = await stockIssueCommand(issueSelection.value)
    if (current === commandGeneration) command.value = next
  } catch (e) {
    if (current === commandGeneration) error.value = message(e)
  } finally { if (current === commandGeneration) preparing.value = false }
}
async function selectFilteredRows() {
  if (!deletionAllowed.value || loading.value || actionBusy.value || selectingAll.value) return
  const current = ++selectionGeneration
  const params = { ...props.params, ...filterParams.value, search: appliedSearch.value }
  selectingAll.value = true; error.value = ''
  try {
    const path = endpoint(props.resource)
    await batch.replacePages(
      (page, page_size) => read(path, { ...params, page, page_size }),
      () => current === selectionGeneration && deletionAllowed.value,
    )
  } catch (e) { if (current === selectionGeneration) error.value = message(e) }
  finally { if (current === selectionGeneration) selectingAll.value = false }
}
const deleting = ref<Row[] | null>(null)
const deletionHistory = ref(false)
async function openDeletion(rows: Row[]) {
  if (deletionAllowed.value && rows.length && await leaveCurrent()) deleting.value = [...rows]
}
async function openDeletionHistory() {
  if (deletionAllowed.value && await leaveCurrent()) deletionHistory.value = true
}
function deleted() {
  deletionSelection.value = []; command.value = null; selectedRow.value = null; selectedId.value = null; savedRecord.value = null
  // 与 saved() 一致：由父级 revision 驱动刷新时不再自己多读一遍。
  page.value = 1; if (props.revision === undefined) void load(); emit('changed')
}
async function openRemoved(id: number) {
  try { const row = await read(`${endpoint(props.resource)}${id}/`); deletionHistory.value = false; await inspect(row) }
  catch (e) { error.value = message(e) }
}
const active = inject<Ref<boolean>>('panelActive', computed(() => true))
const toolbarTarget = inject<Ref<HTMLElement | null>>('moduleToolbar', ref(null))
const preparing = ref(false)
let commandGeneration = 0
let dirty = true
onBeforeUnmount(() => { generation++; commandGeneration++ })
const attachmentRow = ref<Row | null>(null)
const punchRow = ref<Row | null>(null)
let generation = 0
let focused = ''
// Columns merged as "main value + secondary line": the secondary column is dropped from the
// header so the table fits its container. A right-fixed action column overlaps whatever sits
// under it and the body never scrolls horizontally, so an extra column would be unreachable.
const merged: Record<string, Record<string, string | string[]>> = {
  sales: { code: 'project_code', name: 'customer_name' },
  projects: { name: 'code' },
  users: { display_name: 'username' },
  entries: { title: 'kind', partner_name: 'project_name', due_date: ['due_amount', 'agreed_payment_date'], balance: 'paid_amount' },
  tasks: { title: 'project_name', stage_label: 'milestone_label', assignee_name: ['supervisor_name', 'discipline_label'], due_date: ['completed_date', 'schedule_variance_days'], logged_hours: ['elapsed_days', 'started_date'] },
  time: { task_title: 'project_name' },
  // 最近入库日期作为库存数量的副行：勾选领料列加入后 1366 宽仍不被右侧操作列挡住。
  stocks: { item_name: 'item_code', specification: 'brand', quantity: 'last_received_date' },
  // 采购编号下面写提交人（没提交过的草稿写创建人），不另占一列。
  purchases: { supplier_name: 'project_name', payment_term: 'payment_due_date', code: 'submitted_by_name' },
  // 单位单独成列：夹在规格和品牌之间时，第二行到底是什么要靠猜。
  items: { drawing_number: 'drawing_revision', specification: 'brand', product_category: 'part_type' },
}
// 项目页里的列表已经限定了项目，副行不再重复项目名。
const pairs = computed<Record<string, string[]>>(() => Object.fromEntries(
  Object.entries(merged[props.resource] || {})
    .map(([key, secondary]) => [key, [secondary].flat().filter(name => !props.projectId || name !== 'project_name')] as [string, string[]])
    .filter(([, secondary]) => secondary.length),
))
const combinedKey = computed(() => Object.keys(pairs.value)[0])
const secondaryKeys = computed(() => new Set(Object.values(pairs.value).flat()))
// 副行带上简短名称（「到期金额 ¥ 300.00」），不再靠第几行猜意思；主行为「—」时副行也读得懂。
const secondaryPrefix: Record<string, string> = { due_amount: '到期金额', agreed_payment_date: '约定付款', paid_amount: '已结算', payment_due_date: '付款到期', drawing_revision: '版本', brand: '品牌', completed_date: '实际完成', started_date: '开始于' }
// 副行没有内容（空值、「—」）时不画一行空白。
function secondaryText(row: Row, key: string) {
  const format = columns[props.resource]?.find(c => c.key === key)?.format
  const text = String(format ? format(row) : cell(row, key) ?? '')
  if (!text || text === '—') return ''
  // 副行与主行说的是同一件事（「无图·标准件」下面再写「标准件」）时不重复显示。
  const main = Object.keys(pairs.value).find(name => pairs.value[name]!.includes(key))
  const mainColumn = main ? columns[props.resource]?.find(c => c.key === main) : undefined
  const mainText = mainColumn ? String(mainColumn.format ? mainColumn.format(row) : cell(row, main!)) : ''
  if (/^\D+$/.test(text) && mainText.includes(text)) return ''
  // 主列已用醒目的标记写了同一句（逾期任务的「已逾期 4 天」），副行不再重复。
  if (mainColumn?.flag?.(row)?.text === text) return ''
  const prefix = secondaryPrefix[key]
  return prefix && !text.startsWith(prefix) ? `${prefix} ${text}` : text
}
// 合并列的表头里，副列名用简称，免得表头折成三四行。
const shortLabels: Record<string, string> = { supervisor_name: '主管', discipline_label: '专业', completed_date: '实际完成', schedule_variance_days: '提前/延期', started_date: '开始日', elapsed_days: '历时', milestone_label: '节点', due_amount: '到期金额', agreed_payment_date: '约定付款日', last_received_date: '最近入库' }
function columnLabel(col: { key: string; label: string }) {
  const secondary = pairs.value[col.key]
  return secondary ? [col.label, ...secondary.map(key => shortLabels[key] || labelOf(key))].join(' / ') : col.label
}
// 列宽按内容类型定：名称类给足宽度承担弹性，日期、金额、短状态收窄，1366 宽下不出现底部横向滚动。
const nameColumns = new Set(['supplier_name', 'project_name', 'customer_name', 'partner_name', 'item_name', 'task_title'])
function columnWidth(col: { key: string; format?: unknown }) {
  const key = col.key
  if (key === 'stage_label') return 130
  if (props.resource === 'items' && key === 'drawing_number') return 150
  // 物料编码可能是 CUSTOM-902169449 这样的长码：编码列放宽，名称列让出一点。
  if (props.resource === 'items' && key === 'code') return 150
  if (props.resource === 'items' && key === 'name') return 170
  if (key === combinedKey.value || key === 'title' || key === 'name') return props.resource === 'tasks' ? 180 : props.resource === 'projects' ? 240 : 190
  if (key === 'status' && col.format) return 150
  if (key === 'payment_term') return 130
  // 银行流水的账户列显示「中国工商银行 基本户 ****0379」，按开户行全称留足宽度。
  if (props.resource === 'bank-records' && key === 'account') return 200
  if (['bank-records', 'acceptance-bills'].includes(props.resource) && key === 'suggestion') return 280
  if (key === 'is_active') return 80
  if (key === 'status' || key === 'project_type') return 100
  if (key === 'unit') return 64
  if (['discipline_label', 'logged_hours'].includes(key)) return 104
  if (nameColumns.has(key)) return 180
  if (key === 'specification') return 150
  if (key.endsWith('_date') || key === 'date') return 110
  if (moneyKeys.has(key)) return 110
  return 125
}
const labelOf = (key: string) => columns[props.resource]?.find(c => c.key === key)?.label
// 只调整列表里的先后：状态和日期紧跟名称，窄屏下不会被右侧固定的操作列挡住。导出与字段定义的顺序不变。
const leading: Record<string, string[]> = {
  tasks: ['title', 'status', 'assignee_name', 'due_date'],
  purchases: ['code', 'status', 'next_delivery_date', 'supplier_name', 'project_name'],
  entries: ['title', 'status', 'balance', 'partner_name'],
}
const shownColumns = computed(() => {
  const visible = (columns[props.resource] || []).filter((col, index) => (!props.projectId || col.key !== 'project_name') && !secondaryKeys.value.has(col.key) && (index === 0 || !hiddenByUser.value.has(col.key)))
  const first = leading[props.resource] || []
  const rank = (key: string) => first.includes(key) ? first.indexOf(key) : first.length
  const sorted = columns[props.resource] ? visible.map((col, index) => ({ col, index })).sort((a, b) => rank(a.col.key) - rank(b.col.key) || a.index - b.index).map(item => item.col) : undefined
  // 任务压缩显示时仍保留计划完成日期：排期是任务列表最常看的信息，登记工时、完成任务时也要对照。
  const plan = (key: string) => props.resource === 'tasks' && key === 'due_date'
  if (mobileTasks.value && sorted) return sorted.filter((col, index) => index === 0 || ['status', 'is_active'].includes(col.key) || plan(col.key) || (props.resource === 'moves' && col.key === 'kind'))
  // 右侧面板打开时列表只剩约 640px：只留名称列和状态，其余信息看右侧面板，不再把客户名、金额切成半截。
  return compactList.value && sorted ? sorted.filter((col, index) => index === 0 || ['status', 'is_active'].includes(col.key) || plan(col.key)) : sorted
})
// 窄屏下被收进名称格副行的列（不含首列自己的合并副行，那些本来就显示在名称下面）。
const hiddenColumns = computed(() => (columns[props.resource] || []).filter(col => {
  const first = shownColumns.value?.[0]?.key
  return !shownColumns.value?.some(c => c.key === col.key) && !pairs.value[first || '']?.includes(col.key) && (!props.projectId || col.key !== 'project_name')
}))
// 按钮写明方向：应收是收款，应付和费用是付款；动作本身仍是同一个「登记收付款」。
function actionLabel(row: Row, name: string) {
  if (props.resource !== 'entries' || name !== '登记收付款' || String(row.balance).startsWith('-')) return name
  return row.kind === 'receivable' ? '登记收款' : '登记付款'
}
// 操作列宽度随内容走：只有「操作 ▾」或只有一个主按钮的资源收窄到 96，腾出空间给数据列。
const actionWidth = computed(() => {
  if (batchVisible.value) return 230
  // 窄屏：操作列按最长的单个文字按钮收窄/放宽，不让「查看银行明细」这类按钮被裁掉。
  if (mobileTasks.value) return Math.max(84, ...records.value.map(row => { const sole = soleAction(row); return sole ? sole.length * 13 + 30 : 84 }))
  if (!records.value.length) return 180
  return Math.max(...records.value.map(row => {
    if (props.resource === 'tasks' && taskSyncHint(row)) return 180
    const primary = primaryAction(row)
    const menu = menuGroups(row).length > 0
    return primary && menu ? 180 : menu || primary ? 96 : 60
  }))
})
type RowActions = { primary?: string; groups: (typeof actionGroups[number] & { actions: string[] })[]; sole?: string }
function rowActions(row: Row): RowActions {
  const names = actionNames(props.resource, row)
  // 「退料」是纠错动作：只在从「项目退料」进入的原领料流水（params.kind=issue）里作主按钮，普通库存流水里降为次要按钮。
  const primary = primaryActions.find(name => names.includes(name) && (name !== '退料' || props.params?.kind === 'issue'))
  // The menu never repeats the headline button, and only labels its groups when there is more than one.
  const rest = names.filter(name => name !== primary)
  const groups = actionGroups
    .map(group => ({ ...group, actions: rest.filter(name => actionGroup(name) === group.key) }))
    .filter(group => group.actions.length)
  // 菜单里只有一项（且没有主按钮）时直接显示成文字按钮，不套下拉。
  const sole = primary && !mobileTasks.value ? undefined : groups.length === 1 && groups[0]!.actions.length === 1 ? groups[0]!.actions[0] : undefined
  return { primary, groups, sole }
}
// 每行动作按当前记录、资源、筛选参数、窄屏状态和会话权限只算一次：模板与操作列宽每次重绘都要逐行取用多遍，
// 搜索框每输入一个字都会重绘整表。不在本页记录里的行（如外部传入）仍即时计算。
const actionsByRow = computed(() => new Map(records.value.map(row => [toRaw(row), rowActions(row)])))
const actionsOf = (row: Row) => actionsByRow.value.get(toRaw(row)) ?? rowActions(row)
const primaryAction = (row: Row) => actionsOf(row).primary
const menuGroups = (row: Row) => actionsOf(row).groups
const soleAction = (row: Row) => actionsOf(row).sole
const expandedGroups = ref<Set<string>>(new Set())
function toggleMenuGroup(key: string) {
  const next = new Set(expandedGroups.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  expandedGroups.value = next
}
function resetMenuGroups(open: boolean) {
  if (!open && expandedGroups.value.size) expandedGroups.value = new Set()
}
function isGroupCollapsed(row: Row, key: string) {
  const groups = menuGroups(row)
  const total = groups.reduce((sum, group) => sum + group.actions.length, 0)
  if (total <= COLLAPSE_THRESHOLD || !collapsibleGroupKeys.has(key) || groups[0]?.key === key) return false
  return !expandedGroups.value.has(key)
}
function isLongMenu(row: Row) {
  return menuGroups(row).reduce((sum, group) => sum + group.actions.length, 0) > COLLAPSE_THRESHOLD
}
const moneyKeys = new Set(['amount', 'credit_amount', 'paid_amount', 'balance', 'due_amount', 'value', 'unit_price', 'contract_amount', 'quote_amount', 'fee', 'hourly_cost', 'supplier_credit'])
const day = today()
function cell(row: Row, key: string) {
  // 签约默认的应收标题都是「合同款」；跨项目列表里把项目名放在前面，一眼能分清是哪一笔。
  if (props.resource === 'entries' && key === 'title' && row.kind === 'receivable' && !props.projectId && row.project_name) return `${row.project_name} · ${row.title}`
  if (!moneyKeys.has(key) || row[key] == null) return display(row[key], key)
  return money(row[key], { refund: key === 'balance' })
}
// 每行 1~2 行摘要；窄屏模式下把被隐藏的列并进来，关键信息不丢。
const joined = (...parts: unknown[]) => parts.filter(part => part != null && part !== '' && part !== '—').join(' · ')
const onlyMine = (row: Row) => row.assignee === user.value?.id && (!Array.isArray(row.assignees) || row.assignees.length <= 1)
function mobileSummary(row: Row): string[] {
  const lines = (...rows: string[]) => rows.filter(Boolean)
  if (props.resource === 'purchases' && row.reversal_request) return [`待反审 · ${row.reversal_request.requested_by}`]
  if (props.resource === 'purchases' && row.change_request) return ['修改申请待处理']
  if (props.resource === 'entries') return lines(`待结算 ${cell(row, 'balance')}`, mobileTasks.value ? joined(row.partner_name, props.projectId ? '' : row.project_name, row.due_date ? `到期 ${row.due_date}` : '') : '')
  if (props.resource === 'payments' && !mobileTasks.value) return [`${cell(row, 'amount')} 元 · ${row.date}`]
  // 库存流水：首行「数量 · 日期」；项目与来源采购单在下一行以链接显示（mobileLinks）。
  if (props.resource === 'moves' && mobileTasks.value) return [joined(columnText(row, 'quantity'), row.kind === 'receipt' ? `入库 ${columnText(row, 'business_date')}` : columnText(row, 'business_date') === columnText(row, 'created_at').slice(0, 10) ? '' : `日期 ${columnText(row, 'business_date')}`, columnText(row, 'created_at'))]
  // 状态已有独立的列，窄屏的名称格下改写成「计划日期 · 执行人」，不再把状态重复一遍。
  // 项目名已在任务名下面的副行里；只由本人执行的任务不必每张卡片再写自己的名字，多人共同执行时照常列出全部执行人。
  if (props.resource === 'tasks') return lines(joined(row.due_date ? `计划 ${row.due_date}` : '', onlyMine(row) ? '' : row.assignee_name), mobileTasks.value ? joined(row.stage_label, row.milestone_label) : '')
  if (props.resource === 'projects') return [joined(projectTypes[row.project_type], row.customer_name, row.due_date ? `交期 ${row.due_date}` : '', row.manager_name)]
  if (mobileTasks.value) {
    if (props.resource === 'purchases') {
      const amount = row.total_amount ?? row.amount
      return lines(joined(row.supplier_name, props.projectId ? '' : row.project_name), joined(amount != null && amount !== '' ? `金额 ${money(amount)}` : '', row.next_delivery_date ? `下一交期 ${row.next_delivery_date}` : ''))
    }
    // 手机也写出图档版本：旧版注明「已有新版」，与电脑列表一致。
    if (props.resource === 'items') return lines(joined(row.name, row.specification, row.brand), joined(row.unit, row.drawing_number, row.drawing_number ? columns.items?.find(col => col.key === 'drawing_revision')?.format?.(row) : '', columns.items?.find(col => col.key === 'part_type')?.format?.(row)))
    // 对账、银行流水、收付款流水：两行摘要，金额统一走 money。
    if (props.resource === 'reconciliations') return lines(joined(row.partner_name || row.entry_title, props.projectId ? '' : row.project_name), joined(row.approved_amount != null && row.approved_amount !== '' ? `额度 ${money(row.approved_amount)}` : '', row.difference != null && row.difference !== '' ? `差异 ${money(row.difference)}` : '', row.confirmed_name))
    if (props.resource === 'bank-records') {
      const amountValue = Number(row.amount)
      const statusText = columns[props.resource]?.find(col => col.key === 'void_reason')?.format?.(row)
      return lines(joined(Number.isNaN(amountValue) ? '' : `${amountValue < 0 ? '支出' : '收入'} ${money(String(row.amount).replace(/^-/, ''))}`, row.account), joined(row.counterparty, row.remaining_amount != null && row.remaining_amount !== '' ? `待匹配 ${money(row.remaining_amount)}` : '', statusText))
    }
    if (props.resource === 'payments') {
      // 流水没有状态列：冲销状态（已冲销 / 冲销记录）跟在金额后，否则原记录和冲销记录在窄屏上无法区分；正常记录不重复写「有效」。
      const ledger = columnText(row, 'reversed_by')
      return lines(joined(row.date, columns[props.resource]?.find(col => col.key === 'amount')?.format?.(row), ledger === '有效' ? '' : ledger), joined(row.partner_name, row.reconciliation_code, props.projectId ? '' : row.project_name))
    }
    if (props.resource === 'users') return lines((row.roles || [row.role]).map((role: string) => labels[role] || role).join('、'))
    // 领料单：首行「项目 · 领料日期」，次行「物料摘要 · 售后任务 · 经办人」。
    if (props.resource === 'issue-slips') return lines(joined(props.projectId ? '' : row.project_code, columnText(row, 'issued_on')), joined(columnText(row, 'items_summary'), row.task_title, row.created_by_name))
    const rest = hiddenColumns.value.filter(col => !['roles', 'management_reports'].includes(col.key)).map(col => col.format ? col.format(row) : cell(row, col.key))
    return lines(joined(...rest))
  }
  return [joined(row.status && !shownColumns.value?.some(col => col.key === 'status') ? display(row.status) : '', row.quantity ? `数量 ${quantityText(row.quantity)}` : '')]
}
const columnText = (row: Row, key: string) => { const col = columns[props.resource]?.find(c => c.key === key); return col?.format ? col.format(row) : cell(row, key) }
// 窄屏摘要中可点击的关联单据（目前只有库存流水的项目与来源采购单）；无权跳转时只显示文字。
function mobileLinks(row: Row) {
  if (props.resource !== 'moves' || !mobileTasks.value) return []
  return (columns.moves || []).filter(col => ['project_name', 'purchase_code'].includes(col.key) && (!props.projectId || col.key !== 'project_name'))
    .map(col => ({ text: col.format ? col.format(row) : cell(row, col.key), to: col.link?.(row) }))
    .filter(link => link.text && link.text !== '—')
}
// 库存流水逐条备注（如领用工位）在窄屏摘要末行原样显示。
const mobileNote = (row: Row) => props.resource === 'moves' && mobileTasks.value && row.remark ? String(row.remark) : ''
// 窄屏摘要逾期时只把那个日期标红，不把整段摘要（项目、执行人……）都染成红色。
function overdueText(row: Row) {
  if (!mobileTasks.value || !summaryOverdue(row)) return ''
  return props.resource === 'tasks' ? `计划 ${row.due_date}` : props.resource === 'purchases' ? `下一交期 ${row.next_delivery_date}` : `交期 ${row.due_date}`
}
// 经营报表授权只对项目经理岗位有意义（管理员、总经理默认可看），其他岗位不再一律显示「未授权」。
const reportRelevant = (row: Row) => Boolean(row.is_superuser) || (row.roles || [row.role]).some((role: string) => ['admin', 'manager'].includes(role))
const summaryOverdue = (row: Row) => (props.resource === 'tasks' && isOverdueCell('tasks', 'due_date', row, day)) || (props.resource === 'purchases' && isOverdueCell('purchases', 'next_delivery_date', row, day)) || (props.resource === 'projects' && isOverdueCell('projects', 'due_date', row, day))
async function load(preserveSelection: unknown = false) {
  selectionGeneration++; selectingAll.value = false
  // 破坏性勾选不跨搜索、筛选和数据刷新；只有翻页、改每页条数（preserveSelection）保留。
  if (preserveSelection !== true) deletionSelection.value = []
  if (!active.value) { dirty = true; return }
  dirty = false
  const current = ++generation
  loading.value = true
  error.value = ''
  let listed = false
  try {
    const result = await read(endpoint(props.resource), {
      ...props.params,
      ...filterParams.value,
      page: page.value,
      page_size: pageSize.value,
      search: appliedSearch.value,
    })
    if (current !== generation) return
    listed = true
    records.value = result.results
    count.value = result.count
    void enrichRows(props.resource, result.results).then(rows => { if (current === generation && rows !== result.results) records.value = rows })
    // 已勾选的库存行按最新数量更新；被领完的行自动移出勾选。
    if (props.resource === 'stocks' && issueSelection.value.length) {
      const fresh = new Map(records.value.map(row => [row.id, row]))
      issueSelection.value = issueSelection.value.flatMap(row => { const now = fresh.get(row.id); return !now ? [row] : issueSelectable(now) ? [now] : [] })
    }
    const focus = String(route.query.focus || '')
    if (route.query.resource === props.resource && /^\d+$/.test(focus) && focused !== focus) {
      const row = await read(`${endpoint(props.resource)}${focus}/`)
      if (current !== generation) return
      // 先记下已处理的 focus：这条记录不属于当前项目时也不该在每次刷新、翻页时重新取一遍。
      focused = focus
      const scopedProject = scopedImportProject(props.params, props.projectId)
      if (scopedProject && Number(row.project) !== scopedProject) return
      if (props.resource === 'purchases') await action(row, '查看明细')
      else if (props.resource === 'entries') await action(row, '查看收付流水')
      else if (props.resource === 'reconciliations') await action(row, '查看对账明细')
      else if (props.resource === 'bank-records') await action(row, '查看银行明细')
      // 其余（含任务）与点行打开同一份详情：同样的字段、行高亮，并先确认是否放弃未保存的表单。
      else await inspect(row)
    }
  } catch (e) {
    // 最后一页的记录处理后离开了当前筛选（如批准后不再“待批准”），原页码已不存在：退回前一页重新读取，
    // 不提示“数据不存在”，也不留着已处理的旧行。
    if (current === generation && !listed && page.value > 1 && (e as { response?: { status?: number } }).response?.status === 404) {
      page.value -= 1
      return load(preserveSelection)
    }
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) { loading.value = false; loaded.value = true }
  }
}
watch(
  [() => props.resource, () => JSON.stringify(props.params || {}), () => props.projectId, () => props.resource === 'sales' ? route.query.search : undefined],
  (_now, before) => {
    if (before?.length) { commandGeneration++; command.value = null; selectedId.value = null; selectedRow.value = null; preparing.value = false; deleting.value = null; deletionHistory.value = false; timeTask.value = null; savedRecord.value = null }
    page.value = 1
    search.value = initialSearch()
    appliedSearch.value = search.value
    focused = ''
    const view = preferencesReady.value && !routeDriven() ? defaultView() : undefined
    if (view && !defaultApplied) { defaultApplied = true; applyView(view) } else void load()
  },
  { immediate: true },
)
watch(pageSize, () => { page.value = 1; void load(true) })
watch(() => props.revision, () => { void load() })
watch(active, value => { if (value && dirty) void load() })
watch([() => route.query.focus, () => route.query.resource], () => {
  if (route.query.resource === props.resource && route.query.focus) void load()
})
async function create() {
  if (!(await leaveCurrent())) return
  selectedId.value = null
  selectedRow.value = null
  const current = ++commandGeneration
  preparing.value = true
  try {
    const next = await createCommand(props.resource, props.projectId)
    if (current === commandGeneration) command.value = next
  } catch (e) {
    if (current === commandGeneration) error.value = message(e)
  } finally { if (current === commandGeneration) preparing.value = false }
}
async function action(row: Row, name: string) {
  if (!(await leaveCurrent())) return
  selectedId.value = row.id
  selectedRow.value = row
  const current = ++commandGeneration
  preparing.value = true
  try {
    if (props.resource === 'tasks' && name === '查看工时') {
      command.value = null
      timeTask.value = row.id
      return
    }
    if (props.resource === 'purchases' && name === '预览采购合同') {
      await router.push(`/purchases/${row.id}/contract`)
      return
    }
    if (props.resource === 'purchases' && name === '下载图纸包') {
      await download(`/business/purchases/${row.id}/drawing-bundle/`, `${row.code || row.id}-drawings.zip`)
      return
    }
    if (props.resource === 'purchases' && name === '打印入库单') {
      await router.push(`/purchases/${row.id}/receipt-print`)
      return
    }
    if (props.resource === 'sales' && name === '打印报价单') {
      await router.push(`/sales/${row.id}/quote-print`)
      return
    }
    if (props.resource === 'sales' && name === '送货单') {
      await router.push({ path: '/sales', query: { section: 'delivery-notes', delivery: row.code } })
      return
    }
    if (props.resource === 'deliveries' && name === '送货单') {
      await router.push(`/projects/delivery-notes/${row.id}`)
      return
    }
    if (props.resource === 'deliveries' && name === '打印发货/验收单') {
      await router.push(`/projects/deliveries/${row.id}/print`)
      return
    }
    if (props.resource === 'deliveries' && name === '整改与遗留清单') {
      command.value = null
      punchRow.value = row
      return
    }
    if (props.resource === 'issue-slips' && name === '查看 / 打印') {
      await router.push(slipRoute(row.id))
      return
    }
    if ((name === '附件' && ['sales', 'purchases'].includes(props.resource)) || (name === '图纸附件' && props.resource === 'items')) {
      command.value = null
      attachmentRow.value = row
      return
    }
    if (name === '预览附件') openDocumentPreview(row.id, row.original_name)
    else if (name === '预览凭证') openDocumentPreview(row.document, row.document_name)
    else if (name === '下载') await download(row.download_url, row.original_name)
    else if (name === '下载凭证') {
      const doc = await read(`/business/documents/${row.document}/`)
      await download(doc.download_url, doc.original_name)
    }
    else {
      const next = await actionCommand(props.resource, row, name)
      if (current !== commandGeneration) return
      if (next.readonly) next.actions = [...(next.actions || []), ...actionNames(props.resource, row).filter(label => label !== name).map(label => ({ label, run: () => action(row, label) }))]
      // 库存、流水等没有单号的记录用物料编码和名称作标题，不显示「#2」这类内部序号。
      next.subject = row.code || row.title || row.reference || [row.item_code, row.item_name].filter(Boolean).join(' · ') || row.name || `#${row.id}`
      next.flow = flowFor(props.resource, row)
      next.approvalResource = approvalResourceFor(row)
      command.value = next
    }
  } catch (e) {
    if (current === commandGeneration) error.value = message(e)
  } finally { if (current === commandGeneration) preparing.value = false }
}
// ── 键盘：↑↓/J K 移动当前行，Enter 打开，Shift+Enter 在单据页打开。只响应页面上第一个可见的列表。 ──
const listEl = ref<HTMLElement>()
const cursor = ref(-1)
watch(records, () => { cursor.value = -1 })
function listKeydown(event: KeyboardEvent) {
  if (!active.value || event.metaKey || event.ctrlKey || event.altKey || typing(event) || overlayOpen() || !records.value.length) return
  const first = Array.from(document.querySelectorAll<HTMLElement>('.resource-list')).find(node => node.offsetParent !== null)
  if (!listEl.value || first !== listEl.value) return
  const key = event.key
  if (['ArrowDown', 'j', 'ArrowUp', 'k'].includes(key)) {
    event.preventDefault()
    const step = key === 'ArrowDown' || key === 'j' ? 1 : -1
    cursor.value = Math.min(records.value.length - 1, Math.max(0, cursor.value + step))
    void nextTick(() => listEl.value?.querySelector('.keyboard-row')?.scrollIntoView({ block: 'nearest' }))
  } else if (key === 'Enter' && cursor.value >= 0) {
    event.preventDefault()
    const row = records.value[cursor.value]!
    if (event.shiftKey && recordPages[props.resource]) void router.push(`${recordPages[props.resource]}/${row.id}`)
    else void inspect(row)
  }
}
window.addEventListener('keydown', listKeydown)
// 小岗在别处办完了事，这里的列表跟着更新；正在填的表单不受影响。
const refreshed = () => { if (active.value && loaded.value) void load() }
window.addEventListener('erp-changed', refreshed)
onBeforeUnmount(() => window.removeEventListener('erp-changed', refreshed))
onBeforeUnmount(() => window.removeEventListener('keydown', listKeydown))
// 行首色条：逾期标红，待批准、有修改申请标黄。
function rowTone(row: Row) {
  if (summaryOverdue(row) || (props.resource === 'entries' && isOverdueCell('entries', 'due_date', row, day))) return 'row-tone-risk'
  if (row.reversal_request || row.change_request || (props.resource === 'purchases' && row.status === 'submitted')) return 'row-tone-warn'
  return ''
}
const flashId = ref<number | null>(null)
let flashTimer: ReturnType<typeof setTimeout> | undefined
onBeforeUnmount(() => clearTimeout(flashTimer))
function saved(result?: Row) {
  // 任务的开始、完成、改期等行内动作只留顶部提示，不再把表格往下推；登记工时和新建仍保留回执。
  const quiet = props.resource === 'tasks' && selectedId.value != null && command.value?.title !== '登记工时'
  if (quiet && command.value) {
    savedRecord.value = null
    flashId.value = selectedId.value
    clearTimeout(flashTimer); flashTimer = setTimeout(() => { flashId.value = null }, 2000)
  } else if (result?.slip && command.value) {
    // 领料（单行、勾选批量）都生成领料单：提示单号并直达查看 / 打印。
    savedRecord.value = { title: `${command.value.title}成功 · 领料单 ${result.slip_code}`, resource: 'issue-slips', id: Number(result.slip), slip: true }
    if (command.value.title === '批量领料') issueSelection.value = []
  } else if (result && command.value) {
    const target = savedTarget(command.value, result)
    savedRecord.value = target ? { title: `${command.value.title}成功${result.code ? ` · ${result.code}` : ''}`, ...target, project: Number(selectedRow.value?.project || command.value.initial?.project || props.projectId) || undefined } : null
    if (savedRecord.value && command.value.title === '登记工时') {
      savedRecord.value.timeTask = Number(result.task || selectedId.value)
      if (result.hours != null) savedRecord.value.title = `工时已提交：${result.user_name} · ${result.date} · ${result.hours} 小时`
    }
  }
  if (props.revision === undefined) void load()
  emit('changed')
}
async function viewSaved() {
  const record = savedRecord.value
  if (!record || !(await leaveCurrent())) return
  if (record.timeTask) { command.value = null; timeTask.value = record.timeTask; return }
  if (record.slip) { await router.push(slipRoute(record.id)); return }
  if (record.resource === 'projects') { await router.push(`/projects/${record.id}`); return }
  if (record.resource !== props.resource) {
    const module = ['entries', 'payments', 'reconciliations', 'bank-records'].includes(record.resource) ? 'finance' : ['items', 'partners'].includes(record.resource) ? 'masterdata' : record.resource
    await router.push({ path: `/${module}`, query: { section: record.resource === 'bank-records' ? 'bank' : record.resource, resource: record.resource, focus: record.id, project: record.project || 'all' } }); return
  }
  try { await inspect(await read(`${endpoint(record.resource)}${record.id}/`)) } catch (e) { error.value = message(e) }
}
function resetFilters() {
  currentView.value = ''
  search.value = ''; filterValue.value = ''; enabledFilter.value = ''; locationFilter.value = ''; brandFilter.value = ''; unsettled.value = unsettledDefault; dateFrom.value = ''; dateTo.value = ''; extraValues.value = blankExtra()
  // 清空供应商由上面的 watch 触发查询；没有选供应商时才需要自己查。
  if (supplierFilter.value == null) searchRecords(); else supplierFilter.value = undefined
}
function searchRecords() {
  appliedExtra.value = {
    ...(enabledFilter.value && ['users', 'items', 'partners'].includes(props.resource) ? { is_active: enabledFilter.value } : {}),
    ...(locationFilter.value && props.resource === 'stocks' ? { location__icontains: locationFilter.value } : {}),
    // 精确匹配要求输对完整品牌名，输「施耐德」而库里存的是「Schneider」就只会得到空列表。
    ...(brandFilter.value && ['stocks', 'items'].includes(props.resource) ? { [props.resource === 'stocks' ? 'item__brand__icontains' : 'brand__icontains']: brandFilter.value } : {}),
    ...(unsettled.value && props.resource === 'entries' ? { unsettled: 'true' } : {}),
    ...(supplierActive.value && props.resource === 'purchases' ? { supplier: supplierFilter.value } : {}),
    ...(datedResource.value && dateFrom.value ? { date_from: dateFrom.value } : {}),
    ...(datedResource.value && dateTo.value ? { date_to: dateTo.value } : {}),
    ...Object.fromEntries(Object.entries(extraValues.value).filter(([, value]) => value)),
  }
  appliedSearch.value = search.value
  sessionStore.set(searchKey(), appliedSearch.value)
  page.value = 1
  void load()
}
function closeCommand() {
  commandGeneration++
  preparing.value = false
  command.value = null
  selectedId.value = null
  selectedRow.value = null
  focused = ''
  if (route.query.resource === props.resource && route.query.focus) {
    const { focus: _focus, resource: _resource, ...query } = route.query
    void router.replace({ query })
  }
}
function changeFilter(value: string) {
  if (actionBusy.value) return
  filterValue.value = value
  page.value = 1
  void load()
}
async function inspect(row: Row) {
  if (!(await leaveCurrent())) return
  const names = actionNames(props.resource, row)
  const view = names.find(name => ['查看明细', '查看收付流水', '查看对账明细', '查看银行明细'].includes(name))
  if (view && props.resource !== 'entries') return action(row, view)
  if (['users', 'items', 'partners', 'company', 'codes'].includes(props.resource) && names.includes('编辑')) return action(row, '编辑')
  selectedId.value = row.id
  selectedRow.value = row
  command.value = { title: `${props.title}详情`, path: '', readonly: true, subject: row.code || row.name || row.title, flow: flowFor(props.resource, row), approvalResource: approvalResourceFor(row),
    initial: Object.fromEntries((columns[props.resource] || []).map(col => [col.key, col.format ? col.format(row) : cell(row, col.key)])),
    fields: (columns[props.resource] || []).map(col => ({ key: col.key, label: col.label, wide: props.resource === 'audit' && col.key === 'detail' })),
    actions: names.map(label => ({ label, run: () => action(row, label) })),
  }
  // 执行人要在任务详情里读到交付标准：模板和新建任务都会填「完成要求」，空值明确显示「未填写」。
  if (props.resource === 'tasks') {
    const detail = command.value
    detail.initial = { ...detail.initial, description: row.description || '未填写' }
    detail.fields = [detail.fields[0]!, { key: 'description', label: '完成要求', type: 'textarea', wide: true }, ...detail.fields.slice(1)]
  }
}
</script>
<template>
  <BOMPurchasePicker v-if="pickingBom && resource === 'purchases'" :project-id="projectId" @close="closeBom" @saved="savedBom" />
  <div v-else class="resource-workspace" :class="{ 'with-detail': sidePanel && command, 'wide-workspace': sidePanel && wide }">
  <section ref="listEl" class="panel resource-list" :aria-label="title">
    <header class="panel-heading">
      <h2>
        {{ title }} <span class="record-count">{{ loaded ? count : '…' }}</span>
      </h2>
      <div v-if="filterConfig && resource !== 'users'" class="resource-status-tabs" role="group" :aria-label="filterConfig.label">
        <button :aria-pressed="!filterValue" :disabled="actionBusy" @click="changeFilter('')">全部</button>
        <button v-for="(label, value) in filterConfig.options" :key="value" :aria-pressed="filterValue === value" :disabled="actionBusy" @click="changeFilter(value)">{{ label }}</button>
      </div>
      <Teleport :to="toolbarTarget || 'body'" :disabled="!toolbarTarget || !active"><div class="toolbar">
        <!-- Leading with the entries that create work; BOM selection is the intended purchase path. -->
        <!-- 嵌在库存页收货等不允许新建的面板里时不显示采购下单入口。 -->
        <el-button v-if="resource === 'purchases' && buyer() && allowCreate !== false" ref="bomTrigger" type="primary" :disabled="actionBusy" @click="openBom">从 BOM 多选下单</el-button>
        <el-button v-if="createLabel(resource) && allowCreate !== false" :type="resource === 'purchases' ? undefined : 'primary'" @click="create">{{
          createLabel(resource)
        }}</el-button>
        <TransferTools v-if="!['users', 'company', 'codes', 'audit'].includes(resource)" :resource="resource" :allow-import="!['stocks', 'issue-slips'].includes(resource)" :path="endpoint(resource)" :project-id="scopedImportProject(params, projectId)" :params="{ ...params, ...filterParams, search: appliedSearch }" :table-columns="columns[resource]" @changed="saved" />
        <el-dropdown v-if="searchableResources.includes(resource)" trigger="click" @command="viewCommand">
          <el-button :type="currentView ? 'primary' : undefined" :plain="Boolean(currentView)">{{ currentView ? `视图：${currentView}` : '视图' }} ▾</el-button>
          <template #dropdown><el-dropdown-menu class="saved-view-menu">
            <li v-if="savedViews.length" class="action-group-label" role="presentation">我的视图</li>
            <el-dropdown-item v-for="view in savedViews" :key="view.name" :command="`apply:${view.name}`">{{ view.name }}{{ view.default ? '（默认）' : '' }}</el-dropdown-item>
            <el-dropdown-item command="save" :divided="savedViews.length > 0">保存当前搜索与筛选为视图…</el-dropdown-item>
            <el-dropdown-item v-if="currentView" :command="`default:${currentView}`">{{ savedViews.find(v => v.name === currentView)?.default ? '取消默认' : '设为默认视图' }}</el-dropdown-item>
            <el-dropdown-item v-if="currentView" :command="`delete:${currentView}`">删除视图「{{ currentView }}」</el-dropdown-item>
            <el-dropdown-item v-if="currentView || ordering" command="reset" divided>恢复默认列表</el-dropdown-item>
          </el-dropdown-menu></template>
        </el-dropdown>
        <el-popover v-if="configurableColumns.length > 1 && !mobileTasks" trigger="click" placement="bottom-end" :width="220">
          <template #reference><el-button>列 ▾</el-button></template>
          <div class="column-settings" role="group" aria-label="显示的列"><strong>显示的列</strong><label v-for="col in configurableColumns" :key="col.key" class="inline-check"><input type="checkbox" :checked="!hiddenByUser.has(col.key)" @change="toggleColumn(col.key, ($event.target as HTMLInputElement).checked)" />{{ col.label }}</label></div>
        </el-popover>
        <el-button :icon="Refresh" aria-label="刷新列表" title="刷新列表" @click="load" />
        <el-button v-if="deletionAllowed" :type="batchMode ? 'primary' : undefined" :plain="batchMode" :aria-pressed="batchMode" :disabled="actionBusy" @click="setBatchMode(!batchMode)">{{ batchMode ? '退出批量管理' : '批量管理' }}</el-button>
      </div></Teleport>
    </header>
    <slot name="listTools" />
    <form v-if="searchableResources.includes(resource)" class="resource-search" @submit.prevent="searchRecords">
      <input v-model="search" type="search" :aria-label="`搜索${title}`" :placeholder="resource === 'purchases' ? '单号、供应商、项目、零件名称或图号' : '输入名称、编号或关键词'" />
      <el-button v-if="collapsible" class="filter-toggle" :aria-expanded="filtersOpen" :aria-controls="`${filterId}-filters`" @click="filtersOpen = !filtersOpen">筛选{{ activeFilters ? ` · ${activeFilters}` : '' }} {{ filtersOpen ? '▴' : '▾' }}</el-button>
      <div :id="`${filterId}-filters`" class="resource-filter-group" :class="{ 'is-collapsed': collapsible && !filtersOpen }">
      <select v-if="resource === 'users' && filterConfig" v-model="filterValue" aria-label="筛选用户角色" @change="searchRecords"><option value="">全部角色</option><option v-for="(label, value) in filterConfig.options" :key="value" :value="value">{{ label }}</option></select>
      <select v-if="['users', 'items', 'partners'].includes(resource)" v-model="enabledFilter" aria-label="筛选启用状态" @change="searchRecords"><option value="">全部状态</option><option value="true">启用</option><option value="false">停用</option></select>
      <input v-if="resource === 'stocks'" v-model="locationFilter" aria-label="筛选库位" placeholder="库位关键词" />
      <input v-if="['stocks', 'items'].includes(resource)" v-model="brandFilter" aria-label="筛选品牌" placeholder="品牌关键词" />
      <RemoteSelect v-if="resource === 'purchases'" v-model="supplierFilter" path="/business/partners/" label="供应商筛选" :accept="notCustomer" commit-on-select />
      <label v-if="resource === 'entries'" class="inline-check"><input v-model="unsettled" type="checkbox" @change="searchRecords" />仅看未结</label>
      <template v-if="datedResource"><input v-model="dateFrom" type="date" aria-label="开始日期" title="开始日期" /><input v-model="dateTo" type="date" aria-label="结束日期" title="结束日期" /></template>
      <template v-for="item in extraConfig" :key="item.key">
        <select v-if="item.kind === 'person'" v-model="extraValues[item.key]" :aria-label="`筛选${item.label}`" @change="searchRecords"><option value="">全部{{ item.label }}</option><option v-for="option in personOptions(item.roles)" :key="option.value" :value="String(option.value)">{{ option.label }}</option></select>
        <select v-else-if="item.kind === 'select'" v-model="extraValues[item.key]" :aria-label="`筛选${item.label}`" @change="searchRecords"><option value="">全部{{ item.label }}</option><option v-for="(label, value) in item.options" :key="value" :value="value">{{ label }}</option></select>
        <select v-else-if="item.kind === 'sort'" v-model="extraValues[item.key]" :aria-label="item.label" @change="searchRecords"><option v-for="(label, value) in item.options" :key="value" :value="value">{{ label }}</option></select>
        <label v-else class="inline-check"><input type="checkbox" :checked="extraValues[item.key] === item.value" @change="extraValues[item.key] = ($event.target as HTMLInputElement).checked ? item.value! : ''; searchRecords()" />{{ item.label }}</label>
      </template>
      </div>
      <!-- 加载中仍可提交：禁用的提交按钮会让回车搜索被浏览器静默忽略；load 按代次丢弃过期结果。 -->
      <el-button native-type="submit">搜索</el-button>
      <el-button @click="resetFilters">重置</el-button>
    </form>
    <p v-if="resource === 'tasks' && records.some(row => !row.can_confirm && !row.system_managed)" class="task-confirm-note">本项目任务由对应专业主管确认完成并登记工时。</p>
    <section v-if="savedRecord" class="saved-result" role="status"><strong>{{ savedRecord.title }}</strong><span>{{ savedRecord.timeTask ? '可查看本次记录及任务累计工时。' : savedRecord.slip ? '可查看并打印领料单，交领料人签字。' : '下一步：查看结果并继续处理。' }}</span><el-button :type="savedRecord.slip ? 'primary' : undefined" @click="viewSaved">{{ savedRecord.timeTask ? '查看工时明细' : savedRecord.slip ? '查看 / 打印领料单' : '查看结果并继续' }}</el-button><el-button text aria-label="关闭结果提示" @click="savedRecord = null">关闭提示</el-button></section>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="preparing" role="status">正在准备操作…</p>
    <section v-if="loaded && !loading && !error && !records.length" class="empty-guidance" role="status"><strong>{{ onlyUnsettled ? '没有未结清的款项' : hasFilter ? '没有符合当前筛选条件的记录' : projectId ? '当前项目还没有此类记录' : `还没有${title}记录` }}</strong><p>{{ onlyUnsettled ? '已结清的款项默认不显示。' : hasFilter ? '可清除搜索和状态筛选后再查看。' : emptyHint || fallbackHint }}</p><el-button v-if="onlyUnsettled" @click="unsettled = false; searchRecords()">显示已结清款项</el-button><el-button v-else-if="hasFilter" @click="resetFilters">清除筛选</el-button><p v-else-if="!emptyHint && !hideContactHint && (!createLabel(resource) || !allowCreate)">可联系负责此业务的同事处理；你能查看的记录以当前账号权限为准。</p></section>
    <div v-if="issuePicking && issueSelection.length" class="record-batch-selection issue-selection" role="group" aria-label="批量领料选择">
      <span>已选 <strong>{{ issueSelection.length }}</strong> 项物料（跨页、换搜索都保留），一次最多 {{ issueSelectionLimit }} 项</span>
      <el-button type="primary" :disabled="actionBusy || loading || preparing" @click="openIssueBatch">批量领料（{{ issueSelection.length }}）</el-button>
      <el-button text :disabled="actionBusy || preparing" @click="issueSelection = []">清空选择</el-button>
    </div>
    <div v-if="batchVisible" class="record-batch-selection" role="group" :aria-label="title + '批量选择'">
      <span>已选 <strong>{{ deletionSelection.length }}</strong> 项（跨页保留），每批最多 {{ deletionLimit(resource) }} 项</span>
      <el-button :loading="selectingAll" :disabled="loading || actionBusy || !count" @click="selectFilteredRows">{{ count > deletionLimit(resource) ? '选择筛选结果前' + deletionLimit(resource) + '项（跨页）' : '全选筛选结果（' + count + '项，跨页）' }}</el-button>
      <el-button text :disabled="selectingAll || loading || actionBusy || !deletionSelection.length" @click="deletionSelection = []">清空选择</el-button>
      <el-button type="danger" plain :disabled="!deletionSelection.length || loading || actionBusy || selectingAll" @click="openDeletion(deletionSelection)">批量删除{{ deletionSelection.length ? `（${deletionSelection.length}）` : '' }}</el-button>
      <el-button :disabled="actionBusy" @click="openDeletionHistory">已删除记录</el-button>
    </div>
 <BusinessTable ref="table" :label="title" :numbered="!mobileTasks" :row-offset="(page - 1) * pageSize" v-show="records.length || loading"
      v-loading="loading"
      :data="records"
      stripe
      row-key="id"
      :row-class-name="({ row, rowIndex }: { row: Row; rowIndex: number }) => [row.id === selectedId ? 'selected-record' : '', row.id === flashId ? 'flash-record' : '', rowIndex === cursor ? 'keyboard-row' : '', rowTone(row)].join(' ').trim()"
      @sort-change="sortChange"
      :empty-text="loaded ? '暂无记录' : '正在加载…'"
      style="width: 100%"
    >
      <el-table-column v-if="issuePicking" :label="mobileTasks ? '' : '选择'" :width="mobileTasks ? 40 : 44">
        <template #header><input type="checkbox" aria-label="选择本页可领料的库存" title="只勾选本页有库存的行；翻页后勾选保留" :checked="issueBatch.all(issuePage)" :indeterminate="issueBatch.some(issuePage)" :disabled="actionBusy || loading || !issuePage.length || (issueSelection.length >= issueSelectionLimit && !issueBatch.all(issuePage))" @change="issueBatch.togglePage(issuePage)" /></template>
        <template #default="{ row }"><input type="checkbox" :aria-label="'选择领料 ' + [row.item_code, row.item_name, row.location].filter(Boolean).join(' ')" :title="issueSelectable(row) ? undefined : '库存为零，不能领料'" :checked="issueBatch.has(row)" :disabled="actionBusy || (!issueBatch.has(row) && (!issueSelectable(row) || !issueBatch.selectable(row)))" @change="issueBatch.toggle(row)" /></template>
      </el-table-column>
      <el-table-column v-if="batchVisible" label="选择" width="44">
        <template #header><input type="checkbox" :aria-label="'选择本页' + title" :checked="batch.all(records)" :indeterminate="batch.some(records)" :disabled="actionBusy || loading || selectingAll || !records.length || (deletionSelection.length >= deletionLimit(resource) && !batch.all(records))" @change="batch.togglePage(records)" /></template>
        <template #default="{ row }"><input type="checkbox" :aria-label="'选择' + title + ' ' + deletionLabel(row)" :checked="batch.has(row)" :disabled="actionBusy || loading || selectingAll || !batch.selectable(row)" @change="batch.toggle(row)" /></template>
      </el-table-column>
      <el-table-column
        v-for="col in shownColumns"
        :key="col.key"
        :prop="col.key"
        :sortable="sortable.has(col.key) && !mobileTasks ? 'custom' : false"
        :sort-orders="['ascending', 'descending', null]"
        :label="columnLabel(col)"
        :align="moneyKeys.has(col.key) ? 'right' : 'left'"
        :min-width="mobileTasks ? (col.key === shownColumns?.[0]?.key ? 130 : 84) : compactList && col.key !== shownColumns?.[0]?.key ? 110 : columnWidth(col)"
        show-overflow-tooltip
      >
        <template #default="{ row }"
          ><router-link v-if="resource === 'projects' && col.key === 'name'" :to="`/projects/${row.id}`">{{
            row.name
          }}</router-link
          ><router-link v-else-if="resource === 'sales' && col.key === 'project_code' && row.project && operations()" :to="`/projects/${row.project}`">{{ row.project_code }}</router-link
          ><router-link v-else-if="col.link?.(row)" :to="col.link!(row)!">{{ col.format ? col.format(row) : cell(row, col.key) }}</router-link
          ><a v-else-if="col.href?.(row)" :href="col.href!(row)" target="_blank" rel="noopener noreferrer" :title="col.href!(row)">{{ col.format ? col.format(row) : cell(row, col.key) }}</a
          ><StatusBadge v-else-if="['status', 'is_active', 'kind'].includes(col.key)" :value="col.key === 'status' && row.reversal_request ? 'pending' : row[col.key]" :text="col.format?.(row)" :title="col.format?.(row)" :class="{ 'status-wrap': col.format }" />
          <el-button v-else-if="resource === 'tasks' && col.key === 'logged_hours'" link type="primary" :title="row.time_entry_count ? '查看工时明细' : '还没有登记工时，点击查看'" @click="action(row, '查看工时')">{{ row.time_entry_count ? `${row.logged_hours} 小时` : '未登记' }}</el-button>
          <span v-else-if="col.key === 'roles'" class="role-tags"><StatusBadge v-for="role in row.roles || [row.role]" :key="role" :value="role" :text="labels[role] || role" /></span>
          <span v-else-if="col.key === 'management_reports' && !reportRelevant(row)" class="muted" title="只有项目经理需要单独授权经营报表，管理员和总经理默认可看">—</span>
          <StatusBadge v-else-if="col.key === 'management_reports'" :value="row[col.key] || row.is_superuser || (row.roles || [row.role]).some((role: string) => ['admin', 'general_manager'].includes(role))" :text="row.is_superuser || (row.roles || [row.role]).includes('admin') ? '管理员默认' : (row.roles || [row.role]).includes('general_manager') ? '总经理默认' : row[col.key] ? '已授权' : '未授权'" />
          <span v-else-if="sidePanel && col.key === shownColumns?.[0]?.key" class="record-link-wrap"><button class="record-link" :disabled="actionBusy" @click="inspect(row)">{{ col.format ? col.format(row) : cell(row, col.key) }}</button><router-link v-if="recordPages[resource]" class="record-open" :to="`${recordPages[resource]}/${row.id}`" :aria-label="`在单据页打开 ${row.code || ''}`" title="在单据页打开">↗</router-link></span>
          <span v-else-if="isOverdueCell(resource, col.key, row, day)" class="overdue-cell">{{ cell(row, col.key) }}<strong class="overdue-flag">{{ col.flag?.(row)?.text || '已逾期' }}</strong></span>
          <span v-else :title="col.tip?.(row) ?? (col.format ? col.format(row) : undefined)">{{ col.format ? col.format(row) : cell(row, col.key) }}</span><template v-for="secondary in pairs[col.key]" :key="secondary"><small v-if="secondaryText(row, secondary)" class="record-secondary">{{ secondaryText(row, secondary) }}</small></template><small v-if="col.flag?.(row) && !isOverdueCell(resource, col.key, row, day)" :class="[col.flag(row)!.risk ? 'overdue-flag' : 'record-secondary', { 'flag-wrap': col.flag(row)!.wrap }]">{{ col.flag(row)!.text }}</small><small v-if="col.key === shownColumns?.[0]?.key" class="mobile-row-summary"><span v-for="(line, index) in mobileSummary(row)" :key="index"><template v-for="(part, i) in line.split(' · ')" :key="i"><template v-if="i"> · </template><em v-if="overdueText(row) && part === overdueText(row)" class="summary-overdue">{{ part }}</em><template v-else>{{ part }}</template></template></span></small><small v-if="col.key === shownColumns?.[0]?.key && (mobileLinks(row).length || mobileNote(row))" class="mobile-row-summary mobile-row-links"><template v-for="(link, index) in mobileLinks(row)" :key="index"><template v-if="index"> · </template><router-link v-if="link.to" :to="link.to" @click.stop>{{ link.text }}</router-link><template v-else>{{ link.text }}</template></template><span v-if="mobileNote(row)">{{ mobileNote(row) }}</span></small><el-button v-if="mobileTasks && col.key === shownColumns?.[0]?.key && primaryAction(row)" class="mobile-primary-action" type="primary" size="small" :disabled="actionBusy" @click="action(row, primaryAction(row)!)">{{ actionLabel(row, primaryAction(row)!) }}</el-button></template
        >
      </el-table-column>
      <el-table-column label="操作" fixed="right" :width="actionWidth"
        ><template #default="{ row }"
          ><div class="row-actions"
            ><el-button v-if="primaryAction(row) && !mobileTasks" type="primary" size="small" @click="action(row, primaryAction(row)!)">{{ actionLabel(row, primaryAction(row)!) }}</el-button
            ><el-button v-if="soleAction(row)" size="small" @click="action(row, soleAction(row)!)">{{ soleAction(row) }}</el-button
            ><el-dropdown
              v-else-if="menuGroups(row).length"
              trigger="click"
              :persistent="false"
              @visible-change="resetMenuGroups"
              @command="(name: string) => action(row, String(name))"
              ><el-button size="small">操作 ▾</el-button
              ><template #dropdown
                ><el-dropdown-menu class="rich-action-menu"
                  ><template v-for="(group, gIdx) in menuGroups(row)" :key="group.key"
                    ><li
                      v-if="isLongMenu(row) && collapsibleGroupKeys.has(group.key) && gIdx > 0"
                      class="action-section-toggle-row"
                      role="presentation"
                    >
                      <button
                        type="button"
                        class="action-section-toggle"
                        :class="{ 'is-danger-toggle': group.key === 'correct' }"
                        :data-action-group-toggle="group.key"
                        :aria-expanded="!isGroupCollapsed(row, group.key)"
                        @click.stop="toggleMenuGroup(group.key)"
                      >
                        <span>{{ isGroupCollapsed(row, group.key) ? '▸' : '▾' }} {{ group.label }}（{{ group.actions.length }} 项{{ group.key === 'correct' ? ' · 慎用' : '' }}）</span>
                      </button>
                    </li>
                    <li
                      v-else-if="menuGroups(row).length > 1"
                      class="action-group-label"
                      :class="{ 'is-danger-label': group.key === 'correct' }"
                      role="presentation"
                    >
                      {{ group.label }}
                    </li>
                    <template v-if="!isGroupCollapsed(row, group.key)"
                      ><el-dropdown-item
                        v-for="name in group.actions"
                        :key="name"
                        :command="name"
                        :class="{ 'is-danger-action': isDangerAction(name) }"
                        :title="actionHint(name) || undefined"
                        ><span class="action-item-body"
                          ><span class="action-item-title">{{ name }}</span
                          ><small v-if="actionHint(name)" class="action-item-hint" aria-hidden="true">{{ actionHint(name) }}</small></span
                        ></el-dropdown-item
                      ></template
                    ></template
                  ><li v-if="isLongMenu(row) && recordPages[resource]" class="action-record-link-row" role="presentation">
                    <router-link class="action-record-link" :to="`${recordPages[resource]}/${row.id}`">打开单据页（明细、审批与纠错一页办）→</router-link>
                  </li></el-dropdown-menu
                ></template
              ></el-dropdown
            ><span v-else-if="(!primaryAction(row) || mobileTasks) && !batchVisible" class="muted">—</span><el-button v-if="batchVisible" type="danger" text size="small" :disabled="actionBusy || loading" @click="openDeletion([row])">删除</el-button></div
          ><small v-if="resource === 'tasks' && taskSyncHint(row)" class="task-sync-hint">{{ taskSyncHint(row) }}<router-link :to="{ path: `/projects/${row.project}`, query: { tab: 'deliveries', section: 'deliveries' } }">查看交付进度</router-link></small></template
        ></el-table-column
      >
    </BusinessTable>
    <ListPagination v-if="loaded" :page="page" :total="count" :min-size="pageFloor" @change="page = $event; load(true)" />
    <AttachmentDialog v-if="attachmentRow" :owner="resource === 'sales' ? 'sale' : resource === 'items' ? 'item' : 'purchase'" :record="attachmentRow" @close="attachmentRow = null" />
    <DeliveryPunchDialog v-if="punchRow" :delivery="punchRow" :editable="punchRow.can_edit_metadata !== false" @close="punchRow = null" @changed="load(); emit('changed')" />
    <RecordDeletionDialog v-if="deletionAllowed && (deleting || deletionHistory)" :resource="resource" :title="title" :rows="deleting || undefined" :project-id="scopedImportProject(params, projectId)" @close="deleting = null; deletionHistory = false" @saved="deleted" @open="openRemoved" />
  </section>
  <TaskTimeRecords v-if="timeTask" :task-id="timeTask" @close="timeTask = null" />
  <ActionDialog ref="actionDialog" :command="command" @replace="command = $event" :inline="sidePanel" @busy="actionBusy = $event" @close="closeCommand" @saved="saved"><template #context><p v-if="selectedRow && recordPages[resource]" class="record-page-link"><router-link :to="`${recordPages[resource]}/${selectedRow.id}`">在单据页打开（明细、关联单据、评论、处理记录集中一页）→</router-link></p><RecordContext v-if="selectedRow && (['stocks', 'entries'].includes(resource) || (['sales', 'purchases'].includes(resource) && actionNames(resource, selectedRow).includes('附件')))" :resource="resource" :record="selectedRow" @attachments="action(selectedRow!, '附件')" /></template></ActionDialog>
  </div>
</template>

<style scoped>
.column-settings { display: grid; gap: 6px; }
.column-settings strong { font-size: 13px; margin-bottom: 2px; }
.record-link-wrap { display: inline-flex; align-items: baseline; gap: 6px; max-width: 100%; }
.record-open { font-size: 12px; color: var(--ink-5); opacity: 0; transition: opacity .15s; }
.resource-list :deep(tr:hover) .record-open, .record-open:focus-visible { opacity: 1; color: var(--brand-ink); }
.record-page-link { margin: 16px 0 0; font-size: 13px; }
.resource-list :deep(.keyboard-row > td.el-table__cell) { background: var(--brand-wash-2) !important; }
.resource-list :deep(.keyboard-row > td.el-table__cell:first-child) { box-shadow: inset 3px 0 0 var(--brand) !important; }
.record-batch-selection { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin: 12px 0; }
.task-confirm-note { margin: 0 0 10px; font-size: 13px; color: var(--el-text-color-secondary); }
.resource-list :deep(.flash-record > td.el-table__cell) { background: var(--brand-wash) !important; transition: background .4s; }
.mobile-row-summary .summary-overdue { color: var(--risk); font-style: normal; font-weight: 600; }
.mobile-row-summary > span { display: block; }
.resource-filter-group { display: contents; }
.resource-search .filter-toggle { display: none; }
@media (max-width: 600px) {
  .resource-search .filter-toggle { display: inline-flex; min-height: 40px; }
  .resource-filter-group { display: flex; flex-wrap: wrap; gap: 8px; flex: 1 1 100%; order: 5; }
  .resource-filter-group.is-collapsed { display: none; }
  .resource-filter-group > * { flex: 1 1 140px; min-width: 0; }
  .resource-filter-group :is(select, input:not([type='checkbox'])) { width: 100%; max-width: none; }
  .resource-filter-group .inline-check { flex: 1 1 100%; min-height: 40px; }
  .resource-list :deep(.record-link) { white-space: normal; overflow-wrap: anywhere; }
  .resource-search { gap: 8px; }
  .resource-search > input[type='search'] { flex: 1 1 140px; min-width: 0; }
}
.mobile-primary-action { display: none; margin-top: 6px; }
@media (max-width: 600px) { .mobile-primary-action { display: inline-flex; min-height: 40px; } .row-actions :deep(.el-button) { min-height: 40px; } }
.task-sync-hint { display: flex; flex-direction: column; gap: 4px; margin-top: 6px; line-height: 1.5; color: var(--el-text-color-secondary); }
</style>
