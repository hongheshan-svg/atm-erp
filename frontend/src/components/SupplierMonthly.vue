<script setup lang="ts">
import BusinessTable from './BusinessTable.vue'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useNarrow } from '../utils/media'
import { ElDatePicker } from 'element-plus'
import { download, read } from '../api'
import { message } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import RemoteSelect from './RemoteSelect.vue'
import StatusBadge from './StatusBadge.vue'
import { can } from '../session'
import { today } from '../forms'
import { dateTimeText } from '../utils/datetime'
import { money } from '../utils/money'
// 往来单位统一走 RemoteSelect（见 modules/shared）：按输入分页搜索非客户单位，不再每次打开都整表下载。
// 不限在用：已停用的供应商仍可能有待月结的收货和付款。
const notCustomer = (partner: Row) => partner.kind !== 'customer'
const supplier = ref<string | number>(), month = ref(today().slice(0, 7))
// 报告抬头用的供应商名称：报告本身只带 ID，查询时一并读取所选供应商资料（读不到只显示编号，不影响报告）。
const supplierName = ref('')
// 不选供应商时列出当月全部供应商（overview），选了供应商看该家逐单明细（data）。
const overview = ref<Row | null>(null), statusFilter = ref(''), showIdle = ref(false)
const data = ref<Row | null>(null), error = ref(''), busy = ref(false), exporting = ref(false), command = ref<Command | null>(null)
const feedback = ref('')
let generation = 0
// 手机宽度：月份用中文月份选择器并让标签在输入框上方，明细改为逐行卡片，免得表格横滚。
const narrow = useNarrow()
const canEntryLink = () => can(['admin', 'finance', 'general_manager', 'manager'])
watch([supplier, month], () => { generation++; data.value = null; overview.value = null; command.value = null; busy.value = false; feedback.value = '' }, { flush: 'sync' })
onBeforeUnmount(() => { generation++ })
onMounted(() => { void load() })
const canCheck = () => can(['admin', 'finance'])
const allRows = computed<Row[]>(() => overview.value?.rows || [])
const idleCount = computed(() => allRows.value.filter(row => !row.active).length)
const shownRows = computed(() => allRows.value.filter(row => (showIdle.value || row.active) && (!statusFilter.value || row.status === statusFilter.value)))
const checkedCount = computed(() => allRows.value.filter(row => row.active && row.status === 'confirmed').length)
const amountColumns = { opening: '期初', received: '收货', returned: '退货', paid: '净付款', closing: '期末' }
// 已对账绿色、未对账橙色、对账后收退货或付款有变动红色。
const tone = (status: unknown) => ({ confirmed: 'confirmed', changed: 'overdue' } as Record<string, string>)[String(status)] || 'pending'
const checkedNote = (row: Row) => (row.confirmed_at ? `${row.confirmed_by} ${dateTimeText(row.confirmed_at, '')}`.trim() : '')
function openDetail(row: Row) {
  supplier.value = row.supplier
  void load()
}
function backToAll() {
  supplier.value = undefined
  void load()
}
// 「对账」只登记已与供应商账单核对无误，不生成付款依据；付款仍走明细里的「确认月度对账」。
function check(row: Row, name: string) {
  command.value = {
    title: '登记已对账', submitLabel: '金额无误，已对账', path: '/business/reconciliations/supplier-monthly/check/',
    subject: `${name} · ${month.value}`,
    fields: [{ key: 'reason', label: '备注', type: 'textarea', optional: true, placeholder: '选填，如供应商对账单编号' }],
    prepare: values => ({ supplier: row.supplier, month: month.value, expected_snapshot: row.check_hash, ...(values.reason ? { reason: values.reason } : {}) }),
    notice: { type: 'info', text: `请与供应商对账单核对：期初 ${money(row.opening)} ＋ 收货 ${money(row.received)} － 退货 ${money(row.returned)} － 净付款 ${money(row.paid)} ＝ 期末 ${money(row.closing)} 元。只登记已核对，不生成付款依据。` },
  }
}
function uncheck(row: Row, name: string) {
  command.value = {
    title: '撤销对账', path: '/business/reconciliations/supplier-monthly/uncheck/', subject: `${name} · ${month.value}`,
    fields: [{ key: 'reason', label: '撤销原因', type: 'textarea' }],
    prepare: values => ({ supplier: row.supplier, month: month.value, reason: values.reason }),
    notice: { type: 'info', text: '只撤销已核对标记，不影响已生成的付款依据和付款记录。' },
  }
}
const detailRow = computed<Row>(() => ({ ...data.value?.statement, ...data.value?.totals, supplier: data.value?.supplier }))
async function load() {
  const current = ++generation
  busy.value = true; error.value = ''; data.value = null; overview.value = null
  try {
    if (supplier.value == null || supplier.value === '') {
      const report = await read('/business/reconciliations/supplier-monthly/', { month: month.value })
      if (current === generation) overview.value = report
      return
    }
    const [report, partner] = await Promise.all([
      read('/business/reconciliations/supplier-monthly/', { supplier: supplier.value, month: month.value }),
      read(`/business/partners/${encodeURIComponent(String(supplier.value))}/`).catch(() => null),
    ])
    if (current === generation) { data.value = report; supplierName.value = String(partner?.name || '') }
  }
  catch (e) { if (current === generation) error.value = message(e) } finally { if (current === generation) busy.value = false }
}
async function exportReport(fileFormat: 'xlsx' | 'csv', detail = false) {
  if (exporting.value) return
  const single = supplier.value != null && supplier.value !== ''
  exporting.value = true; error.value = ''
  try {
    await download(
      '/business/reconciliations/supplier-monthly/',
      `供应商月度对账${detail ? '明细' : ''}-${single ? supplierName.value || supplier.value : '全部供应商'}-${month.value}.${fileFormat}`,
      { ...(single ? { supplier: supplier.value } : {}), month: month.value, file_format: fileFormat, ...(detail ? { detail: 'true' } : {}) },
    )
  } catch (e) { error.value = message(e) } finally { exporting.value = false }
}
function confirm() {
  const report = data.value!
  if (!report || String(report.supplier) !== String(supplier.value) || report.month !== month.value) return
  command.value = { title: '确认供应商月度对账', draftScope: `supplier:${report.supplier}:${report.month}`, path: '/business/reconciliations/supplier-monthly/',
    subject: `${supplierName.value || report.supplier} · ${report.month}`,
    fields: [{ key: 'counterparty_balance', label: '供应商确认的期末余额' }, { key: 'reason', label: '核对依据与说明', type: 'textarea', optional: true, placeholder: '选填；不填按「月结确认」记录' }],
    prepare: values => ({ ...values, supplier: report.supplier, month: report.month, expected_snapshot: report.snapshot_hash }),
    notice: { type: 'info', text: '按原收退货与付款核对。差异为零时，按各原应付当前可结算金额生成已确认对账单，作为付款依据；不新增款项或付款。负余额和未收货预付继续从原应付处理。' },
  }
}
function saved(result: Row) {
  if (!Array.isArray(result.reconciliations)) {
    feedback.value = command.value?.path.endsWith('/uncheck/') ? '已撤销对账标记。' : '已登记对账。'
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
  void load()
}
</script>
<template>
  <section class="panel" aria-label="供应商月度对账">
    <h2>供应商月度对账</h2>
    <form class="toolbar monthly-filters" @submit.prevent="load"><label class="supplier-picker"><span>供应商（选填）</span><RemoteSelect v-model="supplier" path="/business/partners/" label="对账供应商" :accept="notCustomer" commit-on-select /></label><label class="month-picker"><span>月份</span><input v-if="!narrow" v-model="month" required type="month" aria-label="对账月份"><ElDatePicker v-else v-model="month" type="month" value-format="YYYY-MM" format="YYYY年MM月" :clearable="false" aria-label="对账月份" placeholder="选择月份" /></label><el-button native-type="submit" :loading="busy">查询月度对账</el-button></form>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <el-alert v-if="feedback" :title="feedback" type="info" :closable="false" />
    <template v-if="overview">
      <p>{{ overview.month }} 截至 {{ overview.through }}：当月有往来的供应商 {{ allRows.length - idleCount }} 家，已对账 {{ checkedCount }} 家。<span class="muted">按供应商对账单逐家核对，金额无误点「对账」登记；点「查看明细」可看逐单金额。</span></p>
      <div class="toolbar">
        <label class="idle-check">对账状态 <select v-model="statusFilter" aria-label="对账状态"><option value="">全部</option><option value="pending">未对账</option><option value="confirmed">已对账</option><option value="changed">对账后有变动</option></select></label>
        <label v-if="idleCount" class="idle-check"><input v-model="showIdle" type="checkbox">显示当月无往来、仍有余额的 {{ idleCount }} 家</label>
        <el-button :loading="exporting" @click="exportReport('xlsx')">导出 Excel</el-button>
      </div>
      <p v-if="!shownRows.length" class="muted" role="status">没有符合条件的供应商。</p>
      <BusinessTable v-else-if="!narrow" label="当月供应商对账" :data="shownRows" max-height="560" stripe>
        <el-table-column label="供应商" min-width="200"><template #default="{ row }"><strong>{{ row.supplier_name }}</strong><small class="record-secondary">{{ row.supplier_code }} · {{ row.orders }} 张采购单</small></template></el-table-column>
        <el-table-column v-for="(label, key) in amountColumns" :key="key" :label="label" min-width="105" align="right"><template #default="{ row }">{{ money(row[key]) }}</template></el-table-column>
        <el-table-column label="对账状态" min-width="150"><template #default="{ row }"><StatusBadge :value="tone(row.status)" :text="row.status_label" /><small v-if="checkedNote(row)" class="record-secondary">{{ checkedNote(row) }}</small></template></el-table-column>
        <el-table-column label="操作" width="230"><template #default="{ row }"><el-button v-if="canCheck() && row.status !== 'confirmed'" link type="primary" @click="check(row, row.supplier_name)">{{ row.status === 'changed' ? '重新对账' : '对账' }}</el-button><el-button v-if="canCheck() && row.status !== 'pending'" link @click="uncheck(row, row.supplier_name)">撤销</el-button><el-button link type="primary" @click="openDetail(row)">查看明细</el-button></template></el-table-column>
      </BusinessTable>
      <ul v-else class="monthly-cards" aria-label="当月供应商对账"><li v-for="row in shownRows" :key="row.supplier"><strong>{{ row.supplier_name }}</strong><StatusBadge :value="tone(row.status)" :text="row.status_label" /> <small v-if="checkedNote(row)" class="muted">{{ checkedNote(row) }}</small><dl><template v-for="(label, key) in amountColumns" :key="key"><div><dt>{{ label }}</dt><dd>{{ money(row[key]) }}</dd></div></template></dl><div class="card-actions"><el-button v-if="canCheck() && row.status !== 'confirmed'" type="primary" plain @click="check(row, row.supplier_name)">{{ row.status === 'changed' ? '重新对账' : '对账' }}</el-button><el-button v-if="canCheck() && row.status !== 'pending'" @click="uncheck(row, row.supplier_name)">撤销</el-button><el-button @click="openDetail(row)">查看明细</el-button></div></li></ul>
    </template>
    <template v-if="data">
      <el-button link type="primary" @click="backToAll">← 返回当月全部供应商</el-button>
      <p>当前报告：{{ supplierName || `供应商 #${data.supplier}` }} · {{ data.month }}<template v-if="data.statement"> · <StatusBadge :value="tone(data.statement.status)" :text="data.statement.status_label" /> <small class="muted">{{ checkedNote(data.statement) }}</small></template></p>
      <p>截至 {{ data.through }}；期初 {{ data.totals.opening }} ＋ 收货 {{ data.totals.received }} － 退货 {{ data.totals.returned }} － 净付款 {{ data.totals.paid }} ＝ 期末 {{ data.totals.closing }} 元<template v-if="data.totals.invoiced != null">；累计已收票 {{ data.totals.invoiced }} 元，未收票 {{ data.totals.uninvoiced }} 元</template>。</p>
      <p class="muted">按该供应商跨项目汇总，不受外层项目筛选影响；仅具项目经理身份时查看负责或参与项目。以合格收货及退货供应商贷项计账，隔离品、未收货合同额不计入；负余额表示预付净额。采购可查询与导出对账单核对差异，「对账」只登记已与供应商核对；需要付款时由财务「确认月度对账」生成付款依据。</p>
      <div class="toolbar">
        <router-link class="el-button" :to="{ path: '/purchases/statement-print', query: { kind: 'supplier', supplier: String(data.supplier), month: String(data.month) } }">打印对账函</router-link>
        <el-button :loading="exporting" @click="exportReport('xlsx')">导出 Excel</el-button>
        <el-button :loading="exporting" @click="exportReport('xlsx', true)">导出收退货明细 (Excel)</el-button>
        <el-button :loading="exporting" @click="exportReport('csv')">导出 CSV</el-button>
        <el-button v-if="canCheck() && data.rows.length && data.statement && data.statement.status !== 'confirmed'" type="primary" plain @click="check(detailRow, supplierName || `供应商 #${data.supplier}`)">{{ data.statement.status === 'changed' ? '重新对账' : '对账' }}</el-button>
        <el-button v-if="can(['admin', 'finance']) && data.rows.length" type="primary" @click="confirm">确认月度对账</el-button>
      </div>
      <BusinessTable v-if="!narrow" label="供应商月结" :data="data.rows" max-height="450" stripe><el-table-column prop="project_name" label="项目" /><el-table-column prop="code" label="采购单" /><el-table-column v-for="(label, key) in { opening: '期初', received: '收货', returned: '退货', paid: '净付款', closing: '期末', invoiced: '已收票', uninvoiced: '未收票' }" :key="key" :prop="key" :label="label" /><el-table-column label="原单"><template #default="{ row }"><router-link v-if="canEntryLink()" :to="{ path: '/finance', query: { section: 'entries', resource: 'entries', focus: row.entry } }">核对应付</router-link><router-link v-else :to="{ path: '/purchases', query: { section: 'orders', resource: 'purchases', focus: row.purchase } }">查看采购单</router-link></template></el-table-column></BusinessTable>
      <ul v-else class="monthly-cards" aria-label="供应商月结明细"><li v-for="row in data.rows" :key="row.code"><strong>{{ row.code }} · {{ row.project_name }}</strong><dl><template v-for="(label, key) in { opening: '期初', received: '收货', returned: '退货', paid: '净付款', closing: '期末', invoiced: '已收票', uninvoiced: '未收票' }" :key="key"><div><dt>{{ label }}</dt><dd>{{ row[key] }}</dd></div></template></dl><router-link v-if="canEntryLink()" :to="{ path: '/finance', query: { section: 'entries', resource: 'entries', focus: row.entry } }">核对应付</router-link><router-link v-else :to="{ path: '/purchases', query: { section: 'orders', resource: 'purchases', focus: row.purchase } }">查看采购单</router-link></li></ul>
    </template>
    <ActionDialog :command="command" @close="command = null" @saved="saved" />
  </section>
</template>
<style scoped>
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
</style>
