<script setup lang="ts">
import { batchMode, setBatchMode } from '../batch-mode'
import BusinessTable from './BusinessTable.vue'
import { computed, inject, nextTick, onBeforeUnmount, ref, useId, watch, type Ref } from 'vue'
import { useNarrow } from '../utils/media'
import { read, write, download } from '../api'
import { downloadBOM, type BOMExportLayout } from '../api/bom'
import { actionCommand, bomCommand, permission } from '../business'
import { batchRemoveCommand, batchReviseCommand, impactText, remarkCommand, unitNames } from '../modules/bom'
import { newerText } from '../catalog'
import { warehouse } from '../modules/shared'
import { registerStockCommand, stockRegistrar } from '../modules/inventory'
import { decimalDifference, today } from '../forms'
import { bomEditor, buyKind, engineer, purchaseReader, stockReader } from '../session'
import type { Row, Command } from '../types'
import { ElMessage } from 'element-plus'
import { dateTimeText } from '../utils/datetime'
import { cancelledText, confirmReorder } from '../cancelled-order'
import { message, requestKey } from '../utils/request'
import ActionDialog from './ActionDialog.vue'
import ListPagination from './ListPagination.vue'
import BOMPurchasePicker from './BOMPurchasePicker.vue'
import BOMRevisionPanel from './BOMRevisionPanel.vue'
import StaleStockPanel from './StaleStockPanel.vue'
import UnitTemplateDialog from './UnitTemplateDialog.vue'
import BOMBorrowingDialog from './BOMBorrowingDialog.vue'
import { pageSize } from '../pagination'
import { itemKind, partTypes, partTypeLabel, productCategories } from '../product-categories'
import ImportColumns from './ImportColumns.vue'
import SimilarHints from './SimilarHints.vue'
import ImportFeedback from './ImportFeedback.vue'
import { importDestination, templateMismatch } from '../utils/import-context'
import RecordDeletionDialog from './RecordDeletionDialog.vue'
import { canDeleteRecords, deletionLimit } from '../modules/deletions'
import { useBatchSelection } from '../utils/batch-selection'
import { quantityText as qty } from '../utils/quantity'
import { linkLabel, purchaseLink } from '../utils/links'
const qtyCell = (_row: Row, _column: unknown, value: unknown) => qty(value)
const props = withDefaults(defineProps<{ projectId: number; revision?: number; status?: string; canEditBom?: boolean; canEditPurchase?: boolean; initialView?: 'prepare' | 'purchase' }>(), { canEditPurchase: true })
const emit = defineEmits<{ changed: [] }>()
const demand = ref<Row>({ lines: [] })
const preview = ref<Row | null>(null)
const error = ref('')
const busy = ref(false)
const importOpen = ref(false)
const importError = ref('')
const importFilename = ref('')
const importResult = ref<HTMLElement>()
const projectContext = ref<Row | null>(null)
const mismatch = ref<ReturnType<typeof templateMismatch>>(null)
const destination = computed(() => mismatch.value ? importDestination(mismatch.value.resource, props.projectId) : null)
// 工作台「缺料待采购」带 view=purchase 进来时直接落在采购缺料视图，兼任工程师的采购也不必再切换。
const view = ref<'prepare' | 'purchase'>(props.initialView || (bomEditor({ can_edit_bom: props.canEditBom }) || engineer() ? 'prepare' : 'purchase'))
let viewTouched = false as boolean
watch(() => props.projectId, () => { viewTouched = false })
// 项目详情异步返回 canEditBom 后同步默认视图；若用户已手动切换或路由指定了 initialView 则保持现状。
watch(() => props.canEditBom, (value, previous) => {
  if (props.initialView || viewTouched || previous !== undefined || value === undefined) return
  view.value = bomEditor({ can_edit_bom: value }) || engineer() ? 'prepare' : 'purchase'
})
function markViewTouched() { viewTouched = true }
const fullColumns = ref(false)
// 手机宽度（≤600px）走窄屏模式：明细只留勾选、物料（名称、编码与摘要）和操作，不再左右翻；筛选和说明默认收起。
const mobile = useNarrow()
const filterId = useId()
const filtersOpen = ref(false), helpOpen = ref(false)
// 视图说明：桌面放在切换按钮旁的「?」悬停提示里，手机点「说明 ▾」展开。
const viewHelp = computed(() => view.value === 'prepare'
  ? '按单元核对规格、数量和需求日期；行尾「操作」可改单行或移除。'
  : '库存为共享库存，不预留，当前可用不保证后续可领；其他项目已到货待领的数量已从本项目可用库存中扣除。同物料不同单元独立选择，已领、在途及库存按行分摊，非单元实际领用记录。橙色「待批」是仍为草稿或待批准的采购，缺料已扣除，请跟进提交和审批。库房有实物但仍显示缺料，是系统里没有这批库存：由仓管或采购经理点该行「登记库存」补录，缺料自动扣减。看到「库存满足」先核对「其他项目待领」，归本项目用的尽早领料。')
