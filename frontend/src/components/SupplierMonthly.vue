<script setup lang="ts">
import BusinessTable from './BusinessTable.vue'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useNarrow } from '../utils/media'
import { ElDatePicker } from 'element-plus'
import { download, read } from '../api'
import { message } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import RemoteSelect from './RemoteSelect.vue'
import StatusBadge from './StatusBadge.vue'
import SupplierPayment from './SupplierPayment.vue'
import SupplierStatementCompare from './SupplierStatementCompare.vue'
import { BUYER_ROLES, can } from '../session'
import { today } from '../forms'
import { dateTimeText } from '../utils/datetime'
import { money } from '../utils/money'
import { sum, yuan } from '../utils/monthly-payment'
// 往来单位统一走 RemoteSelect（见 modules/shared）：按输入分页搜索非客户单位，不再每次打开都整表下载。
// 不限在用：已停用的供应商仍可能有待月结的收货和付款。
const notCustomer = (partner: Row) => partner.kind !== 'customer'
const route = useRoute()
const query = route?.query || {}
const incoming = ref<Row | null>(null)
const inboxFile = computed(() => /^\d+$/.test(String(route?.query.inbox || '')) ? String(route?.query.inbox) : '')
watch(inboxFile, id => {
  if (!id) return
  supplier.value = Number(route.query.supplier) || undefined
  month.value = /^\d{4}-\d\d$/.test(String(route.query.month)) ? String(route.query.month) : today().slice(0, 7)
  kind.value = ['standard', 'custom'].includes(String(route.query.kind)) ? String(route.query.kind) : ''
  void load()
})
// 从收件目录过来时带着认出的供应商和月份。
const supplier = ref<string | number | undefined>(Number(query.supplier) || undefined), month = ref(/^\d{4}-\d\d$/.test(String(query.month)) ? String(query.month) : today().slice(0, 7))
// 报告抬头用的供应商名称：报告本身只带 ID，查询时一并读取所选供应商资料（读不到只显示编号，不影响报告）。
const supplierName = ref('')
// 标准件、非标件分开对账：两类都供货的供应商各对各的金额，各开各的票。
const kind = ref(['standard', 'custom'].includes(String(query.kind)) ? String(query.kind) : '')
// 不选供应商时列出当月全部供应商（overview），选了供应商看该家逐单明细（data）。
const overview = ref<Row | null>(null), statusFilter = ref(''), showIdle = ref(false)
const data = ref<Row | null>(null), error = ref(''), busy = ref(false), exporting = ref(false), command = ref<Command | null>(null)
const feedback = ref('')
let generation = 0
// 手机宽度：月份用中文月份选择器并让标签在输入框上方，明细改为逐行卡片，免得表格横滚。
const narrow = useNarrow()
const canEntryLink = () => can(['admin', 'finance', 'general_manager', 'manager'])
watch(supplier, () => { kind.value = '' }, { flush: 'sync' })
watch([supplier, month], () => { generation++; incoming.value = null; data.value = null; overview.value = null; command.value = null; busy.value = false; feedback.value = '' }, { flush: 'sync' })
onBeforeUnmount(() => { generation++ })
onMounted(() => { void load() })
// 供应商月度对账：采购发起 -> 采购经理复核 -> 财务确认；纯管理员不参与业务发起/复核/确认。
const canCheck = () => can([...BUYER_ROLES, 'purchase_manager'])
const canPmReview = () => can(['purchase_manager'])
const canReviewBatch = (row?: Row) => canPmReview() && row?.status === 'pending_review' && row.can_review !== false
const canConfirm = () => can(['finance'])
const canFinance = () => can(['admin', 'finance'])
const canUncheck = (row: Row) => canCheck() && row.status !== 'pending' && !row.carried_from && (row.status !== 'confirmed' || canPmReview())
const allRows = computed<Row[]>(() => overview.value?.rows || [])
const idleCount = computed(() => allRows.value.filter(row => !row.active).length)
const idlePendingCount = computed(() => allRows.value.filter(row => !row.active && row.status !== 'confirmed').length)
const hiddenMatchedCount = computed(() =>
  showIdle.value || !statusFilter.value
    ? 0
    : allRows.value.filter(row => !row.active && row.status === statusFilter.value).length,
)
const shownRows = computed(() => allRows.value.filter(row => (showIdle.value || row.active) && (!statusFilter.value || row.status === statusFilter.value)))
const checkedCount = computed(() => allRows.value.filter(row => row.active && row.status === 'confirmed').length)
const amountColumns = { opening: '期初', received: '收货', returned: '退货', paid: '净付款', closing: '期末', invoiced: '已收票', uninvoiced: '未收票' }
// 对账之后才谈开票：已对账的显示还差多少票，没对账的不催。
const selected = ref<number[]>([])
const rows = computed<Row[]>(() => data.value?.rows || [])
const chosen = computed(() => rows.value.filter(row => selected.value.includes(row.purchase)))
const outputScope = computed(() => chosen.value.length ? { purchases: chosen.value.map(row => row.purchase).join(',') } : {})
const checked = (row: Row) => data.value?.statement?.status === 'confirmed' || !!data.value?.statement?.checked_purchases?.includes(row.purchase)
const pendingReview = (row: Row) => data.value?.statement?.status === 'pending_review' && (!data.value?.statement?.pending_review_purchases?.length || !!data.value?.statement?.pending_review_purchases?.includes(row.purchase))
const canCheckSelection = computed(() => chosen.value.length && chosen.value.every(row => !checked(row) && !pendingReview(row)))
const canConfirmSelection = computed(() => chosen.value.length && chosen.value.every(checked))
function selectRows(list: Row[]) {
  selected.value = list.map(row => row.purchase)
}
const pickedTotals = computed<Row>(() => Object.fromEntries(Object.keys(amountColumns).map(key => [key, yuan(sum(chosen.value.map(row => row[key])))])))
const pickedTitle = computed(() => chosen.value.length ? ` · 所选 ${chosen.value.length} 单（${chosen.value.map(row => row.code).join('、')}）` : '')
function checkDetail() {
  const ids = chosen.value.map(row => row.purchase)
  const row = ids.length ? { ...detailRow.value, ...pickedTotals.value, check_hash: data.value!.snapshot_hash } : detailRow.value
  check(row, (supplierName.value || `供应商 #${row.supplier}`) + pickedTitle.value, ids)
}
const invoiceNote = (row: Row) => row.status !== 'confirmed' || row.no_invoice ? '' : missing(row) ? `待供应商开票 ${money(row.uninvoiced)}` : '发票已齐'
const missing = (row: Row) => Number(row.uninvoiced) > 0
// 已复核绿色、待采购经理复核橙色、未对账灰/橙、退回或对账后有变动红色。
const tone = (status: unknown) => ({ confirmed: 'confirmed', pending_review: 'submitted', rejected: 'overdue', changed: 'overdue' } as Record<string, string>)[String(status)] || 'pending'
const checkedNote = (row: Row) => {
  if (row.carried_from) {
    const who = row.reviewed_by ? `复核：${row.reviewed_by}` : row.confirmed_by || ''
    const when = row.confirmed_at ? dateTimeText(row.confirmed_at, '') : ''
    return `沿用 ${row.carried_from} 已复核对账（本月无新发生）${who ? ` · ${who} ${when}`.trimEnd() : ''}`.trim()
  }
  if (row.status === 'pending_review' && row.submitted_at) return `采购提交：${row.submitted_by} ${dateTimeText(row.submitted_at, '')}`.trim()
  if (row.status === 'rejected' && row.reviewed_at) return `退回：${row.reviewed_by} ${dateTimeText(row.reviewed_at, '')}${row.review_note ? `（${row.review_note}）` : ''}`.trim()
  if (row.confirmed_at) return `${row.reviewed_by ? `复核：${row.reviewed_by}` : row.confirmed_by} ${dateTimeText(row.confirmed_at, '')}`.trim()
  return ''
}
function openDetail(row: Row) {
  supplier.value = row.supplier
  kind.value = row.kind
  void load()
}
function pickKind(value: string) {
  if (value === data.value?.kind) return
  kind.value = value
  void load()
}
function backToAll() {
  supplier.value = undefined
  void load()
}
// 先对账后开票：采购核对收货、退货与供应商账单后提交，经采购经理复核通过后关联先到发票，再由财务确认并付款。
function check(row: Row, name: string, ids: number[] = []) {
  const isPm = canPmReview()
  command.value = {
    title: '采购对账', submitLabel: isPm ? '金额无误，完成对账并复核' : '金额无误，提交采购经理复核', path: '/business/reconciliations/supplier-monthly/check/',
    subject: `${name} · ${row.kind_label} · ${month.value}`,
    draftScope: `check:${row.supplier}:${row.kind}:${month.value}:${ids.join('-') || 'all'}`,
    fields: [{ key: 'reason', label: '备注', type: 'textarea', optional: true, placeholder: '选填，如供应商对账单编号' }],
    prepare: values => ({ supplier: row.supplier, kind: row.kind, month: month.value, expected_snapshot: row.check_hash, ...(ids.length ? { purchases: ids } : {}), ...(values.reason ? { reason: values.reason } : {}) }),
    notice: { type: 'info', text: `请与供应商对账单核对：期初 ${money(row.opening)} ＋ 收货 ${money(row.received)} － 退货 ${money(row.returned)} － 净付款 ${money(row.paid)} ＝ 期末 ${money(row.closing)} 元。${isPm ? '采购经理本人提交视为已复核通过，直接流转至财务确认。' : '提交后须经采购经理复核通过，再流转至财务确认。'}${missing(row) && !row.no_invoice ? `复核通过后请供应商按 ${money(row.uninvoiced)} 元开票，发票登记后自动关联采购单。` : ''}` },
  }
}
function pmReview(row: Row, name: string) {
  command.value = {
    title: '采购经理复核通过', submitLabel: '确认本次复核', path: '/business/reconciliations/supplier-monthly/review/',
    subject: `本批 ¥${money(row.batch_closing ?? row.closing)} · ${row.batch_codes?.join("、") || (row.batch_size ? row.batch_size + " 张 PO" : "整月")} · ${name} · ${row.kind_label} · ${month.value}`,
    fields: [{ key: 'reason', label: '复核意见', type: 'textarea', optional: true, placeholder: '选填；不填按「采购经理复核通过」记录' }],
    prepare: values => ({ review_token: row.review_token, supplier: row.supplier, kind: row.kind, month: month.value, expected_snapshot: row.check_hash, ...(values.reason ? { reason: values.reason } : {}) }),
    notice: { type: 'info', text: row.batch_size || row.batch_codes?.length ? '仅复核本批所列采购单。请先在明细核对本批单号与金额，已复核的前批不受影响。' : `核对金额：期初 ${money(row.opening)} ＋ 收货 ${money(row.received)} － 退货 ${money(row.returned)} － 净付款 ${money(row.paid)} ＝ 期末 ${money(row.closing)} 元${row.submitted_by ? `（由 ${row.submitted_by} 提交）` : ''}。复核通过后自动关联先到发票，并开放财务确认。` },
  }
}
function pmReject(row: Row, name: string) {
  command.value = {
    title: '退回月度对账', submitLabel: '退回采购重对', path: '/business/reconciliations/supplier-monthly/reject/',
    subject: `本批 ¥${money(row.batch_closing ?? row.closing)} · ${row.batch_codes?.join("、") || (row.batch_size ? row.batch_size + " 张 PO" : "整月")} · ${name} · ${row.kind_label} · ${month.value}`,
    fields: [{ key: 'reason', label: '退回原因', type: 'textarea', placeholder: '请写明核对差异或需补充的凭证，采购据此重新核对提交' }],
    prepare: values => ({ review_token: row.review_token, supplier: row.supplier, kind: row.kind, month: month.value, reason: values.reason }),
    notice: { type: 'warning', text: '退回仅影响本批，前批已复核的采购单继续有效，须由采购重新核对并再次提交采购经理复核。' },
  }
}
function uncheck(row: Row, name: string) {
  command.value = {
    title: '撤销对账', path: '/business/reconciliations/supplier-monthly/uncheck/', subject: `${name} · ${row.kind_label} · ${month.value}`,
    fields: [{ key: 'reason', label: '撤销原因', type: 'textarea' }],
    prepare: values => ({ supplier: row.supplier, kind: row.kind, month: month.value, reason: values.reason }),
    notice: { type: 'info', text: '撤销后财务不能确认本月付款。已由采购经理复核通过的对账单须由采购经理撤销；财务已生成付款依据的，须先由财务作废对应对账单。' },
  }
}
const detailRow = computed<Row>(() => ({ ...data.value?.statement, ...data.value?.totals, supplier: data.value?.supplier, kind: data.value?.kind, kind_label: data.value?.kind_label }))
async function load(retain?: number[]) {
  selected.value = []
  incoming.value = null
  command.value = null
  const current = ++generation
  busy.value = true; error.value = ''; data.value = null; overview.value = null
  try {
    if (supplier.value == null || supplier.value === '') {
      const report = await read('/business/reconciliations/supplier-monthly/', { month: month.value })
      if (current === generation) overview.value = report
      return
    }
    const [report, partner] = await Promise.all([
      read('/business/reconciliations/supplier-monthly/', { supplier: supplier.value, month: month.value, ...(kind.value ? { kind: kind.value } : {}) }),
      read(`/business/partners/${encodeURIComponent(String(supplier.value))}/`).catch(() => null),
    ])
    if (current !== generation) return
    let source: Row | null = null
    if (inboxFile.value) {
      const q = route.query
      if (retain || (q.supplier && String(q.supplier) !== String(report.supplier)) || (q.month && q.month !== report.month)) {
        source = { detached: true }
      } else {
        const preview = await read('/business/inbox/files/' + inboxFile.value + '/statement/', {
          supplier: report.supplier, month: report.month, kind: report.kind, snapshot: report.snapshot_hash,
        })
        if (current !== generation) return
        if (preview.waiting) {
          incoming.value = preview
          return
        }
        if (!preview.manual) {
          const ids = preview.purchases as number[]
          if (!ids?.length || !ids.every(id => report.rows.some((r: Row) => r.purchase === id))) {
            throw new Error('来件中的采购单范围有变化，请返回收件目录重新核对。')
          }
          source = preview
          selected.value = ids
        }
      }
    }
    if (current === generation) {
      incoming.value = source
      data.value = report
      supplierName.value = String(partner?.name || '')
      if (Array.isArray(retain)) selectRows(rows.value.filter(row => retain.includes(row.purchase)))
    }
  }
  catch (e) { if (current === generation) error.value = message(e) } finally { if (current === generation) busy.value = false }
}
async function exportReport(fileFormat: 'xlsx' | 'csv', detail = false) {
  if (exporting.value) return
  const single = data.value
  exporting.value = true; error.value = ''
  try {
    await download(
      '/business/reconciliations/supplier-monthly/',
      `供应商月度对账${detail ? '明细' : ''}-${single ? `${supplierName.value || single.supplier}-${single.kind_label || ''}${chosen.value.length ? `-所选${chosen.value.length}单` : ''}` : '全部供应商'}-${month.value}.${fileFormat}`,
      { ...(single ? { supplier: single.supplier, kind: single.kind, ...outputScope.value } : {}), month: month.value, file_format: fileFormat, ...(detail ? { detail: 'true' } : {}) },
    )
  } catch (e) { error.value = message(e) } finally { exporting.value = false }
}
function invoiceParts(po: Row): Row[] {
  return data.value?.rows.filter((row: Row) => row.original_po === po.original_po && missing(row)) || []
}
function invoice(po: Row) {
  const parts = invoiceParts(po)
  const partner = data.value!.supplier
  command.value = {
    title: '跨项目合并收票', subject: `${supplierName.value} · ${po.original_po}`, path: '/business/invoices/',
    draftScope: `invoice:${partner}:${po.original_po}:${month.value}`,
    notice: { type: 'info', text: '按已到货未收票金额预填。部分收票可修改分配额，不涉及的项目填 0。请核对合计与票面含税金额。' },
    fields: [
      { key: 'invoice_number', label: '发票号码' },
      { key: 'invoice_date', label: '开票日期', type: 'date', initial: today() },
      { key: 'invoice_type', label: '发票类型', type: 'select', initial: 'vat_special', options: [
        { value: 'vat_special', label: '增值税专用发票' }, { value: 'vat_normal', label: '增值税普通发票' }, { value: 'other', label: '其他票据' },
      ] },
      { key: 'amount', label: '票面含税金额（元）', numeric: { scale: 2, min: 0.01 } },
      { key: 'tax_rate', label: '税率（%）', initial: '13.00' },
      { key: 'tax_amount', label: '税额（元，留空自动计算）', optional: true },
      { key: 'allocations', label: '项目分配', type: 'rows', readonly: true, compact: true, fields: [
        { key: 'entry', label: '应付', hidden: true },
        { key: 'label', label: '项目 / 采购单', readonly: true, displayOnly: true },
        { key: 'amount', label: '本次收票（元）', numeric: { scale: 2, min: 0 } },
      ] },
    ],
    initial: { amount: po.uninvoiced, allocations: parts.map(row => ({
      entry: row.entry, label: `${row.project_code} · ${row.code}`, amount: row.uninvoiced,
    })) },
    prepare(values) {
      const allocations = values.allocations.filter((part: Row) => Number(part.amount) > 0)
        .map((part: Row) => ({ entry: part.entry, amount: part.amount }))
      if (allocations.length < 2) throw new Error('仅一张采购单收票时，请在发票台账登记进项收票。')
      return { ...values, direction: 'input', original_po: po.original_po, partner, allocations }
    },
  }
}
function confirm() {
  const ids = chosen.value.map(row => row.purchase)
  const report = ids.length ? { ...data.value!, totals: pickedTotals.value } : data.value!
  if (!report || String(report.supplier) !== String(supplier.value) || report.month !== month.value) return
  const closing = String(report.totals.closing)
  const formula = `${ids.length ? `所选 ${ids.length} 张采购单` : '本月'}系统按上期结余自动计算：上期结余（期初）${money(report.totals.opening)} ＋ 本期收货 ${money(report.totals.received)} － 本期退货 ${money(report.totals.returned)} － 本期净付款 ${money(report.totals.paid)} ＝ 期末余额 ${money(closing)} 元。`
  command.value = { title: '确认供应商月度对账', submitLabel: '确认月度对账', draftScope: `supplier:${report.supplier}:${report.kind}:${report.month}:${ids.join('-') || 'all'}`, path: '/business/reconciliations/supplier-monthly/',
    subject: `${supplierName.value || report.supplier} · ${report.kind_label} · ${report.month}${pickedTitle.value}`,
    fields: [
      {
        key: 'counterparty_balance',
        label: '供应商确认的期末余额',
        initial: closing,
        numeric: { scale: 2, signed: true },
        hint: '系统已根据「上期结余（期初）＋ 本期收货 － 本期退货 － 本期净付款」自动生成期末余额；此数为系统推算，请与供应商原始回函独立核对后确认，若对方账单金额不同请先核查原收退货或付款记录。',
      },
      { key: 'reason', label: '核对依据与说明', type: 'textarea', optional: true, placeholder: '选填；不填按「月结确认」记录' },
    ],
    initial: { counterparty_balance: closing },
    prepare: values => ({ ...values, supplier: report.supplier, kind: report.kind, month: report.month, expected_snapshot: report.snapshot_hash, ...(report.statement?.review_token ? { review_token: report.statement.review_token } : {}), ...(ids.length ? { purchases: ids } : {}) }),
    notice: { type: missing(report.totals) ? 'warning' : 'info', text: `${formula}${ids.length ? '仅确认所选单据。' : ''}${missing(report.totals) ? `还有 ${money(report.totals.uninvoiced)} 元没有收到发票，请核对见票付款规则。` : ''}差异为零时，按各原应付当前可结算金额生成已确认对账单，作为付款依据；不新增款项或付款。负余额和未收货预付继续从原应付处理。` },
  }
}
function paid(result: Row) {
  feedback.value = `已登记付款 ${money(result.paid_total)} 元：${result.methods.map((row: Row) => `${row.label} ${money(row.amount)}`).join('、')}，分到 ${result.orders} 张采购单。`
  void load()
}
function saved(result: Row) {
  if (result.invoice_number) {
    feedback.value = `已登记发票 ${result.invoice_number}，分配至 ${result.allocations.length} 笔应付。`
    void load()
    return
  }
  if (!Array.isArray(result.reconciliations)) {
    const path = command.value?.path || ''
    if (path.endsWith('/uncheck/')) feedback.value = '已撤销对账。'
    else if (path.endsWith('/reject/')) feedback.value = '已退回该月度对账单，由采购重新核对后提交。'
    else if (path.endsWith('/review/') && result.review_status === 'pending_review') feedback.value = '已完成本节点复核，仍待后续复核。'
    else if (path.endsWith('/review/')) feedback.value = `采购经理已复核通过。${result.linked ? `已把先到的 ${result.linked} 张发票关联到采购单。` : ''}${Number(result.to_invoice) > 0 ? `请供应商按 ${money(result.to_invoice)} 元开票，财务可继续确认。` : '已流转至财务确认。'}`
    else if (result.needs_pm_review) feedback.value = '已提交采购经理复核，复核通过后将自动关联先到发票并流转至财务确认。'
    else feedback.value = `对账并复核已完成。${result.linked ? `已把先到的 ${result.linked} 张发票关联到采购单。` : ''}${Number(result.to_invoice) > 0 ? `请供应商按 ${money(result.to_invoice)} 元开票。` : '财务可以确认并付款。'}`
    void load()
    return
  }
  if (result.requires_advance_review) {
    const created = result.reconciliations?.length || 0
    const adv = result.advance_count || '部分'
    feedback.value = created
      ? `月度核对已记录，已为 ${created} 笔正向应付生成对账授权；另有 ${adv} 笔预付负余额采购单未自动跨单抵扣，请到原应付核对退款或抵扣处理。`
      : `月度核对已记录；存在 ${adv} 笔预付负余额，请先按原单确认退款或抵扣处理。本次未新增付款授权，不自动跨采购单抵扣。`
  } else {
    feedback.value = `月度核对已记录，生成 ${result.reconciliations.length} 笔原应付对账授权。`
  }
  if (result.reused?.length) feedback.value += `沿用 ${result.reused.length} 笔已有付款依据，未重复生成。`
  const sameReport = String(data.value?.supplier) === String(supplier.value) && data.value?.month === month.value
  void load(sameReport ? selected.value : undefined)
}
</script>
<template>
  <section class="panel" aria-label="供应商月度对账">
    <h2>供应商月度对账</h2>
    <form class="toolbar monthly-filters" @submit.prevent="load()"><label class="supplier-picker"><span>供应商（选填）</span><RemoteSelect v-model="supplier" path="/business/partners/" label="对账供应商" :accept="notCustomer" commit-on-select /></label><label class="month-picker"><span>月份</span><input v-if="!narrow" v-model="month" required type="month" aria-label="对账月份"><ElDatePicker v-else v-model="month" type="month" value-format="YYYY-MM" format="YYYY年MM月" :clearable="false" aria-label="对账月份" placeholder="选择月份" /></label><el-button native-type="submit" :loading="busy">查询月度对账</el-button></form>
    <el-alert v-if="incoming?.waiting && !data && !overview" type="info" :closable="false" role="status">
      <template #title>「{{ incoming.name }}」还有 {{ incoming.waiting }} / {{ incoming.orders }} 张采购单缺少本月收退货记录</template>
      <p>已保留原批次，未发差异通知。仓库按实际到货登记后可重新查询，启用自动登记后会在月末过后再次核对。</p>
      <router-link to="/inbox">返回收件目录</router-link>
    </el-alert>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <el-alert v-if="feedback" :title="feedback" type="info" :closable="false" />
    <template v-if="overview">
      <p>{{ overview.month }} 截至 {{ overview.through }}：当月要对的账 {{ allRows.length - idleCount }} 份，已复核生效 {{ checkedCount }} 份。标准件、非标件分开对账，两类都供货的供应商各列一行。<span class="muted">采购逐家核对收货、退货和供应商对账单后提交，经采购经理复核通过再流转至财务确认并付款（采购经理本人提交直接复核通过）。</span></p>
      <div class="toolbar">
        <label class="idle-check">对账状态 <select v-model="statusFilter" aria-label="对账状态"><option value="">全部</option><option value="pending">未对账</option><option value="pending_review">待采购经理复核</option><option value="rejected">采购经理已退回</option><option value="partial">部分已对账</option><option value="confirmed">已对账</option><option value="changed">对账后有变动</option></select></label>
        <label v-if="idleCount" class="idle-check"><input v-model="showIdle" type="checkbox">显示当月无往来、仍有余额的 {{ idleCount }} 份{{ idlePendingCount ? `（其中 ${idlePendingCount} 份待处理）` : '（均已沿用前期对账）' }}</label>
        <el-button :loading="exporting" @click="exportReport('xlsx')">导出 Excel</el-button>
      </div>
      <p v-if="hiddenMatchedCount" class="muted" role="status">
        当前隐藏的「当月无往来、仍有余额」中有 <strong>{{ hiddenMatchedCount }}</strong> 份符合当前状态筛选。
        <el-button link type="primary" @click="showIdle = true">展开查看</el-button>
      </p>
      <p v-if="!shownRows.length && !hiddenMatchedCount" class="muted" role="status">没有符合条件的供应商。</p>
      <BusinessTable v-else-if="shownRows.length && !narrow" label="当月供应商对账" :data="shownRows" max-height="560" stripe>
        <el-table-column label="供应商" min-width="200"><template #default="{ row }"><strong>{{ row.supplier_name }}</strong><small class="record-secondary">{{ row.supplier_code }} · {{ row.orders }} 张采购单</small></template></el-table-column>
        <el-table-column prop="kind_label" label="类别" width="80" />
        <el-table-column label="对账状态" min-width="170"><template #default="{ row }"><StatusBadge :value="tone(row.status)" :text="row.status_label" /><small v-if="checkedNote(row)" class="record-secondary">{{ checkedNote(row) }}</small><small v-if="invoiceNote(row)" class="record-secondary">{{ invoiceNote(row) }}</small></template></el-table-column>
        <el-table-column v-for="(label, key) in amountColumns" :key="key" :label="label" min-width="95" align="right"><template #default="{ row }">{{ money(row[key]) }}</template></el-table-column>
        <el-table-column label="操作" width="260" fixed="right"><template #default="{ row }"><el-button v-if="canReviewBatch(row)" link type="primary" @click="pmReview(row, row.supplier_name)">复核通过</el-button><el-button v-if="canReviewBatch(row)" link type="danger" @click="pmReject(row, row.supplier_name)">退回</el-button><el-button v-if="canCheck() && row.status !== 'confirmed' && row.status !== 'pending_review'" link type="primary" @click="check(row, row.supplier_name)">{{ row.status === 'changed' || row.status === 'rejected' ? '重新对账' : row.status === 'partial' ? '整月对账' : '对账' }}</el-button><el-button v-if="canUncheck(row)" link @click="uncheck(row, row.supplier_name)">撤销</el-button><el-button link type="primary" @click="openDetail(row)">查看明细</el-button></template></el-table-column>
      </BusinessTable>
      <ul v-else-if="shownRows.length" class="monthly-cards" aria-label="当月供应商对账"><li v-for="row in shownRows" :key="`${row.supplier}:${row.kind}`"><strong>{{ row.supplier_name }} · {{ row.kind_label }}</strong><StatusBadge :value="tone(row.status)" :text="row.status_label" /> <small v-if="checkedNote(row)" class="muted">{{ checkedNote(row) }}</small><small v-if="invoiceNote(row)" class="record-secondary">{{ invoiceNote(row) }}</small><dl><template v-for="(label, key) in amountColumns" :key="key"><div><dt>{{ label }}</dt><dd>{{ money(row[key]) }}</dd></div></template></dl><div class="card-actions"><el-button v-if="canReviewBatch(row)" type="primary" plain @click="pmReview(row, row.supplier_name)">复核通过</el-button><el-button v-if="canReviewBatch(row)" type="danger" plain @click="pmReject(row, row.supplier_name)">退回</el-button><el-button v-if="canCheck() && row.status !== 'confirmed' && row.status !== 'pending_review'" type="primary" plain @click="check(row, row.supplier_name)">{{ row.status === 'changed' || row.status === 'rejected' ? '重新对账' : row.status === 'partial' ? '整月对账' : '对账' }}</el-button><el-button v-if="canUncheck(row)" @click="uncheck(row, row.supplier_name)">撤销</el-button><el-button @click="openDetail(row)">查看明细</el-button></div></li></ul>
    </template>
    <template v-if="data">
      <el-button link type="primary" @click="backToAll">← 返回当月全部供应商</el-button>
      <div v-if="data.kinds?.length > 1" class="toolbar" role="group" aria-label="对账类别"><el-button v-for="option in data.kinds" :key="option.value" size="small" :type="option.value === data.kind ? 'primary' : undefined" :aria-pressed="option.value === data.kind" @click="pickKind(option.value)">{{ option.label }}</el-button><span class="muted">这家供应商两类都有供货，分开对账、分开开票。</span></div>
      <p>当前报告：{{ supplierName || `供应商 #${data.supplier}` }} · {{ data.kind_label }} · {{ data.month }}<template v-if="data.statement"> · <StatusBadge :value="tone(data.statement.status)" :text="data.statement.status_label" /> <small class="muted">{{ checkedNote(data.statement) }}</small></template></p>
      <p>截至 {{ data.through }}；期初 {{ data.totals.opening }} ＋ 收货 {{ data.totals.received }} － 退货 {{ data.totals.returned }} － 净付款 {{ data.totals.paid }} ＝ 期末 {{ data.totals.closing }} 元<template v-if="data.paid_methods?.length">；本月付款方式：{{ data.paid_methods.map((row: Row) => `${row.label} ${money(row.amount)}`).join('、') }}</template><template v-if="data.totals.invoiced != null">；累计已收票 {{ data.totals.invoiced }} 元，未收票 {{ data.totals.uninvoiced }} 元</template>。</p>
      <p v-if="data.statement?.status === 'confirmed' && data.rows.length" class="uninvoiced-note">{{ missing(data.totals) ? `对账金额已复核确认，还有 ${money(data.totals.uninvoiced)} 元没有收到发票。` : '对账金额已复核确认，发票已齐。' }}<template v-if="data.statement.check_reason"> 采购备注：{{ data.statement.check_reason }}</template><template v-if="data.statement.review_note"> · 复核意见：{{ data.statement.review_note }}</template></p>
      <el-alert v-if="data.statement?.status === 'pending_review'" :title="`采购员${data.statement.submitted_by ? `（${data.statement.submitted_by}）` : ''}已提交对账，等待采购经理复核。${data.statement.batch_codes ? '本批 ' + data.statement.batch_codes.join('、') + '，合计 ' + money(data.statement.batch_closing) + ' 元。' : ''}`" type="warning" :closable="false" />
      <el-alert v-else-if="data.statement?.status === 'rejected'" :title="`本月对账已被采购经理${data.statement.reviewed_by ? `（${data.statement.reviewed_by}）` : ''}退回${data.statement.review_note ? `：${data.statement.review_note}` : ''}，请采购重新核对后再次提交。`" type="error" :closable="false" />
      <el-alert v-else-if="canConfirm() && data.rows.length && data.statement && data.statement.status !== 'confirmed'" :title="data.statement.status === 'partial' || data.statement.checked_purchases?.length ? '请勾选已对账复核的采购单确认付款。尚未对账或有变动的单据请先由采购核对并经采购经理复核。' : data.statement.status === 'changed' ? '采购对账后收退货或付款有变动，请采购重新对账并经采购经理复核后再确认付款。' : '采购尚未完成本月对账与采购经理复核，完成后才能确认付款。'" type="warning" :closable="false" />
      <p class="muted">按该供应商跨项目汇总，不受外层项目筛选影响；仅具项目经理身份时查看负责或参与项目。以合格收货及退货供应商贷项计账，隔离品、未收货合同额不计入；负余额表示预付净额。流程：采购发起对账 → 采购经理复核通过 → 财务「确认月度对账」生成付款依据。</p>
      <div class="toolbar">
        <span v-if="incoming?.name && incoming.purchases.length === chosen.length && chosen.every(row => incoming?.purchases.includes(row.purchase))" class="muted">已按来件「{{ incoming.name }}」选中本批采购单</span>
        <strong>{{ chosen.length ? `仅打印、导出和比对所选 ${chosen.length} 单` : '打印、导出和比对整月' }}</strong>
        <router-link class="el-button" :to="{ path: '/purchases/statement-print', query: { kind: 'supplier', supplier: String(data.supplier), month: String(data.month), buy: data.kind, ...outputScope } }">打印对账函</router-link>
        <el-button :loading="exporting" @click="exportReport('xlsx')">导出 Excel</el-button>
        <el-button :loading="exporting" @click="exportReport('xlsx', true)">导出收退货明细 (Excel)</el-button>
        <el-button :loading="exporting" @click="exportReport('csv')">导出 CSV</el-button>
      </div>
      <div v-if="rows.length" class="po-tools">
        <div class="toolbar">
          <label class="idle-check"><input type="checkbox" aria-label="全选采购单" :checked="chosen.length === rows.length" :indeterminate="chosen.length > 0 && chosen.length < rows.length" @change="selectRows(chosen.length === rows.length ? [] : rows)">全选</label>
          <el-button v-if="canCheck()" :disabled="!rows.some(r => !checked(r))" @click="selectRows(rows.filter(r => !checked(r)))">选待对账</el-button>
          <el-button v-if="canConfirm()" :disabled="!rows.some(checked)" @click="selectRows(rows.filter(checked))">选已对账</el-button>
          <el-button :disabled="!chosen.length" @click="selectRows([])">清空选择</el-button>
          <el-button v-if="canReviewBatch(data.statement)" type="primary" @click="pmReview(detailRow, supplierName || `供应商 #${data.supplier}`)">复核通过</el-button>
          <el-button v-if="canReviewBatch(data.statement)" type="danger" plain @click="pmReject(detailRow, supplierName || `供应商 #${data.supplier}`)">退回重对</el-button>
          <el-button v-if="canCheck() && data.statement && data.statement.status !== 'confirmed' && data.statement.status !== 'pending_review'" type="primary" :disabled="!!chosen.length && !canCheckSelection" @click="checkDetail">{{ chosen.length ? '对账所选 PO' : data.statement.status === 'changed' || data.statement.status === 'rejected' ? '重新对账' : rows.length > 1 ? '整月对账' : '对账' }}</el-button>
          <el-button v-if="data.statement && canUncheck(data.statement)" @click="uncheck(detailRow, supplierName || `供应商 #${data.supplier}`)">撤销对账</el-button>
          <el-button v-if="canConfirm() && (data.statement?.status === 'confirmed' || canConfirmSelection)" type="primary" @click="confirm">{{ chosen.length ? '确认所选 PO' : '确认月度对账' }}</el-button>
        </div>
        <p aria-live="polite"><strong>已选 {{ chosen.length }} / {{ rows.length }} 单</strong>
          <template v-if="chosen.length"> · 期初 {{ money(pickedTotals.opening) }} ＋ 收货 {{ money(pickedTotals.received) }} － 退货 {{ money(pickedTotals.returned) }} － 净付款 {{ money(pickedTotals.paid) }} ＝ <strong>期末 {{ money(pickedTotals.closing) }} 元</strong> · 未收票 {{ money(pickedTotals.uninvoiced) }} 元</template>
          <span v-else> · 勾选下方采购单可缩小范围，未勾选时按整月处理。</span>
        </p>
        <small v-if="(canCheck() || canConfirm()) && chosen.length && !canCheckSelection && !canConfirmSelection">办理对账或确认付款时，请分开选择已对账和待对账单据。</small>
        <small v-if="chosen.length">跨项目同一原 PO 请按需勾选各项目行。</small>
      </div>
      <SupplierPayment v-if="canFinance()" :key="`pay:${data.supplier}:${data.kind}:${data.month}`" :purchases="selected" :supplier="data.supplier" :kind="data.kind" :month="data.month" :name="supplierName || `供应商 #${data.supplier}`" @saved="paid" />
      <SupplierStatementCompare :incoming="incoming" :purchases="outputScope.purchases" :key="`${data.supplier}:${data.kind}:${data.month}`" :supplier="data.supplier" :kind="data.kind" :month="data.month" />
      <section v-if="data.po_totals?.length" aria-label="跨项目 PO 汇总">
        <h3>跨项目 PO 汇总</h3>
        <ul class="monthly-cards">
          <li v-for="po in data.po_totals" :key="po.original_po">
            <strong>{{ po.original_po }} · {{ po.projects.join('、') }}</strong>
            <dl><div v-for="(label, key) in amountColumns" :key="key"><dt>{{ label }}</dt><dd>{{ money(po[key]) }}</dd></div></dl>
            <el-button v-if="canFinance() && invoiceParts(po).length > 1" type="primary" plain @click="invoice(po)">合并收票</el-button>
          </li>
        </ul>
        <p class="muted">汇总仅含本月有发生额或余额的可见分单。财务确认后可在银行支出流水选择「按原 PO 付款核销」。</p>
      </section>
      <BusinessTable v-if="!narrow" label="供应商月结" :data="data.rows" max-height="450" stripe>
        <el-table-column label="勾选" width="62" fixed="left">
          <template #default="{ row }"><input v-model="selected" type="checkbox" :value="row.purchase" :aria-label="'选择 ' + row.code"></template>
        </el-table-column>
        <el-table-column label="对账状态" width="115"><template #default="{ row }"><StatusBadge :value="checked(row) ? 'confirmed' : pendingReview(row) ? 'submitted' : 'pending'" :text="checked(row) ? '已复核' : pendingReview(row) ? '待经理复核' : '待对账'" /></template></el-table-column>
        <el-table-column prop="project_name" label="项目" /><el-table-column prop="code" label="采购单" /><el-table-column v-if="data.po_totals?.length" prop="original_po" label="原 PO" /><el-table-column v-for="(label, key) in { opening: '期初', received: '收货', returned: '退货', paid: '净付款', closing: '期末', invoiced: '已收票', uninvoiced: '未收票' }" :key="key" :prop="key" :label="label" /><el-table-column label="原单"><template #default="{ row }"><router-link v-if="canEntryLink()" :to="{ path: '/finance', query: { section: 'entries', resource: 'entries', focus: row.entry } }">核对应付</router-link><router-link v-else :to="{ path: '/purchases', query: { section: 'orders', resource: 'purchases', focus: row.purchase } }">查看采购单</router-link></template></el-table-column></BusinessTable>
      <ul v-else class="monthly-cards" aria-label="供应商月结明细"><li v-for="row in data.rows" :key="row.code"><label class="idle-check"><input v-model="selected" type="checkbox" :value="row.purchase" :aria-label="'选择 ' + row.code">{{ checked(row) ? '已复核' : pendingReview(row) ? '待经理复核' : '待对账' }}</label> <strong>{{ row.code }} · {{ row.project_name }}{{ row.original_po && row.original_po !== row.code ? ` · 原 PO ${row.original_po}` : '' }}</strong><dl><template v-for="(label, key) in { opening: '期初', received: '收货', returned: '退货', paid: '净付款', closing: '期末', invoiced: '已收票', uninvoiced: '未收票' }" :key="key"><div><dt>{{ label }}</dt><dd>{{ row[key] }}</dd></div></template></dl><router-link v-if="canEntryLink()" :to="{ path: '/finance', query: { section: 'entries', resource: 'entries', focus: row.entry } }">核对应付</router-link><router-link v-else :to="{ path: '/purchases', query: { section: 'orders', resource: 'purchases', focus: row.purchase } }">查看采购单</router-link></li></ul>
    </template>
    <ActionDialog :command="command" @close="command = null" @saved="saved" />
  </section>