let importGeneration = 0
function closeImport() {
  importGeneration++
  importOpen.value = false
  preview.value = null
  importError.value = ''
  mismatch.value = null
  importFilename.value = ''
  busy.value = false
}
onBeforeUnmount(() => { importGeneration++ })
const importColumns = [
  { key: 'item_code', label: '物料编码' }, { key: 'assembly_unit', label: '单元' },
  { key: 'bom_change', label: '变更' }, { key: 'quantity', label: '需求数量' }, { key: 'change_note', label: '变更说明' }, { key: 'remark', label: '备注' },
  { key: 'required_date', label: '需求日期' }, { key: 'application_date', label: '申请日期' }, { key: 'applicant', label: '申请人' },
  { key: 'material_action', label: '物料处理方式' },
  { key: 'drawing_number', label: '图号' }, { key: 'drawing_revision', label: '图档版本' },
  { key: 'product_category', label: '产品编码类别' }, { key: 'unit', label: '单位' },
]
const importActions: Record<string, string> = { create: '新增', unchanged: '不变' }
// 预览表一眼分出新增行和修改行，修改行直接给出原数量；产品编码类别显示中文。
const previewRows = computed(() => (preview.value?.lines || []).map((row: Row) => ({ row: row.row, data: {
  ...row,
  bom_change: (row.bom_action === 'merged' ? `并入第 ${row.merged_into} 行`
    : row.bom_action === 'update' ? `修改 ${qty(row.before_quantity)} → ${qty(row.quantity)}`
      : row.bom_action === 'replace' ? `换版：替换 ${row.replaces}${row.replaces_revision ? `（${row.replaces_revision} 版）` : ''} ${qty(row.before_quantity)} → ${qty(row.quantity)}`
        : importActions[row.bom_action] || '')
    + (row.merged_rows?.length ? `（含第 ${row.merged_rows.join('、')} 行，合计 ${qty(row.quantity)}）` : ''),
  material_action: row.material_hint ? `${row.material_action}：${row.material_hint}` : row.material_action,
  product_category: productCategories[row.product_category] || row.product_category,
  quantity: qty(row.quantity),
} })))
const command = ref<Command | null>(null)
// 换版、报废、返修后刷新「旧版待处理」。
const partsVersion = ref(0)
const search = ref(''), brand = ref(''), unit = ref(''), partType = ref(''), shortageOnly = ref(view.value === 'purchase')
// 草稿和待批采购照常扣减缺料（防止重复下单），但「仅看缺料」默认仍保留这些行，草稿被遗忘时还有人看得到。
const includeUnapproved = ref(true), overdueOnly = ref(false), inactiveOnly = ref(false), unreadyOnly = ref(false), staleOnly = ref(false)
function resetFilters() {
  search.value = ''
  brand.value = ''
  unit.value = ''
  partType.value = ''
  shortageOnly.value = view.value === 'purchase'
  includeUnapproved.value = true
  overdueOnly.value = false
  inactiveOnly.value = false
  unreadyOnly.value = false
  staleOnly.value = false
}
function resetChanges() {
  changeSearch.value = ''
  changeStart.value = ''
  changeEnd.value = ''
  void loadChanges(1)
}
const kittingBoardOpen = ref(false)
// 窄屏「筛选 · N」：N 为当前生效的筛选条件数（采购视图默认的「仅看缺料」也算）。
const activeFilters = computed(() => [brand.value, unit.value, partType.value, shortageOnly.value, overdueOnly.value, inactiveOnly.value, unreadyOnly.value, staleOnly.value].filter(Boolean).length)
// 已停用物料：不能采购、不能改数量，只能替换或移除；整页提示并在行内标出。
const inactive = (line: Row) => line.is_active === false
const UNASSIGNED = '\u0000'
// 勾选口径（与 ResourcePanel 一致）：
// - 采购下单的勾选（selected）是收集型：跨页、换搜索和筛选都保留，可以边搜边勾再一起下单；
//   需求重新读取后只剔除已不存在或不再缺料的行（load），只有下单成功或切换项目才清空。
// - 管理员批量删除（deletionSelection）和工程师批量修订（maintainSelection）是破坏性的：只针对当前看得到的范围，
//   切换搜索、筛选、视图或项目即清空（filterContext），重新读取需求后也清空（load）。
const selected = ref<number[]>([])
const deletionAllowed = computed(() => canDeleteRecords('bom'))
const batchVisible = computed(() => deletionAllowed.value && batchMode.value)
const deletionSelection = ref<Row[]>([]), deleting = ref<Row[] | null>(null), deletionHistory = ref(false)
const deletionLoading = ref(false)
const deletionMax = deletionLimit('bom')
const batch = useBatchSelection(deletionSelection, 'bom_line', () => deletionMax)
watch(batchVisible, allowed => { if (!allowed) { deletionSelection.value = []; deleting.value = null } })
function openDeletion(rows: Row[]) { deleting.value = rows.map(row => ({ ...row, id: row.bom_line })) }
// 决定当前看得到哪些行的条件；破坏性勾选随其中任一变化清空。
const filterContext = [() => props.projectId, search, brand, unit, partType, shortageOnly, includeUnapproved, overdueOnly, inactiveOnly, unreadyOnly, staleOnly, view]
watch(filterContext, () => { deletionSelection.value = []; deleting.value = null; deletionHistory.value = false })
// 工程师的批量修订选择：与管理员的批量删除互斥，按稳定 BOM 行号跨页保留。
const maintainSelection = ref<Row[]>([])
const maintainMax = 500
const maintain = useBatchSelection(maintainSelection, 'bom_line', () => maintainMax)
const pickingBom = ref(false)
const moduleFocusedFlow = inject<Ref<boolean>>('moduleFocusedFlow', ref(false))
watch(pickingBom, value => { moduleFocusedFlow.value = value })
onBeforeUnmount(() => { moduleFocusedFlow.value = false })
const selectionTrigger = ref<{ $el: HTMLElement }>()
async function closePurchase() {
  pickingBom.value = false
  await nextTick()
  selectionTrigger.value?.$el.focus()
}
// 已勾选的缺料行刚下单：收集已提交，清空勾选（同 ResourcePanel 批量领料成功后清空），避免对同一批行重复下单。
function savedPurchase() { selected.value = []; void closePurchase(); saved() }
const canPurchase = computed(() => permission.buyer() && props.canEditPurchase !== false && ['active', 'delivering', 'warranty'].includes(props.status || ''))
const canEdit = computed(() => bomEditor({ can_edit_bom: props.canEditBom }))
const canMaintain = computed(() => canEdit.value && ['draft', 'quoted', 'active', 'delivering'].includes(props.status || ''))
watch(canMaintain, value => { if (!value) { closeImport(); command.value = null } })
const maintainVisible = computed(() => canMaintain.value && view.value === 'prepare' && !batchVisible.value)
// 采购勾选与管理员批量删除互斥（同编制视图的批量修订）：开批量删除时两个视图都用同一套删除勾选，不再并排两列勾选。
const purchaseSelecting = computed(() => canPurchase.value && view.value === 'purchase' && !batchVisible.value)
const canIssue = computed(() => warehouse() && ['active', 'delivering', 'warranty'].includes(props.status || ''))
watch(view, value => { shortageOnly.value = value === 'purchase'; sortKey.value = value === 'purchase' ? 'required_date' : 'unit'; sortAsc.value = true })
const options = (key: string) => [...new Set<string>(demand.value.lines.map((line: Row) => String(line[key] || '')).filter(Boolean))].sort()
const unapproved = (line: Row) => Number(line.unapproved || 0)
// 「在途」主数字只算已批准的采购，草稿和待批准的单独以「待批」标出。
const approvedIncoming = (line: Row) => decimalDifference(String(line.incoming || '0'), String(line.unapproved || '0'))
const day = today()
// 需求日期已过、料还没到手（需求 − 已领 − 可用库存 > 0）就提示；已下单未到货的也要看得出来。
function overdue(line: Row) {
  if (!line.required_date || line.required_date >= day || !(Number(line.quantity) - Number(line.issued || 0) - Number(line.available || 0) > 0)) return ''
  if (Number(line.shortage) > 0) return '已逾期·缺料'
  return unapproved(line) > 0 ? '已逾期·采购待批' : '已逾期·在途未到'
}
type SortKey = 'unit' | 'required_date' | 'shortage'
const sortKey = ref<SortKey>(view.value === 'purchase' ? 'required_date' : 'unit'), sortAsc = ref(true)
const collator = new Intl.Collator('zh-CN', { numeric: true })
// 按最晚下单日（需求日期 − 物料采购周期）排：周期长的物料即使需求日期晚也会排到前面；未设周期时就是需求日期。
const orderDate = (row: Row) => String(row.order_by || row.required_date || '')
const byDate = (a: Row, b: Row) => (orderDate(a) ? 0 : 1) - (orderDate(b) ? 0 : 1) || orderDate(a).localeCompare(orderDate(b))
const byShortage = (a: Row, b: Row) => Number(b.shortage || 0) - Number(a.shortage || 0)
const byUnit = (a: Row, b: Row) => (a.assembly_unit ? 0 : 1) - (b.assembly_unit ? 0 : 1) || collator.compare(a.assembly_unit || '', b.assembly_unit || '') || collator.compare(a.item_code || '', b.item_code || '')
const sorters: Record<SortKey, (a: Row, b: Row) => number> = {
  unit: byUnit,
  required_date: (a, b) => byDate(a, b) || byShortage(a, b),
  shortage: (a, b) => byShortage(a, b) || byDate(a, b),
}
// 编制按单元核对、采购按需求日期排优先级；分摊计算仍按物料顺序，这里只调整展示顺序（全部筛选结果，不只本页）。
function sortBy(key: SortKey) { if (sortKey.value === key) sortAsc.value = !sortAsc.value; else { sortKey.value = key; sortAsc.value = true } }
const sortMark = (key: SortKey) => sortKey.value !== key ? '' : (key === 'shortage' ? !sortAsc.value : sortAsc.value) ? ' ↑' : ' ↓'
const unitLabel = (value: string) => value === UNASSIGNED ? '未分单元' : value
const staleReusable = (line: Row) => Boolean(line.stale_stock) && line.kitting_status !== 'issued'
const staleTooltip = (line: Row) => {
  const s = line.stale_stock
  if (!s) return ''
  const locs = Array.isArray(s.locations) && s.locations.length ? `，库位：${s.locations.join('、')}` : ''
  return `库房有 ${qty(s.quantity)} ${line.unit || ''} 呆滞余料（已闲置 ${s.idle_days} 天${locs}），建议优先领用消耗`
}
const bottleneckStatusLabel: Record<string, string> = { shortage: '缺料', quarantine: '待检隔离', in_transit: '采购在途', ready: '已齐套', issued: '已领完' }
const kittingUnits = computed<Row[]>(() => (demand.value.kitting?.units || []) as Row[])
const staleReusableCount = computed(() => demand.value.lines.filter(staleReusable).length)
watch(staleReusableCount, count => { if (!count) staleOnly.value = false })
function focusUnitBottlenecks(assemblyUnit: string, onlyUnready: boolean) {
  unit.value = assemblyUnit === '未分单元' ? UNASSIGNED : assemblyUnit
  unreadyOnly.value = onlyUnready
  if (onlyUnready) shortageOnly.value = false
}
const filtered = computed(() => demand.value.lines.filter((line: Row) =>
  (!brand.value || line.brand === brand.value) && (!unit.value || (unit.value === UNASSIGNED ? !line.assembly_unit : line.assembly_unit === unit.value)) &&
  (!partType.value || line.part_type === partType.value) && (!shortageOnly.value || Number(line.shortage) > 0 || (includeUnapproved.value && unapproved(line) > 0)) &&
  (!overdueOnly.value || Boolean(overdue(line))) && (!inactiveOnly.value || inactive(line)) &&
  (!unreadyOnly.value || line.physical_ready === false) && (!staleOnly.value || staleReusable(line)) &&
  [line.item_code, line.item_name, line.specification, line.drawing_number, line.brand].join(' ').toLowerCase().includes(search.value.trim().toLowerCase()),
).sort((a: Row, b: Row) => (sortAsc.value ? 1 : -1) * sorters[sortKey.value](a, b)))
// 单元齐套概览：每个单元多少行、缺几行、逾期几行，点一下就按该单元筛选。
const unitSummary = computed(() => {
  const groups = new Map<string, { unit: string; rows: number; ready: number; hasKitting: boolean; short: number; overdue: number; mismatch: number }>()
  for (const line of demand.value.lines as Row[]) {
    const key = line.assembly_unit || UNASSIGNED
    const group = groups.get(key) || { unit: key, rows: 0, ready: 0, hasKitting: false, short: 0, overdue: 0, mismatch: 0 }
    group.rows++
    if (typeof line.physical_ready === 'boolean') {
      group.hasKitting = true
      if (line.physical_ready) group.ready++
    }
    if (Number(line.shortage) > 0) group.short++
    if (overdue(line)) group.overdue++
    if (line.date_mismatch) group.mismatch++
    groups.set(key, group)
  }
  return [...groups.values()].sort((a, b) => (a.unit === UNASSIGNED ? 1 : 0) - (b.unit === UNASSIGNED ? 1 : 0) || collator.compare(a.unit, b.unit))
})
const staleDrawer = ref(false)
const unitTemplatesOpen = ref(false)
const borrowingItemId = ref<number | null>(null)
const importingQuoteBom = ref(false)
const projectUnits = computed(() => [...new Set<string>(demand.value.lines.map((line: Row) => String(line.assembly_unit || '')))].sort())
async function importQuoteBom() {
  if (importingQuoteBom.value) return
  importingQuoteBom.value = true
  error.value = ''
  try {
    await write(`/business/projects/${props.projectId}/import-quote-bom/`, { expected_revision: demand.value.revision, skip_inactive: true }, requestKey())
    saved()
  } catch (e) {
    error.value = message(e)
  } finally {
    importingQuoteBom.value = false
  }
}
// 批量修订同为破坏性勾选：与批量删除同一组清空条件，另在批量修订入口隐藏时清空。
watch([...filterContext, maintainVisible], () => { maintainSelection.value = [] })
const inactiveCount = computed(() => demand.value.lines.filter(inactive).length)
watch(inactiveCount, count => { if (!count) inactiveOnly.value = false })
// 采购视图里「其他项目待领」整页都为 0 时不占列宽。
const showOtherDemand = computed(() => filtered.value.some((line: Row) => Number(line.other_demand) > 0))
const purchaseBlocked = (line: Row) => inactive(line) ? '物料已停用，不能采购；请联系工程师在 BOM 里用「替换物料」换成在用物料' : othersKind(line) ? `这是${partTypes[itemKind(line)]}，由${partTypes[itemKind(line)]!.slice(0, -1)}采购员下单` : !eligible(line) ? '这一行没有缺料，不需要采购' : undefined
// 标准件、非标件各归一种采购员下单；另一类只能看数量。
const othersKind = (line: Row) => !!buyKind() && itemKind(line) !== buyKind()
const eligible = (line: Row) => Number(line.shortage) > 0 && line.is_active !== false && !othersKind(line)
const exporting = ref(false)
const exportSelection = computed<number[]>(() => view.value === 'purchase' && !batchVisible.value ? selected.value : deletionSelection.value.map(row => row.bom_line))
const hiddenSelectionCount = computed(() => {
  const visibleIds = new Set(filtered.value.map((line: Row) => line.bom_line))
  return exportSelection.value.filter(id => !visibleIds.has(id)).length
})
async function exportRows(command: string) {
  if (exporting.value || deletionLoading.value || busy.value) return
  const [scope, format, template] = command.split(':')
  if (!['selected', 'filtered'].includes(scope || '') || !['xlsx', 'csv'].includes(format || '')) return
  const ids = scope === 'selected' ? [...exportSelection.value] : filtered.value.map((line: Row) => line.bom_line)
  if (!ids.length) return
  const project = props.projectId
  // 采购缺料视图导出缺料清单（带已领、在途、库存、缺料）；可回导模板按导入表头输出，改完直接回导。
  const layout: BOMExportLayout = template === 'import' ? 'import' : view.value === 'purchase' ? 'purchase' : 'standard'
  const prefix = { import: 'BOM回导模板', purchase: '缺料清单', standard: 'BOM' }[layout]
  exporting.value = true; error.value = ''
  try {
    await downloadBOM(project, ids, format as 'xlsx' | 'csv', `${prefix}_${scope === 'selected' ? '已选' : '筛选结果'}${ids.length}项.${format}`, layout)
  } catch (e) { if (project === props.projectId) error.value = message(e) }
  finally { exporting.value = false }
}
// 取消过采购的料不随全选带入，须逐行确认后再选。
function selectFiltered() {
  const rows = filtered.value.filter(eligible), held = rows.filter((line: Row) => cancelledText(line) && !selected.value.includes(line.bom_line))
  selected.value = [...new Set([...selected.value, ...rows.filter((line: Row) => !cancelledText(line)).map((line: Row) => line.bom_line)])]
  if (held.length) ElMessage({ type: 'warning', duration: 8000, showClose: true, message: `${held.length} 行物料取消过采购，未自动选中；确认仍需采购的请逐行勾选。` })
}
async function toggle(line: Row, event?: Event) {
  if (selected.value.includes(line.bom_line)) { selected.value = selected.value.filter(id => id !== line.bom_line); return }
  if (cancelledText(line) && !await confirmReorder(line)) { if (event?.target) (event.target as HTMLInputElement).checked = false; return }
  if (!selected.value.includes(line.bom_line)) selected.value = [...selected.value, line.bom_line]
}
// 与采购页同名的唯一入口：带上已勾选的缺料行进入选料，未勾选时在选料页里再选。
function purchase() { pickingBom.value = true }
const impact = ref<Row | null>(null)
const impactAll = ref(false)
// 默认只列有已领或在途的物料，其余几百行全是 0 的物料折叠起来。
const impactRows = computed(() => (impact.value?.items || []).filter((row: Row) => impactAll.value || Number(row.issued) > 0 || Number(row.incoming) > 0))
const impactHidden = computed(() => (impact.value?.items.length || 0) - impactRows.value.length)
const purchaseStatus: Record<string, string> = { draft: '草稿', submitted: '待批准', approved: '待收货', partial: '部分收货' }
async function inspectImpact() {
  impactAll.value = false
  error.value = ''
  try { impact.value = await read(`/business/projects/${props.projectId}/bom-impact/`) } catch (e) { error.value = message(e) }
}
// BOM 变更记录：谁在什么时候把哪行从多少改成多少，取自修订审计，项目成员可读。
const changesOpen = ref(false), changeRows = ref<Row[]>([]), changeTotal = ref(0), changePage = ref(1), changeLoading = ref(false), changeError = ref('')
const changeSearch = ref(''), changeStart = ref(''), changeEnd = ref('')
const changeActions: Record<string, string> = { create: '新增', update: '修改', remove: '移除' }
let changeGeneration = 0
async function loadChanges(target = 1) {
  const id = ++changeGeneration
  changeLoading.value = true; changeError.value = ''
  try {
    const result = await read('/business/bom/changes/', {
      project: props.projectId, page: target, page_size: pageSize.value,
      ...(changeSearch.value.trim() ? { search: changeSearch.value.trim() } : {}),
      ...(changeStart.value ? { start: changeStart.value } : {}), ...(changeEnd.value ? { end: changeEnd.value } : {}),
    })
    if (id === changeGeneration) { changeRows.value = result.results; changeTotal.value = result.count; changePage.value = target }
  } catch (e) { if (id === changeGeneration) changeError.value = message(e) }
  finally { if (id === changeGeneration) changeLoading.value = false }
}
function openChanges() {
  changeSearch.value = ''; changeStart.value = ''; changeEnd.value = ''; changeRows.value = []; changeTotal.value = 0
  changesOpen.value = true
  void loadChanges(1)
}
watch(pageSize, () => { if (changesOpen.value) void loadChanges(1) })
watch(() => props.projectId, () => { changesOpen.value = false; changeGeneration++ })
const page = ref(1)
const visibleLines = computed(() => filtered.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value))
// 改了一行、删了几行后重新读取需求，留在原来那一页（超出末页时退到最后一页），不跳回第 1 页；
// 换每页条数、搜索、筛选、排序、视图或项目才回到第 1 页（换项目时需求先清空，页码随之归 1）。
watch(pageSize, () => { page.value = 1 })
watch(() => demand.value.lines, () => { page.value = Math.min(page.value, Math.max(1, Math.ceil(filtered.value.length / pageSize.value))) })
watch([search, brand, unit, partType, shortageOnly, includeUnapproved, overdueOnly, inactiveOnly, unreadyOnly, staleOnly, sortKey, sortAsc, view], () => { page.value = 1 })
watch(() => props.projectId, () => { selected.value = []; demand.value = { lines: [] }; search.value = ''; brand.value = ''; unit.value = ''; partType.value = ''; shortageOnly.value = view.value === 'purchase'; overdueOnly.value = false; inactiveOnly.value = false; unreadyOnly.value = false; staleOnly.value = false; kittingBoardOpen.value = false; projectContext.value = null })
let generation = 0
async function load() {
  // 破坏性勾选不跨数据刷新；采购勾选在读到新需求后按行剔除（见下）。
  deletionSelection.value = []
  maintainSelection.value = []
  const id = ++generation
  deletionLoading.value = true
  // 重新读取前清掉上次失败的提示，刷新成功后不再顶着旧错误显示新数据。
  error.value = ''
  try {
    const result = await read(`/business/projects/${props.projectId}/demand/`)
    if (id === generation) {
      demand.value = result
      // 收集型勾选只剔除已不存在、已停用或不再缺料的行，其余保留。
      selected.value = selected.value.filter(key => result.lines.some((line: Row) => line.bom_line === key && eligible(line)))
    }
  } catch (e) {
    if (id === generation) error.value = message(e)
  } finally { if (id === generation) deletionLoading.value = false }
}
watch(
  () => [props.projectId, props.revision],
  () => {
    if (importOpen.value) command.value = null
    closeImport()
    void load()
  },
  { immediate: true },
)
async function start() {
  error.value = ''
  try {
    command.value = await bomCommand(props.projectId)
  } catch (e) {
    error.value = message(e)
  }
}
// 行内直接改一条、替换物料或移除一条，不必再切到另一张「BOM 明细」表；提交仍走修订、替换与移除接口。
async function rowAction(line: Row, name: string) {
  error.value = ''
  try { command.value = await actionCommand('bom', { ...line, id: line.bom_line, project: props.projectId }, name) }
  catch (e) { error.value = message(e) }
}
// 实物在库房、系统里没有的缺料行：直接登记库存，缺料随之扣减。
const canRegister = (line: Row) => stockRegistrar() && Number(line.shortage) > 0 && !inactive(line) && ['draft', 'quoted', 'active', 'delivering', 'warranty'].includes(props.status || '')
async function registerStock(line: Row) {
  error.value = ''
  try { command.value = await registerStockCommand(line) }
  catch (e) { error.value = message(e) }
}
const stockCovered = (line: Row) => line.kitting_status === 'ready' && Number(line.available) > 0
const canRemark = computed(() => (canEdit.value || permission.buyer() || warehouse()) && ['draft', 'quoted', 'active', 'delivering', 'warranty'].includes(props.status || ''))
const contested = (line: Row) => Number(line.other_demand) > 0
function batchRevise(kind: 'date' | 'unit') {
  if (!maintainSelection.value.length) return
  command.value = batchReviseCommand(props.projectId, demand.value.revision, maintainSelection.value, kind, unitNames(demand.value.lines))
}
function batchRemove() { if (maintainSelection.value.length) command.value = batchRemoveCommand(props.projectId, maintainSelection.value) }
function batchCommand(name: string) {
  if (name === 'date' || name === 'unit') batchRevise(name)
  else if (name === 'remove') batchRemove()
  else if (name === 'all') maintain.replace(filtered.value)
  else maintainSelection.value = []
}
function openClone() {
  command.value = {
    title: '从历史项目克隆 BOM',
    path: `/business/projects/${props.projectId}/clone-bom/`,
    fields: [
      { key: 'source_project', label: '源项目（选择已有 BOM 的项目）', type: 'select', remotePath: '/business/projects/', remoteFilter: (p: Row) => p.id !== props.projectId },
      { key: 'multiplier', label: '数量倍数', initial: '1', numeric: { scale: 3, min: 0.001, max: 1000 }, hint: '如二期做 2 台同款设备填 2；同物料同单元会自动合并累加。' },
      { key: 'unit_prefix', label: '单元名称前缀（选填）', optional: true, placeholder: '如：二期-' },
      { key: 'skip_inactive', label: '自动跳过已停用物料', type: 'boolean', optional: true, initial: true },
      { key: 'reason', label: '克隆说明（选填）', optional: true, placeholder: '选填；留空自动记录来源项目编号' },
    ],
    initial: { multiplier: '1', skip_inactive: true },
    prepare: data => ({ ...data, expected_revision: demand.value.revision }),
    notice: { type: 'info', text: '仅可从本人有权访问的历史项目克隆 BOM；不会覆盖或删除本项目已有 BOM 行。' },
  }
}
function more(name: string) {
  if (name === 'impact') void inspectImpact()
  else if (name === 'clone') openClone()
  else if (name === 'changes') openChanges()
  else if (name === 'refresh') void load()
  else if (name === 'deleted') deletionHistory.value = true
}
async function openImport() {
  closeImport()
  importOpen.value = true
  const projectId = props.projectId
  try {
    const context = await read(`/business/projects/${projectId}/`)
    if (projectId === props.projectId && importOpen.value) projectContext.value = context
  } catch (e) { if (projectId === props.projectId && importOpen.value) importError.value = message(e) }
}
async function template(format = 'xlsx') {
  try {
    await download('/business/projects/bom-template/', format === 'html' ? 'BOM导入填写说明.html' : `BOM导入模板.${format}`, { file_format: format })
  } catch (e) { importError.value = message(e) }
}
async function revealImportResult() {
  await nextTick()
  if (!preview.value && !importError.value) return
  const result = importResult.value
  const body = result?.closest<HTMLElement>('.el-dialog__body')
  if (!result || !body) return
  // Scroll only the dialog body; the confirmation footer and surrounding page stay in place.
  body.scrollTop += result.getBoundingClientRect().top - body.getBoundingClientRect().top
}
const importSource = ref<File | null>(null)
function importFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (file) return readImport(file)
}
async function readImport(file: File, mapping?: Row) {
  const generation = ++importGeneration
  importSource.value = file
  busy.value = true
  error.value = ''
  importError.value = ''
  mismatch.value = null
  importFilename.value = file.name
  importOpen.value = true
  preview.value = null
  const importingProject = props.projectId
  try {
    const body = new FormData()
    body.append('file', file)
    if (mapping) body.append('mapping', JSON.stringify(mapping))
    const result = await write(
      `/business/projects/${importingProject}/import-preview/`,
      body,
      requestKey(),
    )
    if (generation === importGeneration) preview.value = result
  } catch (e) {
    if (generation === importGeneration) { mismatch.value = templateMismatch(e); importError.value = mismatch.value?.message || message(e) }
  } finally {
    if (generation === importGeneration) {
      busy.value = false
      await revealImportResult()
    }
  }
}
// 「可回导模板」补上品牌列再导回：已有物料原来没有品牌的，按文件补填到物料资料。
// 重复行合并、按型号复用、资料以系统为准都不拦导入，但要人核对：单独列出来，不埋在几百行预览里。
const previewHints = computed(() => (preview.value?.lines || []).flatMap((row: Row) => [
  ...(row.bom_action === 'merged' ? [{ row: row.row, text: `${row.item_name}：与第 ${row.merged_into} 行是同一物料、同一单元，数量 ${qty(row.quantity)} 已并入第 ${row.merged_into} 行` }] : []),
  ...(row.material_hint ? [{ row: row.row, text: `${row.item_name}：${row.material_hint}` }] : []),
  ...(row.revision_hint ? [{ row: row.row, text: `${row.item_name || row.item_code}：${row.revision_hint}` }] : []),
  ...(row.bom_action === 'replace' ? [{ row: row.row, text: `${row.replaces} ${row.replaces_name || ''} 换版为本行物料。${impactText(row.replace_impact)}` }] : []),
]))
const previewBrandFills = computed(() => (preview.value?.lines || []).filter((row: Row) => row.material_action === '沿用已有物料，补填品牌').length)
function confirmImport() {
  if (!preview.value?.can_import) return
  const result = preview.value
  const summary = result.summary || {}
  const materials = summary.new_materials ?? (result.lines || []).filter((row: Row) => row.new_material).length
  const brands = previewBrandFills.value
  const text = `将新增 ${summary.create ?? 0} 行、修改 ${summary.update ?? 0} 行${summary.replace ? `、换版 ${summary.replace} 行` : ''}${summary.unchanged ? `，与现有一致的 ${summary.unchanged} 行跳过` : ''}${summary.merged ? `，${summary.merged} 行重复物料已合并数量` : ''}${result.token ? `，新建物料 ${materials} 个` : ''}${brands ? `，为 ${brands} 行已有物料补填品牌` : ''}。`
  if (result.token) {
    command.value = {
      title: '确认导入 BOM 与物料',
      submitLabel: '确认导入',
      path: `/business/projects/${props.projectId}/bom-import-confirm/`,
      fields: [],
      notice: { type: 'info', text: `${text}${result.note || ''}` },
      prepare: () => ({ token: result.token }),
    }
    return
  }
  command.value = {
    title: '确认导入 BOM',
    submitLabel: '确认导入',
    path: `/business/projects/${props.projectId}/revise-bom/`,
    previewPath: `/business/projects/${props.projectId}/bom-change-preview/`,
    fields: [],
    notice: { type: 'info', text },
    prepare: () => ({
      expected_revision: result.expected_revision,
      lines: result.lines.filter((r: Row) => !['unchanged', 'merged'].includes(r.bom_action)).map((r: Row) => ({
        item: r.item,
        quantity: r.quantity,
        change_note: r.change_note,
        assembly_unit: r.assembly_unit,
        ...Object.fromEntries(['required_date', 'application_date', 'applicant'].filter(key => key in r).map(key => [key, r[key]])),
      })),
    }),
  }
}
function saved() {
  // 不整体清空采购勾选：随后的重新读取按行剔除已不可选的行（load）。
  closeImport()
  partsVersion.value += 1
  // 父页面收到 changed 会递增 revision 并触发重新读取；这里再读一次就是同一份需求重复请求。
  if (props.revision === undefined) void load()
  emit('changed')
}
</script>
<template>
  <BOMPurchasePicker v-if="pickingBom && canPurchase" :project-id="projectId" :initial-selection="selected" :shortage-only="shortageOnly" @close="closePurchase" @saved="savedPurchase" />
  <section v-else class="panel bom-demand-panel" aria-label="BOM 缺料需求">
    <!-- 桌面一行：标题、视图切换（说明在「?」悬停提示里）、工具栏；手机工具栏在上、视图切换另起一行。 -->
    <header class="panel-heading bom-panel-heading">
      <h2 class="bom-panel-title">BOM 与缺料</h2>
      <div class="bom-view-switch" role="group" aria-label="BOM 工作视图">
        <label><input v-model="view" type="radio" value="prepare" @change="markViewTouched" />维护用料</label>
        <label><input v-model="view" type="radio" value="purchase" @change="markViewTouched" />缺料下单</label>
        <button v-if="mobile" type="button" class="bom-help-toggle" :aria-expanded="helpOpen" @click="helpOpen = !helpOpen">说明 {{ helpOpen ? '▴' : '▾' }}</button>
        <el-tooltip v-else :content="viewHelp" placement="bottom-start" popper-class="bom-help-popper"><button type="button" class="bom-help-icon" :aria-label="`视图说明：${viewHelp}`">?</button></el-tooltip>
        <small v-if="mobile && helpOpen" class="muted">{{ viewHelp }}</small>
      </div>
      <div class="toolbar">
        <el-button v-if="canMaintain && view === 'prepare'" type="primary" :disabled="busy" @click="start">维护 BOM</el-button>
        <el-button v-if="canMaintain" :disabled="busy" @click="openImport">导入 BOM</el-button>
        <el-button v-if="canMaintain" :disabled="busy" @click="openClone">克隆历史 BOM</el-button>
        <el-button v-if="canMaintain" :disabled="busy" @click="unitTemplatesOpen = true">标准单元库</el-button>
        <el-button v-if="canMaintain && demand.has_quote_bom" :loading="importingQuoteBom" :disabled="busy" @click="importQuoteBom">导入报价估算 BOM</el-button>
        <el-button v-if="stockReader()" :disabled="busy" @click="staleDrawer = true">查呆滞料</el-button>
        <router-link v-if="canIssue" class="el-button bom-issue-link" :to="{ path: '/inventory', query: { project: String(projectId), issue: 'bom' } }">按 BOM 领料</router-link>
        <el-dropdown :disabled="busy || deletionLoading || exporting || (!filtered.length && !exportSelection.length)" @command="exportRows">
          <el-button aria-label="导出BOM" :loading="exporting" :disabled="busy || deletionLoading || (!filtered.length && !exportSelection.length)">导出<span class="export-scope-label">（{{ exportSelection.length ? `已选 ${exportSelection.length} 项` : `筛选结果 ${filtered.length} 项` }}）</span> ▾</el-button>
          <template #dropdown><el-dropdown-menu>
            <template v-if="exportSelection.length">
              <el-dropdown-item command="selected:xlsx">已选 {{ exportSelection.length }} 项 · Excel</el-dropdown-item>
              <el-dropdown-item command="selected:csv">已选 {{ exportSelection.length }} 项 · CSV</el-dropdown-item>
            </template>
            <el-dropdown-item command="filtered:xlsx" :divided="Boolean(exportSelection.length)" :disabled="!filtered.length">筛选结果 {{ filtered.length }} 项 · Excel</el-dropdown-item>
            <el-dropdown-item command="filtered:csv" :disabled="!filtered.length">筛选结果 {{ filtered.length }} 项 · CSV</el-dropdown-item>
            <el-dropdown-item v-if="canMaintain" :command="`${exportSelection.length ? 'selected' : 'filtered'}:xlsx:import`" divided>可回导模板 · Excel（{{ exportSelection.length || filtered.length }} 项，改完直接导入）</el-dropdown-item>
          </el-dropdown-menu></template>
        </el-dropdown>
        <el-button v-if="!mobile" :aria-pressed="fullColumns" :aria-label="fullColumns ? '收起完整列' : '展开完整列（图号、品牌等）'" :title="fullColumns ? undefined : '加列显示图号、图档版本、品牌、申请人、变更说明等'" @click="fullColumns = !fullColumns">{{ fullColumns ? '收起完整列' : '展开完整列' }}</el-button>
        <el-button v-if="deletionAllowed" :type="batchMode ? 'primary' : undefined" :plain="batchMode" :aria-pressed="batchMode" :disabled="busy" @click="setBatchMode(!batchMode)">{{ batchMode ? '退出批量删除' : '批量删除（管理员）' }}</el-button>
        <el-button v-if="batchVisible" type="danger" plain :disabled="busy || deletionLoading || !deletionSelection.length" @click="openDeletion(deletionSelection)">批量删除{{ deletionSelection.length ? `（${deletionSelection.length}）` : '' }}</el-button>
        <el-dropdown trigger="click" :persistent="false" @command="more">
          <el-button aria-label="更多BOM操作">更多 ▾</el-button>
          <template #dropdown><el-dropdown-menu>
            <el-dropdown-item command="changes">变更记录</el-dropdown-item>
            <el-dropdown-item v-if="canMaintain" command="impact">变更影响与处理</el-dropdown-item>
            <el-dropdown-item command="refresh">刷新需求</el-dropdown-item>
            <el-dropdown-item v-if="batchVisible" command="deleted" :disabled="busy">已删除记录</el-dropdown-item>
          </el-dropdown-menu></template>
        </el-dropdown>
      </div>
    </header>
    <div v-if="demand.kitting && demand.kitting.total_lines > 0" class="bom-kitting-bar" role="status" aria-label="物理齐套概览">
      <span>真实物理齐套率 <strong>{{ demand.kitting.kitting_pct }}%</strong>（{{ demand.kitting.ready_lines }}/{{ demand.kitting.total_lines }} 行已领或合格在库，不含在途与待检）</span>
      <span v-if="demand.kitting.ready_units > 0" class="kitting-ready-pill">可开装 {{ demand.kitting.ready_units }} 个单元</span>
      <span v-if="demand.kitting.almost_ready_units > 0" class="kitting-almost-pill">差 ≤3 项可开装 {{ demand.kitting.almost_ready_units }} 个单元</span>
      <span v-if="demand.kitting.quarantine_lines > 0" class="unapproved-inline">待检隔离 {{ demand.kitting.quarantine_lines }} 行</span>
      <span v-if="demand.kitting.mismatch_lines > 0" class="overdue-count">采购交期晚于需求 {{ demand.kitting.mismatch_lines }} 行</span>
      <button v-if="kittingUnits.length" type="button" class="bom-link-button kitting-board-toggle" :aria-expanded="kittingBoardOpen" @click="kittingBoardOpen = !kittingBoardOpen">{{ kittingBoardOpen ? '收起单元齐套看板 ▴' : '单元齐套与卡脖子清单 ▾' }}</button>
    </div>
    <section v-if="kittingBoardOpen && kittingUnits.length" class="bom-kitting-board" aria-label="单元齐套与卡脖子看板">
      <article v-for="item in kittingUnits" :key="item.assembly_unit" class="kitting-unit-card" :class="{ 'is-ready': item.can_assemble, 'is-almost': item.almost_ready }">
        <header class="kitting-unit-head">
          <strong>{{ item.assembly_unit }}</strong>
          <el-tag size="small" :type="item.can_assemble ? 'success' : item.almost_ready ? 'warning' : 'danger'">
            {{ item.can_assemble ? '可开装' : item.almost_ready ? `差 ${item.missing_lines} 项可开装` : `差 ${item.missing_lines} 项` }}
          </el-tag>
        </header>
        <div class="kitting-unit-meter">
          <div class="kitting-unit-track"><span :style="{ width: `${Math.min(100, Math.max(0, Number(item.kitting_pct || 0)))}%` }" /></div>
          <small>{{ item.kitting_pct }}%（{{ item.ready_lines }}/{{ item.total_lines }}）</small>
        </div>
        <ul v-if="item.bottlenecks?.length" class="kitting-bottlenecks">
          <li v-for="b in item.bottlenecks" :key="b.bom_line">
            <span class="kitting-b-name" :title="[b.item_code, b.item_name, b.specification].filter(Boolean).join(' · ')">{{ b.item_name }}</span>
            <span class="kitting-b-meta">
              <em :class="b.kitting_status === 'shortage' || b.date_mismatch ? 'is-risk' : 'is-warn'">
                {{ b.kitting_status === 'shortage' ? `缺 ${qty(b.shortage)}` : b.date_mismatch ? `交期晚于需求（${b.promised_due_date}）` : b.kitting_status === 'quarantine' ? `待检 ${qty(b.pending_quantity)}` : bottleneckStatusLabel[b.kitting_status] || b.kitting_status }}
              </em>
              <em v-if="b.stale_quantity" class="is-stale">呆滞 {{ qty(b.stale_quantity) }}</em>
            </span>
          </li>
        </ul>
        <p v-else class="kitting-unit-ready-note">全部用料已领出或合格在库，可直接安排装配领料。</p>
        <footer class="kitting-unit-foot">
          <button type="button" class="bom-link-button" @click="focusUnitBottlenecks(item.assembly_unit, !item.can_assemble)">{{ item.can_assemble ? '查看本单元明细' : `筛出未齐套 ${item.missing_lines} 行` }}</button>
        </footer>
      </article>
    </section>
    <div v-if="unitSummary.length > 1" class="bom-unit-summary" role="group" aria-label="单元齐套概览">
      <button v-for="group in unitSummary" :key="group.unit" type="button" class="bom-unit-chip" :class="{ active: unit === group.unit, 'is-ready': group.hasKitting && group.ready === group.rows }" :aria-pressed="unit === group.unit" @click="unit = unit === group.unit ? '' : group.unit"><strong>{{ unitLabel(group.unit) }}</strong><small><span class="bom-unit-rows">{{ group.rows }} 行 · </span><template v-if="group.hasKitting"><span v-if="group.ready === group.rows" class="kitting-ready-text">可开装</span><template v-else>齐套 {{ Math.round(group.ready / group.rows * 100) }}%</template> · </template><span :class="{ 'shortage-number': group.short }">缺 {{ group.short }}</span><template v-if="group.mismatch"> · <span class="overdue-count">交期冲突 {{ group.mismatch }}</span></template><template v-else-if="group.overdue"> · <span class="overdue-count">逾期 {{ group.overdue }}</span></template></small></button>
    </div>
    <p v-if="staleReusableCount" class="bom-stale-note" role="status" aria-label="呆滞料复用提醒">
      <el-tag size="small" type="warning">呆滞料可复用</el-tag>
      <span>本项目有 <strong>{{ staleReusableCount }}</strong> 行物料在库房有 90 天以上呆滞余料，建议设计/采购优先确认领用消耗。</span>
      <button type="button" class="bom-link-button" :aria-pressed="staleOnly" @click="staleOnly = !staleOnly">{{ staleOnly ? '显示全部' : '只看有呆滞料的行' }}</button>
      <button v-if="stockReader()" type="button" class="bom-link-button" @click="staleDrawer = true">打开呆滞料池</button>
    </p>
    <p v-if="inactiveCount" class="bom-inactive-note" role="status"><el-tag size="small" type="info">已停用</el-tag><span>{{ view === 'purchase' ? `${inactiveCount} 行物料已停用，不能采购；请联系工程师在 BOM 里替换为在用物料。` : `${inactiveCount} 行物料已停用，不能修改数量或采购；请在行尾「操作」用「替换物料」换成在用物料，或移除。` }}</span><button type="button" class="bom-link-button" :aria-pressed="inactiveOnly" @click="inactiveOnly = !inactiveOnly">{{ inactiveOnly ? '显示全部' : '只看这些行' }}</button></p>
    <BOMRevisionPanel v-if="demand.revision_changes" :project-id="projectId" :refresh="(revision ?? 0) + partsVersion" :can-edit-bom="canEditBom" :can-edit-purchase="canEditPurchase" :status="status" @command="value => { command = value }" />
    <div class="bom-demand-filters">
      <label class="bom-search"><span class="visually-hidden">搜索物料</span><input v-model="search" aria-label="搜索 BOM 物料" placeholder="编码、名称、规格、图号、品牌" /></label>
      <el-button @click="resetFilters">重置</el-button>
      <el-button v-if="mobile" class="bom-filter-toggle" :aria-expanded="filtersOpen" :aria-controls="filterId" @click="filtersOpen = !filtersOpen">筛选{{ activeFilters ? ` · ${activeFilters}` : '' }} {{ filtersOpen ? '▴' : '▾' }}</el-button>
      <div :id="filterId" class="bom-filter-group" :class="{ 'is-collapsed': mobile && !filtersOpen }">
        <label><span class="visually-hidden">品牌</span><select v-model="brand" aria-label="筛选品牌"><option value="">全部品牌</option><option v-for="value in options('brand')" :key="value">{{ value }}</option></select></label><label><span class="visually-hidden">单元</span><select v-model="unit" aria-label="筛选单元"><option value="">全部单元</option><option v-for="value in options('assembly_unit')" :key="value">{{ value }}</option><option v-if="demand.lines.some((line: Row) => !line.assembly_unit)" :value="UNASSIGNED">未分单元</option></select></label><label><span class="visually-hidden">类别</span><select v-model="partType" aria-label="筛选类别"><option value="">全部类别</option><option v-for="(label, value) in partTypes" :key="value" :value="value">{{ label }}</option></select></label>
        <label v-if="mobile"><span class="visually-hidden">排序</span><select v-model="sortKey" aria-label="排序方式" @change="sortAsc = true"><option value="unit">按单元</option><option value="required_date">按需求日期</option><option value="shortage">按缺料（多的在前）</option></select></label>
        <label class="shortage-toggle"><input v-model="shortageOnly" type="checkbox" />仅看缺料</label><label v-if="shortageOnly" class="shortage-toggle" title="草稿或待批准的采购已扣减缺料，勾选后这些行仍留在列表里"><input v-model="includeUnapproved" type="checkbox" />含待批采购</label><label class="shortage-toggle"><input v-model="overdueOnly" type="checkbox" />仅看逾期</label><label v-if="unreadyOnly" class="shortage-toggle"><input v-model="unreadyOnly" type="checkbox" />仅看未齐套</label><label v-if="staleReusableCount" class="shortage-toggle"><input v-model="staleOnly" type="checkbox" />有呆滞料</label>
      </div>
    </div>
    <div v-if="batchVisible" class="bom-batch-selection" role="group" aria-label="BOM批量选择">
      <span>已选 <strong>{{ deletionSelection.length }}</strong> 项（跨页保留），每批最多 {{ deletionMax }} 项</span>
      <el-button :disabled="busy || deletionLoading || !filtered.length" @click="batch.replace(filtered)">{{ filtered.length > deletionMax ? '选择筛选结果前' + deletionMax + '项（跨页）' : '全选筛选结果（' + filtered.length + '项，跨页）' }}</el-button>
      <el-button text :disabled="busy || deletionLoading || !deletionSelection.length" @click="deletionSelection = []">清空选择</el-button>
    </div>
    <div v-if="maintainVisible && filtered.length && maintainSelection.length" class="bom-batch-selection" role="group" aria-label="BOM批量修订">
      <span>已选 <strong>{{ maintainSelection.length }}</strong> 行（跨页保留）</span>
      <el-button v-if="!mobile" :disabled="busy || deletionLoading" @click="maintain.replace(filtered)">选择筛选结果（{{ Math.min(filtered.length, maintainMax) }} 行）</el-button>
      <el-dropdown v-if="mobile && maintainSelection.length" trigger="click" :persistent="false" @command="batchCommand">
        <el-button type="primary" plain :disabled="busy">批量操作 ▾</el-button>
        <template #dropdown><el-dropdown-menu><el-dropdown-item command="all" :disabled="deletionLoading">选择筛选结果（{{ Math.min(filtered.length, maintainMax) }} 行）</el-dropdown-item><el-dropdown-item command="date" divided>批量改需求日期</el-dropdown-item><el-dropdown-item command="unit">批量改单元</el-dropdown-item><el-dropdown-item command="remove">批量移除</el-dropdown-item><el-dropdown-item command="clear" divided>清空选择</el-dropdown-item></el-dropdown-menu></template>
      </el-dropdown>
      <template v-else>
        <el-button :disabled="busy" @click="batchRevise('date')">批量改需求日期</el-button>
        <el-button :disabled="busy" @click="batchRevise('unit')">批量改单元</el-button>
        <el-button type="danger" plain :disabled="busy" @click="batchRemove">批量移除</el-button>
        <el-button text :disabled="busy" @click="maintainSelection = []">清空选择</el-button>
      </template>
    </div>
    <el-dialog :model-value="Boolean(impact)" title="BOM 变更影响与处理" class="bom-mobile-dialog" width="min(900px, 94vw)" @close="impact = null">
      <template v-if="impact"><p>{{ impact.note }}</p><BusinessTable label="BOM变更影响" :data="impactRows" :numbered="!mobile" :max-height="mobile ? undefined : 360" empty-text="本项目物料都没有已领或在途"><el-table-column v-if="mobile" label="物料"><template #default="{ row }"><strong>{{ row.item_name }}</strong><small class="bom-item-code">{{ row.item_code }}</small><small class="bom-mobile-summary"><span>需求 {{ qty(row.quantity) }} · 已领 {{ qty(row.issued) }} · 在途 {{ qty(row.incoming) }}<template v-if="Number(row.unapproved) > 0">（待批 {{ qty(row.unapproved) }}）</template></span><span>当前最低可改量 <strong>{{ qty(row.minimum) }}</strong></span></small></template></el-table-column><template v-else><el-table-column prop="item_code" label="物料编码" /><el-table-column prop="item_name" label="物料" /><el-table-column prop="quantity" label="需求总量" :formatter="qtyCell" /><el-table-column prop="issued" label="已领" :formatter="qtyCell" /><el-table-column prop="incoming" label="在途（含待批）" :formatter="qtyCell" /><el-table-column prop="unapproved" label="其中待批" :formatter="qtyCell" /><el-table-column prop="minimum" label="当前最低可改量" :formatter="qtyCell" /></template></BusinessTable><p v-if="impactHidden && !impactAll" class="muted">其余 {{ impactHidden }} 种物料没有已领或在途，可直接修改。<el-button link type="primary" @click="impactAll = true">展开全部</el-button></p><template v-if="purchaseReader()"><p v-for="purchase in impact.purchases" :key="purchase.id"><router-link :to="{ path: `/projects/${projectId}`, query: { tab: 'purchases', resource: 'purchases', focus: purchase.id } }" @click="impact = null">{{ purchase.code }}（{{ purchaseStatus[purchase.status] || purchase.status }}）：查看采购并处理未收余量</router-link></p><router-link :to="{ path: '/inventory', query: { section: 'moves', project: projectId } }">查看本项目库存流水，处理未用材料退回</router-link></template><p v-else class="muted">涉及在途采购或领料时，请联系采购和仓库处理原单，再提交 BOM 变更。</p></template>
      <template #footer><el-button @click="impact = null">关闭</el-button></template>
    </el-dialog>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <!-- 列宽按 1280 宽、Windows 常驻滚动条（内容区约 957px）排：采购视图连同「其他项目待领」列、管理员批量删除都不出横向滚动。
         采购视图的单位并进需求数量、需求日期收窄（逾期提示可折到第二行），让「备注」在 1280 宽也看得到；单元名超长时省略、悬停看全名。 -->
    <BusinessTable label="BOM" :numbered="!mobile" :number-width="48" :row-offset="(page - 1) * pageSize" :max-height="pageSize > 20 && !mobile ? 560 : undefined" class="bom-details-table" :data="visibleLines" row-key="bom_line" :empty-text="shortageOnly ? '当前筛选下没有缺料，可取消仅看缺料查看全部用料' : '尚未维护 BOM'">
      <el-table-column v-if="batchVisible" label="选择" :width="mobile ? 40 : 44" fixed="left">
        <template #header><input type="checkbox" aria-label="选择本页BOM明细" :checked="batch.all(visibleLines)" :indeterminate="batch.some(visibleLines)" :disabled="busy || deletionLoading || !visibleLines.length || (deletionSelection.length >= deletionMax && !batch.all(visibleLines))" @change="batch.togglePage(visibleLines)" /></template>
        <template #default="{ row }"><input type="checkbox" :aria-label="'选择BOM明细 ' + row.item_code + ' ' + (row.assembly_unit || '')" :checked="batch.has(row)" :disabled="busy || deletionLoading || !batch.selectable(row)" @change="batch.toggle(row)" /></template>
      </el-table-column>
      <el-table-column v-if="maintainVisible" label="选择" :width="mobile ? 40 : 44" fixed="left">
        <template #header><input type="checkbox" aria-label="选择本页BOM行" title="勾选后可批量改需求日期、改单元或移除" :checked="maintain.all(visibleLines)" :indeterminate="maintain.some(visibleLines)" :disabled="busy || !visibleLines.length" @change="maintain.togglePage(visibleLines)" /></template>
        <template #default="{ row }"><input type="checkbox" :aria-label="'选择BOM行 ' + row.item_code + ' ' + (row.assembly_unit || '')" :checked="maintain.has(row)" :disabled="busy || !maintain.selectable(row)" @change="maintain.toggle(row)" /></template>
      </el-table-column>
      <el-table-column v-if="purchaseSelecting" :label="mobile ? '' : '选择'" :width="mobile ? 40 : 44" fixed="left"><template #default="{ row }"><input type="checkbox" :aria-label="`选择 ${row.item_code} ${row.assembly_unit || ''}`" :checked="selected.includes(row.bom_line)" :disabled="busy || !eligible(row)" :title="purchaseBlocked(row)" @change="toggle(row, $event)" /></template></el-table-column>
      <el-table-column :label="mobile ? '物料' : '物料名称 / 编码'" :min-width="mobile ? 150 : view === 'purchase' ? 134 : 140" fixed="left"><template #default="{ row }"><strong>{{ row.item_name }}</strong><el-tag v-if="inactive(row)" size="small" type="info" class="bom-inactive-tag" :title="purchaseBlocked(row)">已停用</el-tag><el-tag v-else-if="row.newer_revision" size="small" type="warning" class="bom-inactive-tag" :title="`${newerText(row)}；本项目仍用旧版，需要时在「操作 → 升版」换成新版`">有新版 {{ row.newer_revision.drawing_revision || row.newer_revision.code }}</el-tag><el-tag v-if="stockCovered(row)" size="small" :type="contested(row) ? 'warning' : 'success'" class="bom-inactive-tag" :title="contested(row) ? `库存为全公司共享，不预留：另有 ${row.other_projects} 个项目待领 ${qty(row.other_demand)} ${row.unit || ''}，请先核对；归本项目用的尽早领料` : `可用库存 ${qty(row.available)} ${row.unit || ''}，无需下单，可直接领料`">库存满足{{ contested(row) ? ' · 待核对' : '' }}</el-tag><el-tag v-if="staleReusable(row)" size="small" type="warning" class="bom-inactive-tag" :title="staleTooltip(row)">呆滞可用 {{ qty(row.stale_stock.quantity) }}</el-tag><small class="bom-item-code" :class="{ 'is-inline': !mobile }">{{ row.item_code }}</small><a v-if="purchaseLink(row.purchase_url)" class="bom-buy-link" :href="purchaseLink(row.purchase_url)" target="_blank" rel="noopener noreferrer" :title="`在新标签页打开购买链接：${purchaseLink(row.purchase_url)}`" :aria-label="`${row.item_name} 的${linkLabel(purchaseLink(row.purchase_url))}购买链接`" @click.stop>{{ linkLabel(purchaseLink(row.purchase_url)) }} ↗</a>
        <small v-if="cancelledText(row)" class="bom-cancelled-order" :title="cancelledText(row)">{{ cancelledText(row) }}</small>
        <small v-if="mobile && view === 'purchase'" class="bom-mobile-summary"><span><b :class="{ 'shortage-number': Number(row.shortage) > 0 }">缺 {{ qty(row.shortage) }}</b> · <i>在途 {{ qty(approvedIncoming(row)) }}</i><em v-if="unapproved(row) > 0" class="unapproved-inline">（待批 {{ qty(row.unapproved) }}）</em> · <i>可用 {{ qty(row.available) }}</i></span><span>{{ row.assembly_unit || '未分单元' }}<template v-if="row.required_date"> · <i>需 {{ row.required_date }}</i></template><template v-if="row.last_received_date"> · <i>入库 {{ row.last_received_date }}</i></template></span><strong v-if="overdue(row)" :class="Number(row.shortage) > 0 ? 'overdue-flag' : 'overdue-flag pending'">{{ overdue(row) }}</strong><button v-if="canRegister(row)" type="button" class="bom-link-button" @click.stop="registerStock(row)">登记库存</button></small>
        <small v-else-if="mobile" class="bom-mobile-summary"><span>{{ [row.specification, row.assembly_unit || '未分单元'].filter(Boolean).join(' · ') }}</span><span><i>需求 {{ qty(row.quantity) }}{{ row.unit ? ` ${row.unit}` : '' }}</i> · <b :class="{ 'shortage-number': Number(row.shortage) > 0 }">缺 {{ qty(row.shortage) }}</b><template v-if="row.required_date"> · <i>{{ row.required_date }}</i></template></span><strong v-if="overdue(row)" :class="Number(row.shortage) > 0 ? 'overdue-flag' : 'overdue-flag pending'">{{ overdue(row) }}</strong></small>
        <button v-if="mobile && canRemark" type="button" class="bom-link-button bom-remark is-empty" :aria-label="`修改备注 ${row.item_code} ${row.assembly_unit || ''}`" @click.stop="command = remarkCommand(row)">备注：{{ row.remark || '填写' }}</button>
        <small v-else-if="mobile && row.remark" class="bom-mobile-summary">备注：{{ row.remark }}</small>
      </template></el-table-column>
      <template v-if="!mobile">
      <el-table-column v-if="view === 'prepare'" prop="specification" label="规格" min-width="120" />
      <el-table-column prop="assembly_unit" label="单元" :min-width="view === 'purchase' ? 90 : 98" class-name="bom-unit-cell" show-overflow-tooltip><template #header><button type="button" class="sort-header" title="按单元、物料编码排序" @click="sortBy('unit')">单元{{ sortMark('unit') }}</button></template></el-table-column>
      <!-- 采购视图列多，单位并进需求数量，给最后的「备注」列让出宽度。 -->
      <el-table-column prop="quantity" label="需求数量" width="72" align="right"><template #default="{ row }">{{ qty(row.quantity) }}<template v-if="view === 'purchase' && row.unit"> {{ row.unit }}</template></template></el-table-column>
      <el-table-column v-if="view === 'prepare'" prop="unit" label="单位" width="44" />
      <template v-if="view === 'purchase'">
        <el-table-column prop="issued" label="已领" width="64" align="right" :formatter="qtyCell" />
        <el-table-column label="在途" width="76" align="right"><template #default="{ row }">{{ qty(approvedIncoming(row)) }}<small v-if="unapproved(row) > 0" class="unapproved-number" :title="'草稿或待批准的采购 ' + qty(row.unapproved) + '，缺料已扣除，批准后转为在途'">待批 {{ qty(row.unapproved) }}</small><small v-if="Number(row.pending_quantity) > 0" class="unapproved-number" :title="'仓库隔离待检 ' + qty(row.pending_quantity) + '，质检合格后才计入物理齐套'">待检 {{ qty(row.pending_quantity) }}</small></template></el-table-column>
        <el-table-column prop="available" label="可用库存" width="72" align="right" :formatter="qtyCell" />
        <el-table-column label="缺料" width="76" align="right"><template #header><button type="button" class="sort-header" title="缺料多的排前" @click="sortBy('shortage')">缺料{{ sortMark('shortage') }}</button></template><template #default="{ row }"><strong :class="Number(row.shortage) > 0 ? 'shortage-number' : 'muted'">{{ qty(row.shortage) }}</strong><button v-if="Number(row.shortage) > 0 && row.item" type="button" class="bom-link-button bom-borrow-link" @click.stop="borrowingItemId = Number(row.item)">借调/替代</button><button v-if="canRegister(row)" type="button" class="bom-link-button bom-borrow-link" title="库房有实物、系统里没有时登记，登记后缺料自动扣减" @click.stop="registerStock(row)">登记库存</button></template></el-table-column>
      </template>
      <el-table-column v-if="(view === 'purchase' && showOtherDemand) || fullColumns" label="其他项目待领" min-width="100" align="right" class-name="bom-nowrap-cell"><template #default="{ row }"><span v-if="Number(row.other_demand) > 0" :class="Number(row.available) > 0 ? 'contested-number' : 'muted'">{{ qty(row.other_demand) }}<small> · {{ row.other_projects }} 个项目</small></span><span v-else class="muted">—</span></template></el-table-column>
      <el-table-column label="需求日期" :min-width="view === 'purchase' ? 100 : 145"><template #header><button type="button" class="sort-header" title="按最晚下单日排（需求日期 − 采购周期），早的排前" @click="sortBy('required_date')">需求日期{{ sortMark('required_date') }}</button></template><template #default="{ row }"><span v-if="overdue(row)" class="overdue-cell">{{ row.required_date }}<strong :class="Number(row.shortage) > 0 ? 'overdue-flag' : 'overdue-flag pending'">{{ overdue(row) }}</strong></span><span v-else>{{ row.required_date }}</span><small v-if="row.date_mismatch" class="overdue-flag" :title="`采购承诺交期 ${row.promised_due_date} 晚于需求日期 ${row.required_date}`">采 {{ row.promised_due_date }} 晚于需求</small><small v-if="row.order_urgency === 'overdue' || row.order_urgency === 'soon'" :class="row.order_urgency === 'overdue' ? 'overdue-flag' : 'order-soon-flag'" :title="`物料采购周期 ${row.lead_days} 天：需求日期 ${row.required_date} 前到货须在 ${row.order_by} 前下单`">{{ row.order_urgency === 'overdue' ? `应于 ${row.order_by} 前下单` : `最晚 ${row.order_by} 下单` }}</small></template></el-table-column>
      <template v-if="fullColumns">
        <el-table-column v-if="view === 'purchase'" prop="specification" label="规格" min-width="140" />
        <el-table-column prop="drawing_number" label="图号" min-width="150" /><el-table-column prop="drawing_revision" label="图档版本" min-width="90" />
        <el-table-column label="产品编码类别" min-width="125"><template #default="{ row }">{{ productCategories[row.product_category] || '未分类' }}</template></el-table-column>
        <el-table-column prop="application_date" label="申请日期" min-width="110" /><el-table-column prop="applicant" label="申请人" min-width="100" />
        <el-table-column prop="brand" label="品牌" min-width="95" /><el-table-column label="物料类别" min-width="100"><template #default="{ row }">{{ partTypeLabel(row.part_type) }}</template></el-table-column>
        <el-table-column label="变更说明" min-width="170"><template #default="{ row }"><span v-if="cancelledText(row)" class="bom-cancelled-order is-full">{{ cancelledText(row) }}</span>{{ row.change_note }}</template></el-table-column>
        <template v-if="view === 'prepare'"><el-table-column prop="issued" label="已领" :formatter="qtyCell" /><el-table-column prop="incoming" label="在途（含待批）" min-width="110" :formatter="qtyCell" /><el-table-column prop="available" label="可用库存" :formatter="qtyCell" /><el-table-column prop="shortage" label="缺料" :formatter="qtyCell" /></template>
        <!-- 本项目采购最近一次合格入库的日期（反审冲回的不算）；没有采购到货写「—」。 -->
        <el-table-column label="本项目最近入库" min-width="120"><template #default="{ row }">{{ row.last_received_date || '—' }}</template></el-table-column>
      </template>
      <!-- 备注始终是最后一列数据（维护视图右侧固定的「操作」除外），点一下即可修改。 -->
      <el-table-column label="备注" :min-width="view === 'purchase' ? 80 : 96" class-name="bom-remark-cell"><template #default="{ row }"><button v-if="canRemark" type="button" class="bom-link-button bom-remark" :class="{ 'is-empty': !row.remark }" :title="row.remark || '填写备注'" :aria-label="`修改备注 ${row.item_code} ${row.assembly_unit || ''}`" @click.stop="command = remarkCommand(row)">{{ row.remark || '填写' }}</button><span v-else :title="row.remark">{{ row.remark || '—' }}</span></template></el-table-column>
      </template>
      <el-table-column v-if="view === 'prepare' && (batchVisible || canMaintain)" label="操作" :width="mobile ? 76 : batchVisible && canMaintain ? 150 : 96" fixed="right"><template #default="{ row }"><div class="row-actions">
        <el-dropdown v-if="canMaintain && view === 'prepare'" trigger="click" :persistent="false" @command="(name: string) => rowAction(row, String(name))">
          <el-button size="small" :disabled="busy">操作 ▾</el-button>
          <template #dropdown><el-dropdown-menu><el-dropdown-item command="修改此行" :disabled="inactive(row)">{{ inactive(row) ? '修改此行（物料已停用，请替换）' : '修改此行' }}</el-dropdown-item><el-dropdown-item v-if="row.drawing_number" command="升版">{{ row.newer_revision ? `升版（换成已有 ${row.newer_revision.drawing_revision || row.newer_revision.code} 版）` : '升版' }}</el-dropdown-item><el-dropdown-item command="替换物料">替换物料</el-dropdown-item><el-dropdown-item v-if="!batchVisible" command="移除">移除</el-dropdown-item></el-dropdown-menu></template>
        </el-dropdown>
        <el-button v-if="batchVisible" type="danger" text size="small" :disabled="busy || deletionLoading" @click="openDeletion([row])">删除</el-button>
      </div></template></el-table-column>
    </BusinessTable>
    <el-dialog v-if="staleDrawer" :model-value="true" title="呆滞料与共享余料查询（设计/备料优先复用）" width="min(920px, 94vw)" @close="staleDrawer = false">
      <StaleStockPanel compact />
      <template #footer><el-button @click="staleDrawer = false">关闭</el-button></template>
    </el-dialog>
    <UnitTemplateDialog v-model="unitTemplatesOpen" :project-id="projectId" :revision="demand.revision" :units="projectUnits" @imported="saved" />
    <BOMBorrowingDialog :project-id="projectId" :item-id="borrowingItemId" @close="borrowingItemId = null" />
    <el-dialog v-if="changesOpen" :model-value="true" title="BOM 变更记录" class="bom-change-dialog bom-mobile-dialog" width="min(1100px, 94vw)" top="6vh" @update:model-value="changesOpen = false">
      <form class="bom-demand-filters" aria-label="筛选变更记录" @submit.prevent="loadChanges(1)">
        <label>物料或单元<input v-model="changeSearch" aria-label="搜索变更记录" placeholder="编码、名称或单元" /></label>
        <label>起始日期<input v-model="changeStart" type="date" aria-label="变更起始日期" /></label>
        <label>截止日期<input v-model="changeEnd" type="date" aria-label="变更截止日期" /></label>
        <el-button native-type="submit" :loading="changeLoading">查询</el-button>
        <el-button :disabled="changeLoading" @click="resetChanges">重置</el-button>
      </form>
      <el-alert v-if="changeError" :title="changeError" type="error" :closable="false" role="alert" />
      <BusinessTable label="BOM变更记录" :data="changeRows" :numbered="!mobile" :row-offset="(changePage - 1) * pageSize" :max-height="mobile ? undefined : 420" :empty-text="changeLoading ? '正在加载……' : '暂无变更记录'">
        <el-table-column v-if="mobile" label="变更"><template #default="{ row }"><span class="bom-change-head"><el-tag size="small" :type="row.action === 'remove' ? 'danger' : row.action === 'create' ? 'warning' : 'info'">{{ changeActions[row.action] || row.action }}</el-tag><strong>{{ row.item_name }}</strong></span><small class="bom-item-code">{{ row.item_code }} · {{ row.assembly_unit || '未分单元' }}</small><small class="bom-mobile-summary"><span>数量 {{ row.before ?? '—' }} → {{ row.after ?? '移除' }}</span><span>{{ dateTimeText(row.created_at) }} · {{ row.actor }}</span><span>{{ row.reason || '—' }}</span><span v-for="detail in row.details" :key="detail">{{ detail }}</span></small></template></el-table-column>
        <template v-else>
        <el-table-column label="时间" width="140"><template #default="{ row }">{{ dateTimeText(row.created_at) }}</template></el-table-column>
        <el-table-column prop="actor" label="操作人" width="96" />
        <el-table-column label="动作" width="70"><template #default="{ row }"><el-tag size="small" :type="row.action === 'remove' ? 'danger' : row.action === 'create' ? 'warning' : 'info'">{{ changeActions[row.action] || row.action }}</el-tag></template></el-table-column>
        <el-table-column label="物料" min-width="170"><template #default="{ row }"><strong>{{ row.item_name }}</strong><small class="bom-item-code">{{ row.item_code }}</small></template></el-table-column>
        <el-table-column label="单元" min-width="110"><template #default="{ row }">{{ row.assembly_unit || '未分单元' }}</template></el-table-column>
        <el-table-column label="数量 改前 → 改后" min-width="130"><template #default="{ row }">{{ row.before ?? '—' }} → {{ row.after ?? '移除' }}</template></el-table-column>
        <el-table-column label="说明" min-width="220"><template #default="{ row }">{{ row.reason || '—' }}<small v-for="detail in row.details" :key="detail" class="bom-item-code">{{ detail }}</small></template></el-table-column>
        </template>
      </BusinessTable>
      <ListPagination :page="changePage" :total="changeTotal" @change="loadChanges" />
      <template #footer><el-button @click="changesOpen = false">关闭</el-button></template>
    </el-dialog>
    <RecordDeletionDialog v-if="deletionAllowed && (deleting || deletionHistory)" resource="bom" title="BOM明细" :rows="deleting || undefined" :project-id="projectId" :show-original="false" @close="deleting = null; deletionHistory = false" @saved="saved" />
    <p class="muted bom-export-scope" role="status" aria-label="BOM导出范围">当前筛选 {{ filtered.length }} 项，导出包含所有分页。<template v-if="exportSelection.length">已选 {{ exportSelection.length }} 项，可单独导出已选项。</template><strong v-if="hiddenSelectionCount">其中 {{ hiddenSelectionCount }} 项在当前筛选外；只需当前类别时请选择“筛选结果”导出。</strong></p>
    <ListPagination :page="page" :total="filtered.length" @change="page = $event" />
    <footer v-if="purchaseSelecting" class="bom-selection-bar"><span>已选 <strong>{{ selected.length }}</strong> 项</span><el-button :aria-label="mobile ? '全选筛选结果' : undefined" :disabled="busy" @click="selectFiltered">{{ mobile ? '全选' : '全选筛选结果' }}</el-button><el-button :aria-label="mobile ? '清空选择' : undefined" :disabled="busy || !selected.length" text @click="selected = []">{{ mobile ? '清空' : '清空选择' }}</el-button><el-button ref="selectionTrigger" type="primary" :loading="busy" @click="purchase">从 BOM 多选下单</el-button></footer>
    <el-dialog v-if="importOpen && !command" :model-value="true" title="导入BOM" class="bom-import-dialog" width="min(1200px, 94vw)" top="4vh" :close-on-click-modal="false" @update:model-value="closeImport" @opened="revealImportResult">
      <div class="import-preview" :aria-busy="busy">
        <p><strong>目标项目：{{ projectContext?.name ? `${projectContext.name}（${projectContext.code}）` : '当前页面所选项目' }}</strong> · 用于编制或修订本项目用料。预览不会保存业务数据。</p>
        <ol class="bom-import-steps">
          <li v-if="preview" class="bom-import-step-done"><details><summary>下载并填写模板（需要时可重新下载）</summary><div class="toolbar"><el-button :disabled="busy" @click="template()">下载 Excel 模板</el-button><el-button :disabled="busy" @click="template('html')">下载填写说明</el-button><el-button :disabled="busy" @click="template('csv')">下载 CSV 模板</el-button></div></details></li>
          <li v-else><strong>下载并填写模板</strong><div class="toolbar"><el-button :disabled="busy" @click="template()">下载 Excel 模板</el-button><el-button :disabled="busy" @click="template('html')">下载填写说明</el-button><details><summary>更多格式</summary><el-button :disabled="busy" @click="template('csv')">下载 CSV 模板</el-button></details></div>
            <details class="import-help"><summary>导入模板填写说明</summary><p>改现有 BOM 时，可在列表「导出 ▾」里选「可回导模板」，改数量后只给改过的行写变更说明，未改动的行会自动跳过。Excel 模板自带“填写说明”页和表头提示。产品编码类别、标准/非标可下拉选择，单位可选择或手填；缺少必填内容会标红。已有物料填写编码，后方资料可留空，名称等与系统不同时按系统资料为准并提示；新物料可填自编编码，并填写名称、完整型号和单位；编码留空时还须选择产品编码类别自动生成，有图件再填图号。型号按厂家确认原文保存，不自动补全。完全相同物料可复用；规格、品牌、单位相同而名称不同的也按同一物料复用并在预览提示（品牌栏填淘宝等购买渠道时需人工确认），多重匹配须明确编码。同物料同单元的重复行合并数量。需求、单元和申请信息按项目填写，已有 BOM 修改须填写变更说明。旧版模板仍可使用。</p></details>
          </li>
          <li><strong>上传并检查问题</strong><label class="file-button">{{ preview ? '重新选择文件并预览' : '选择文件并预览' }}<input type="file" accept=".csv,.xlsx,.xls,.txt,.pdf,.docx,.jpg,.jpeg,.png" :disabled="busy" @change="importFile" /></label><p class="muted">设计软件或客户给的其他格式也可以上传：启用 AI 识别后会认出每一列，核对后再导入。</p></li>
          <li><strong>核对后确认导入</strong> · 任一行失败整批不保存，修正后重新上传。</li>
        </ol>
        <p v-if="importFilename" class="import-filename">文件：{{ importFilename }}</p>
        <div ref="importResult" class="bom-import-result">
          <p v-if="busy" role="status">正在读取文件并校验物料，请稍候……</p>
          <el-alert v-if="importError" :title="importError" type="error" :closable="false" role="alert" />
          <p v-if="mismatch"><router-link v-if="destination" :to="destination" @click="closeImport">前往{{ mismatch.title }}导入入口</router-link><span v-else>请联系具备相应权限的同事，在{{ mismatch.entry }}操作。</span> 切换后请重新选择文件。</p>
          <template v-if="preview">
            <ImportColumns v-if="preview.recognized" :recognized="preview.recognized" :busy="busy" @submit="importSource && readImport(importSource, $event)" />
            <p role="status">{{ preview.can_import ? `校验通过，共 ${preview.lines.length} 条明细。请核对后确认导入。` : '校验未通过，尚未导入任何数据。请按文件行号修改后重新上传。' }}</p>
            <p v-if="preview.summary" class="bom-import-summary">新增 <strong>{{ preview.summary.create }}</strong> 行、修改 <strong>{{ preview.summary.update }}</strong> 行、不变 <strong>{{ preview.summary.unchanged }}</strong> 行<template v-if="preview.summary.unchanged">（与现有一致，跳过，不需要变更说明）</template><template v-if="preview.summary.merged">；<strong>{{ preview.summary.merged }}</strong> 行重复物料已合并数量</template><template v-if="previewBrandFills">；为 <strong>{{ previewBrandFills }}</strong> 行已有物料补填品牌</template>。</p>
            <details v-if="previewHints.length" class="bom-import-hints" open><summary>请核对 {{ previewHints.length }} 条自动处理：不影响导入；如有不对，改文件后重新上传</summary><ul><li v-for="hint in previewHints" :key="`${hint.row}-${hint.text}`">第 {{ hint.row }} 行 · {{ hint.text }}</li></ul></details>
            <details v-if="preview.untouched?.length" class="bom-import-untouched"><summary>文件中未出现的现有行 {{ preview.untouched.length }} 条：导入不会移除这些行，需移除请在列表行尾「操作」里移除</summary><ul><li v-for="line in preview.untouched" :key="`${line.item_code}-${line.assembly_unit}`">{{ line.assembly_unit || '未分单元' }} · {{ line.item_code }} {{ line.item_name }} · {{ qty(line.quantity) }}</li></ul></details>
            <SimilarHints :hints="preview.similar_hints || []" note="不影响导入；要用已有的，请在文件的物料编码列填它的编码后重新上传。" />
            <ImportFeedback :rows="previewRows" :columns="[{ key: 'item_name', label: '物料名称' }, ...importColumns, { key: 'brand', label: '品牌' }, { key: 'specification', label: '规格' }]" :errors="preview.errors || []" :error-file="preview.error_file" :busy="busy" />
          </template>
        </div>
      </div>
      <template #footer>
        <el-button @click="closeImport">关闭</el-button>
        <el-button type="primary" :disabled="busy || !preview?.can_import" @click="confirmImport">确认导入</el-button>
      </template>
    </el-dialog>
    <ActionDialog :command="command" @close="command = null" @saved="saved" />
  </section>
</template>
<style scoped>
.bom-view-switch { display: flex; gap: 6px 16px; align-items: center; flex-wrap: wrap; }
.bom-view-switch small { font-size: 12px; line-height: 1.5; flex: 1 1 320px; }
.bom-help-icon { width: 18px; height: 18px; padding: 0; border: 1px solid var(--field-line); border-radius: 50%; background: #fff; color: var(--mute); font-size: 12px; line-height: 16px; cursor: help; flex: none; margin-left: -6px; }
.bom-help-icon:focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
.bom-export-scope { margin: 8px 0 0; font-size: 12px; }
/* 手机上工具栏按钮缩成两行：导出范围在下拉项和表格下方的范围说明里都有。 */
@media (max-width: 640px) { .export-scope-label { display: none; } .panel-heading .toolbar { gap: 6px; } .panel-heading .toolbar :deep(.el-button) { padding-left: 10px; padding-right: 10px; } }
.bom-view-switch label { display: flex; gap: 6px; align-items: center; white-space:nowrap; }
.bom-view-switch input[type='radio'] { width:16px; height:16px; min-height:0; padding:0; flex:0 0 16px; }
.bom-item-code { display: block; color: var(--mute); font-weight: normal; }
.bom-import-steps { padding-left: 22px; }
.bom-import-steps li { margin-bottom: 14px; }
.bom-import-steps li > strong { display: block; margin-bottom: 8px; }
.bom-demand-filters { display: flex; align-items: end; flex-wrap: wrap; gap: 8px 12px; padding: 8px 0 10px; }
.bom-demand-filters label { display: grid; gap: 6px; font-size: 13px; min-width: 130px; }
/* 筛选下拉的首项已写明「全部品牌 / 全部单元 / 全部类别」，标题只留给读屏，筛选行压成一行。 */
.bom-item-code.is-inline { display: inline; margin-left: 6px; }
.bom-inactive-tag { margin-left: 6px; vertical-align: 1px; }
.bom-buy-link { margin-left: 6px; font-size: 12px; font-weight: normal; white-space: nowrap; }
.bom-inactive-note { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin: 8px 0 0; font-size: 13px; color: var(--ink-3); }
.bom-stale-note { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin: 8px 0 0; padding: 6px 10px; border: 1px solid var(--warn-line, var(--surface-border)); border-radius: 6px; background: var(--warn-wash, var(--surface)); font-size: 13px; color: var(--ink-2); }
.bom-link-button { border: 0; padding: 0; background: transparent; color: var(--brand); font: inherit; cursor: pointer; }
.bom-remark { color: var(--ink); text-align: left; white-space: normal; overflow-wrap: anywhere; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
.bom-remark.is-empty { color: var(--brand); font-size: 12px; }
.bom-borrow-link { display: block; margin-left: auto; font-size: 11px; line-height: 1.3; }
.kitting-board-toggle { margin-left: auto; font-size: 12px; font-weight: 500; }
.kitting-ready-pill { padding: 1px 8px; border-radius: 999px; background: var(--ok-wash); color: var(--ok); font-size: 12px; font-weight: 500; }
.kitting-almost-pill { padding: 1px 8px; border-radius: 999px; background: var(--warn-wash); color: var(--warn); font-size: 12px; font-weight: 500; }
.kitting-ready-text { color: var(--ok); font-weight: 600; }
.bom-unit-chip.is-ready { border-color: var(--ok-line, var(--field-line)); }
.bom-kitting-board { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 10px; margin: 8px 0 10px; }
.kitting-unit-card { display: flex; flex-direction: column; gap: 8px; padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--panel); }
.kitting-unit-card.is-ready { border-color: var(--ok-line, var(--surface-border)); }
.kitting-unit-card.is-almost { border-color: var(--warn-line, var(--surface-border)); }
.kitting-unit-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 13px; }
.kitting-unit-meter { display: flex; align-items: center; gap: 8px; }
.kitting-unit-track { flex: 1; height: 6px; border-radius: 999px; background: var(--subtle-2); overflow: hidden; }
.kitting-unit-track span { display: block; height: 100%; border-radius: 999px; background: var(--brand); }
.kitting-unit-card.is-ready .kitting-unit-track span { background: var(--ok); }
.kitting-unit-card.is-almost .kitting-unit-track span { background: var(--warn); }
.kitting-unit-meter small { color: var(--mute); font-size: 12px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.kitting-bottlenecks { list-style: none; margin: 0; padding: 0; display: grid; gap: 4px; font-size: 12px; }
.kitting-bottlenecks li { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.kitting-b-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--ink-2); }
.kitting-b-meta { display: inline-flex; gap: 6px; flex-shrink: 0; white-space: nowrap; }
.kitting-b-meta em { font-style: normal; font-size: 11px; }
.kitting-b-meta .is-risk { color: var(--risk); font-weight: 500; }
.kitting-b-meta .is-warn { color: var(--warn); }
.kitting-b-meta .is-stale { color: var(--brand-ink); }
.kitting-unit-ready-note { margin: 0; font-size: 12px; color: var(--ok); }
.kitting-unit-foot { margin-top: auto; padding-top: 4px; border-top: 1px dashed var(--surface-border); font-size: 12px; }
/* 单元名、其他项目待领不换行（单元列的 show-overflow-tooltip 负责省略和悬停全名）。 */
.bom-demand-panel :deep(.bom-details-table :is(.bom-unit-cell, .bom-nowrap-cell) .cell) { white-space: nowrap; }
.bom-filter-group { display: contents; }
.bom-demand-filters .shortage-toggle { display: flex; align-items: center; min-height: 38px; }
.import-help { color: var(--mute); font-size: 13px; line-height: 1.7; }
.import-help summary { cursor: pointer; }
:deep(.bom-import-dialog) { display: flex; flex-direction: column; max-height: 92dvh; }
:deep(.bom-import-dialog .el-dialog__body) { min-height: 0; overflow-y: auto; }
:deep(.bom-import-dialog .el-dialog__header), :deep(.bom-import-dialog .el-dialog__footer) { flex-shrink: 0; }
.import-preview { min-width: 0; }
.import-filename { overflow-wrap: anywhere; }
.bom-batch-selection { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin: 12px 0; }
.bom-unit-summary { display: flex; flex-wrap: wrap; gap: 6px; padding-top: 8px; }
.bom-unit-chip { display: inline-flex; align-items: baseline; gap: 6px; text-align: left; padding: 4px 10px; border: 1px solid var(--field-line); border-radius: 6px; background: var(--subtle-2); color: inherit; cursor: pointer; font-size: 13px; line-height: 1.35; white-space: nowrap; }
.bom-unit-chip small { color: var(--mute); font-size: 12px; }
.bom-unit-chip.active { border-color: var(--brand-line); background: var(--brand-wash-2); }
.bom-unit-chip .overdue-count { color: var(--risk); }
.sort-header { border: 0; padding: 0; background: transparent; color: inherit; font: inherit; font-weight: inherit; cursor: pointer; }
.sort-header:hover { text-decoration: underline; }
.order-soon-flag { display: block; color: var(--el-color-warning-dark-2, #b88230); font-size: 12px; }
.unapproved-number { display: block; color: var(--warn); font-size: 12px; white-space: nowrap; }
.overdue-flag.pending { color: var(--warn); }
.bom-issue-link { text-decoration: none; }
.bom-import-summary { margin: 4px 0 8px; }
.bom-import-untouched, .bom-import-hints { margin-bottom: 8px; font-size: 13px; }
.bom-import-untouched summary { cursor: pointer; color: var(--ink-3); }
.bom-import-hints summary { cursor: pointer; color: var(--warn); }
.bom-import-untouched ul, .bom-import-hints ul { max-height: 160px; overflow: auto; margin: 6px 0; padding-left: 20px; }
.bom-import-step-done summary { cursor: pointer; color: var(--ink-3); }
.bom-selection-bar { position: sticky; bottom: 0; display: flex; align-items: center; gap: 12px; flex-wrap: wrap; background: var(--brand-wash-2); padding: 8px 14px; border: 1px solid var(--brand-line); border-radius: 8px; margin-top: 10px; z-index: 5; }
.bom-selection-bar > .el-button--primary { margin-left: auto; }
@media (max-width: 760px) { .bom-demand-filters label { flex: 1 1 140px; } }
/* 桌面首屏密度（1366×768 编制、采购视图各 7 行以上）：标题、视图切换和工具栏一行，单元概览、筛选和表格行距收紧，底部选择条变矮。 */
@media (min-width: 601px) {
  .bom-demand-panel { padding: 12px 16px 16px; }
  /* 放不下时工具栏整体换到下一行并靠右，不把页面撑出横向滚动。 */
  .bom-panel-heading { flex-wrap: wrap; justify-content: flex-start; row-gap: 8px; margin-bottom: 6px; }
  .bom-panel-heading .bom-panel-title { white-space: nowrap; }
  .bom-panel-heading .bom-view-switch { flex-wrap: nowrap; }
  .bom-panel-heading .toolbar { margin-left: auto; justify-content: flex-end; }
  .bom-unit-summary { padding-top: 2px; }
  .bom-unit-chip { padding: 2px 9px; }
  .bom-demand-filters { padding: 6px 0 8px; }
  /* el-table 根节点不带本组件的 scoped 属性，从面板往下选。 */
  .bom-demand-panel :deep(.bom-details-table td.el-table__cell) { padding: 6px 0; }
  .bom-demand-panel :deep(.bom-details-table th.el-table__cell) { height: 38px; padding: 4px 0; }
  .bom-demand-panel :deep(.bom-details-table .el-table__body .cell) { line-height: 20px; }
  /* 单元格左右留白 12→8px，固定宽度的数量列相应收窄：采购视图连同「其他项目待领」在 1366 宽也不出横向滚动。 */
  .bom-demand-panel :deep(.bom-details-table .cell) { padding: 0 8px; }
  .bom-demand-panel :deep(.bom-details-table .el-table__body :is(.overdue-flag, .unapproved-number)) { line-height: 16px; }
  /* 逾期标记、待批数量放得下就跟在日期、在途数字后面同一行，放不下才换行。 */
  .bom-demand-panel :deep(.bom-details-table .overdue-cell) { display: inline-flex; flex-wrap: wrap; align-items: baseline; column-gap: 4px; }
  .bom-demand-panel :deep(.bom-details-table .unapproved-number) { display: inline-block; margin-left: 4px; }
  .panel .bom-selection-bar { padding: 4px 12px; gap: 10px; }
  .panel .bom-selection-bar .el-button { height: 30px; min-height: 30px; }
}
.bom-mobile-summary { display: block; margin-top: 4px; color: var(--ink-3); font-size: 12px; font-weight: normal; line-height: 1.55; white-space: normal; overflow-wrap: anywhere; }
.bom-mobile-summary > span { display: block; }
.bom-mobile-summary b, .bom-mobile-summary i { font-style: normal; white-space: nowrap; }
.bom-mobile-summary b { font-weight: 600; }
.bom-mobile-summary .unapproved-inline { color: var(--warn); font-style: normal; }
.bom-help-toggle { display: inline-flex; align-items: center; min-height: 40px; padding: 0 4px; border: 0; background: transparent; color: var(--brand); font: inherit; font-size: 13px; cursor: pointer; }
.bom-change-head { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
/* 窄屏模式（≤600px）：桌面布局不受影响。 */
@media (max-width: 600px) {
  .panel-heading .toolbar :deep(.el-button) { padding-left: 8px; padding-right: 8px; }
  .bom-link-button { min-height: 40px; }
  /* 窄屏下标签、说明和「只看这些行」连成一段，不各占一行。 */
  .bom-inactive-note { display: block; line-height: 1.6; }
  .bom-inactive-note > .el-tag { margin-right: 6px; vertical-align: 1px; }
  .bom-inactive-note .bom-link-button { display: inline-flex; align-items: center; margin-left: 4px; vertical-align: middle; }
  .bom-panel-title { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
  /* 视图切换在页头里，手机上排到工具栏下方单独一行。 */
  .bom-panel-heading { row-gap: 8px; margin-bottom: 0; }
  .bom-panel-heading .bom-view-switch { order: 2; flex: 1 1 100%; }
  .bom-view-switch { gap: 0 16px; }
  .bom-view-switch label { min-height: 40px; }
  .bom-view-switch small { flex-basis: 100%; }
  .bom-unit-summary { flex-wrap: nowrap; overflow-x: auto; overscroll-behavior-x: contain; padding: 4px 0; scrollbar-width: thin; }
  .bom-unit-chip { display: grid; gap: 2px; flex: 0 0 auto; min-height: 40px; padding: 4px 10px; }
  .bom-unit-rows { display: none; }
  .bom-demand-filters { align-items: center; gap: 8px; padding: 8px 0; }
  .bom-demand-filters .bom-search { display: block; flex: 1 1 140px; min-width: 0; }
  .bom-search input { width: 100%; min-height: 40px; }
  .bom-filter-toggle { flex: 0 0 auto; min-height: 40px; }
  .bom-filter-group { display: flex; flex-wrap: wrap; gap: 8px; flex: 1 1 100%; }
  .bom-filter-group.is-collapsed { display: none; }
  .bom-filter-group label { flex: 1 1 140px; min-width: 0; }
  .bom-filter-group select { width: 100%; min-height: 40px; }
  .bom-filter-group .shortage-toggle { flex: 1 1 120px; min-height: 40px; }
  .bom-batch-selection { gap: 8px; margin: 8px 0; }
  .bom-batch-selection .el-button { min-height: 40px; margin-left: 0; }
  .bom-details-table :deep(.row-actions .el-button) { min-height: 40px; }
  .bom-details-table :deep(input[type='checkbox']) { width: 20px; height: 20px; margin: 0; }
  .bom-details-table :deep(.el-table__cell) { padding: 8px 0; }
  .bom-details-table :deep(.el-table .cell) { padding: 0 6px; }
  .bom-selection-bar { flex-wrap: nowrap; gap: 6px; padding: 8px 10px; margin-top: 12px; }
  .bom-selection-bar > span { white-space: nowrap; }
  .bom-selection-bar .el-button { min-height: 40px; padding-left: 10px; padding-right: 10px; margin-left: 0; }
  .bom-selection-bar > .el-button--primary { margin-left: auto; }
}
</style>
<style>
/* 视图说明悬停提示挂在 body 下：限宽折行，长说明不拉成一条。 */
.bom-help-popper { max-width: 420px; line-height: 1.6; }
/* 窄屏对话框：标题和底部按钮固定，只让正文滚动（对话框挂在 body 下，scoped 样式够不到）。 */
.bom-kitting-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; margin-bottom: 10px; padding: 8px 12px; border: 1px solid var(--surface-border); border-radius: 6px; background: var(--surface); font-size: 13px; }
.bom-kitting-bar strong { color: var(--brand-ink); font-variant-numeric: tabular-nums; }
@media (max-width: 600px) {
  .el-dialog.bom-mobile-dialog, .el-dialog.bom-import-dialog { display: flex; flex-direction: column; max-height: calc(100dvh - 24px); margin: 12px auto; }
  .el-dialog.bom-mobile-dialog .el-dialog__body, .el-dialog.bom-import-dialog .el-dialog__body { min-height: 0; overflow-y: auto; overscroll-behavior: contain; }
  .el-dialog.bom-mobile-dialog .el-dialog__header, .el-dialog.bom-mobile-dialog .el-dialog__footer { flex-shrink: 0; }
  :is(.el-dialog.bom-mobile-dialog, .el-dialog.bom-import-dialog) .el-button { min-height: 40px; }
  /* 正文已是唯一的滚动区，里面的列表不再各自限高滚动。 */
  .el-dialog.bom-import-dialog .bom-import-untouched ul, .el-dialog.bom-import-dialog .bom-import-hints ul { max-height: none; overflow: visible; }
}
</style>