</template>
<style scoped>
.po-tools { padding: 12px; margin: 12px 0; border: 1px solid var(--surface-border); border-radius: 8px; }
.po-tools p { margin: 8px 0 0; font-variant-numeric: tabular-nums; }
.po-tools small { display: block; margin-top: 6px; color: var(--ink-3); }
input[type=checkbox] { width: 18px; height: 18px; cursor: pointer; }
.monthly-filters { align-items: flex-start; gap: 12px; }
.supplier-picker, .month-picker { display: flex; align-items: flex-start; gap: 8px; }
.supplier-picker > span, .month-picker > span { line-height: 38px; white-space: nowrap; }
.supplier-picker :deep(.remote-select) { width: min(360px, 70vw); }
.monthly-cards { list-style: none; margin: 0 0 12px; padding: 0; display: grid; gap: 10px; }
.monthly-cards li { border: 1px solid var(--surface-border); border-radius: 8px; padding: 10px 12px; }
.monthly-cards strong { display: block; overflow-wrap: anywhere; }
.monthly-cards dl { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px 10px; margin: 8px 0; }
.monthly-cards dt { font-size: 11px; color: var(--ink-4); }
.monthly-cards dd { margin: 0; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.card-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.idle-check { display: inline-flex; align-items: center; gap: 6px; }
.record-secondary { display: block; color: var(--ink-4); }
.monthly-cards a { display: inline-flex; align-items: center; min-height: 40px; }
@media (max-width: 600px) {
  .toolbar { flex-direction: column; align-items: stretch; gap: 12px; }
  .toolbar label { display: flex; flex-direction: column; gap: 6px; }
  .supplier-picker > span, .month-picker > span { line-height: 1.4; }
  .toolbar .supplier-picker :deep(.remote-select) { width: 100%; }
  .toolbar .supplier-picker :deep(.remote-input input) { min-height: 40px; }
  .toolbar :deep(.el-date-editor) { width: 100%; }
  .toolbar :deep(.el-date-editor .el-input__wrapper) { min-height: 40px; }
  .toolbar :deep(.el-date-editor input) { border: 0; box-shadow: none; padding: 0; min-height: 0; background: transparent; }
  .toolbar label.idle-check { flex-direction: row; justify-content: flex-start; align-items: center; }
  .toolbar label.idle-check select { flex: 1; }
  .toolbar .el-button { min-height: 40px; }
}
.uninvoiced-note { overflow-wrap: anywhere; }
</style>
