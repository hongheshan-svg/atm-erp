<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { download, read } from '../api'
import { can } from '../session'
import { pageSize } from '../pagination'
import { useNarrow } from '../utils/media'
import { money } from '../utils/money'
import { message } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import BusinessTable from './BusinessTable.vue'
import ListPagination from './ListPagination.vue'
import RemoteSelect from './RemoteSelect.vue'

const props = defineProps<{ revision?: number }>()
const emit = defineEmits<{ changed: [] }>()

const notSupplier = (partner: Row) => partner.kind !== 'supplier'
const narrow = useNarrow()
const customer = ref<string | number>()
const search = ref('')
const onlyUnsettled = ref(false)
const overdueOnly = ref(false)
const page = ref(1)
const count = ref(0)
const rows = ref<Row[]>([])
const totals = ref<Row | null>(null)
const busy = ref(false)
const exporting = ref(false)
const error = ref('')
const command = ref<Command | null>(null)

const canFinanceAct = computed(() => can(['admin', 'finance']))
const canProjectLink = computed(() => can(['admin', 'finance', 'general_manager', 'manager']))

interface ContractGroup { sale: number | string; first: Row; rows: Row[]; net: number; paid: number; balance: number }

// 后端按合同分页并保证同一合同的节点相邻；这里把节点归并到合同，合同级信息只显示一次。
const groups = computed<ContractGroup[]>(() => {
  const result: ContractGroup[] = []
  for (const row of rows.value) {
    let group = result[result.length - 1]
    if (!group || group.sale !== row.sale) {
      group = { sale: row.sale, first: row, rows: [], net: 0, paid: 0, balance: 0 }
      result.push(group)
    }
    group.rows.push(row)
    group.net += Number(row.net_amount) || 0
    group.paid += Number(row.paid) || 0
    group.balance += Number(row.balance) || 0
  }
  return result
})
const groupOf = computed(() => {
  const map = new Map<number | string, { index: number; group: ContractGroup }>()
  groups.value.forEach((group, index) => map.set(group.sale, { index, group }))
  return map
})
const rowOffset = computed(() => (page.value - 1) * pageSize.value)
// 前 4 列（序号、客户/合同、项目/交付、合同开票）是合同级信息，同一合同纵向合并。
const CONTRACT_COLUMNS = 4
function spanMethod({ row, columnIndex }: { row: Row; columnIndex: number }) {
  if (columnIndex >= CONTRACT_COLUMNS) return [1, 1]
  const group = groupOf.value.get(row.sale)?.group
  if (!group) return [1, 1]
  return group.first === row ? [group.rows.length, 1] : [0, 0]
}
function rowClass({ row }: { row: Row }) {
  return groupOf.value.get(row.sale)?.group.first === row ? 'cr-group-start' : ''
}
function contractNumber(row: Row) {
  return (groupOf.value.get(row.sale)?.index ?? 0) + rowOffset.value + 1
}

let generation = 0
onBeforeUnmount(() => { generation++ })

function queryParams(includePage = true) {
  return {
    ...(customer.value != null && customer.value !== '' ? { customer: customer.value } : {}),
    ...(search.value.trim() ? { search: search.value.trim() } : {}),
    ...(onlyUnsettled.value ? { only_unsettled: 'true' } : {}),
    ...(overdueOnly.value ? { overdue: 'true' } : {}),
    ...(includePage ? { page: page.value, page_size: pageSize.value } : {}),
  }
}

async function load() {
  if (!can(['admin', 'finance', 'general_manager', 'manager', 'sales_manager'])) return
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const result = await read('/business/sales/customer-reconciliation/', queryParams(true))
    if (current !== generation) return
    rows.value = Array.isArray(result?.results) ? result.results : []
    count.value = Number(result?.count) || 0
    totals.value = result?.totals || null
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

function submitFilter() {
  page.value = 1
  void load()
}

function resetFilters() {
  customer.value = undefined
  search.value = ''
  onlyUnsettled.value = false
  overdueOnly.value = false
  page.value = 1
  void load()
}

async function exportStatement(fileFormat: 'xlsx' | 'csv') {
  if (exporting.value) return
  exporting.value = true
  error.value = ''
  try {
    await download('/business/sales/customer-reconciliation/', `客户对账单.${fileFormat}`, {
      ...queryParams(false),
      file_format: fileFormat,
    })
  } catch (e) {
    error.value = message(e)
  } finally {
    exporting.value = false
  }
}

function duePrimary(row: Row) {
  if (row.awaiting_trigger) return `预计 ${row.due_date || row.planned_date || '—'}`
  return row.due_date || '—'
}

function dueTrigger(row: Row) {
  if (!row.awaiting_trigger) return ''
  return `待${row.trigger_label || '触发事件'} + ${row.trigger_days ?? 0} 天`
}

function statusTone(status: string) {
  if (status === 'overdue' || status === 'refund') return 'tone-danger'
  if (status === 'open' || status === 'awaiting') return 'tone-warning'
  return 'tone-ok'
}

function reconciliationText(row: Row) {
  const rec = row.latest_reconciliation
  if (!rec) return '—'
  return `${rec.code} · ${rec.status === 'confirmed' ? '已确认' : '待确认'}`
}

function draftReconciliation(row: Row) {
  return (Array.isArray(row.reconciliations) ? row.reconciliations : []).find((rec: Row) => rec.status === 'draft') || null
}

function openCreateReconciliation(row: Row) {
  const numericBalance = Number(row.balance)
  const isRefund = numericBalance < 0
  command.value = {
    title: isRefund ? '发起客户退款对账' : '发起客户应收对账',
    path: '/business/reconciliations/',
    subject: `${row.customer_name} · ${row.project_name} · ${row.title}`,
    fields: [
      { key: 'counterparty_balance', label: isRefund ? '客户确认待退金额（负数）' : '客户确认未收余额', initial: String(row.balance) },
      { key: 'approved_amount', label: '本次核准结算额度', initial: Math.abs(numericBalance).toFixed(2) },
      { key: 'basis', label: '对账依据', type: 'textarea', optional: true, placeholder: '如合同节点、验收单或客户确认邮件' },
      { key: 'reason', label: '说明', type: 'textarea', optional: true, placeholder: '选填；不填按「发起对账」记录' },
    ],
    prepare: values => ({
      ...values,
      entry: row.entry,
      kind: isRefund ? 'refund' : 'settlement',
    }),
  }
}

function openConfirmReconciliation(row: Row, rec: Row) {
  command.value = {
    title: `确认客户对账单 ${rec.code}`,
    path: `/business/reconciliations/${rec.id}/confirm/`,
    subject: `${row.customer_name} · ${row.project_name} · ${row.title}`,
    fields: [
      { key: 'reason', label: '确认说明', type: 'textarea', optional: true, placeholder: '选填；不填按「确认对账」记录' },
    ],
    notice: { type: 'info', text: `将确认对账单 ${rec.code}（核准额度 ¥ ${money(rec.approved_amount)}）；实际客户收款与银行认领请在收付款页办理。` },
  }
}

function onSaved() {
  ElMessage.success('客户对账单已更新。')
  emit('changed')
  void load()
}

watch(pageSize, () => { page.value = 1; void load() })
watch(() => props.revision, () => { void load() })
void load()
</script>
<template>
  <section class="panel customer-reconciliation" aria-label="客户对账">
    <div class="cr-header">
      <div>
        <h2>客户对账</h2>
        <p class="muted">
          按已签约销售合同与项目应收节点汇总回款进度，支持按客户筛选与导出对账单。
          <template v-if="canFinanceAct">财务可直接发起或确认客户对账；实际收款与银行认领请在<router-link to="/finance?section=entries">收付款</router-link>办理。</template>
          <template v-else>销售经理仅查看本人负责销售单的客户应收明细；正式对账确认与收款登记由财务处理。</template>
        </p>
      </div>
      <div class="toolbar">
        <router-link class="el-button" :to="{ path: '/sales/statement-print', query: { kind: 'customer', ...queryParams(false) } }">打印对账函</router-link>
        <el-button :loading="exporting" @click="exportStatement('xlsx')">导出 Excel</el-button>
        <el-button :loading="exporting" @click="exportStatement('csv')">导出 CSV</el-button>
        <el-button :loading="busy" @click="load">刷新</el-button>
      </div>
    </div>

    <div v-if="totals" class="cr-totals" aria-label="客户对账汇总">
      <div class="cr-metric"><span>已签约合同额</span><strong>¥ {{ money(totals.contract_amount) }}</strong><small>共 {{ totals.sale_count }} 张销售单（不含取消项目）</small></div>
      <div class="cr-metric"><span>净应收总额</span><strong>¥ {{ money(totals.receivable_amount) }}</strong><small>{{ totals.sale_count }} 个合同 · {{ totals.row_count }} 个收款节点</small></div>
      <div class="cr-metric"><span>已回款</span><strong>¥ {{ money(totals.paid_amount) }}</strong><small>客户累计净收款</small></div>
      <div class="cr-metric"><span>待收余额</span><strong>¥ {{ money(totals.balance_amount) }}</strong><small :class="{ 'tone-danger': Number(totals.overdue_amount) > 0 }">其中已逾期 ¥ {{ money(totals.overdue_amount) }}</small></div>
      <div v-if="totals.invoiced_amount != null" class="cr-metric"><span>合同已开票</span><strong>¥ {{ money(totals.invoiced_amount) }}</strong><small>合同未开票 ¥ {{ money(totals.uninvoiced_amount) }}</small></div>
      <div v-if="Number(totals.refund_amount) > 0" class="cr-metric tone-danger"><span>待退客户款</span><strong>¥ {{ money(totals.refund_amount) }}</strong><small>多收或减额取消产生的应退金额</small></div>
    </div>

    <form class="toolbar cr-filters" @submit.prevent="submitFilter">
      <label class="cr-customer-picker">
        <span>客户</span>
        <RemoteSelect v-model="customer" path="/business/partners/" label="对账客户" :accept="notSupplier" commit-on-select @update:model-value="submitFilter" />
      </label>
      <input v-model="search" type="search" class="cr-search" aria-label="搜索客户对账" placeholder="搜索客户、销售单号、合同号、项目或节点" />
      <label class="cr-check"><input v-model="onlyUnsettled" type="checkbox" @change="submitFilter" />仅看未结</label>
      <label class="cr-check"><input v-model="overdueOnly" type="checkbox" @change="submitFilter" />仅看逾期</label>
      <el-button native-type="submit" type="primary" :loading="busy">查询</el-button>
      <el-button :disabled="busy" @click="resetFilters">重置</el-button>
    </form>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="busy && !rows.length" role="status">正在加载客户对账…</p>
    <p v-else-if="!rows.length && !error" class="muted" role="status">当前筛选条件下暂无客户应收节点。</p>

    <BusinessTable v-if="rows.length && !narrow" label="客户对账明细" :data="rows" :numbered="false" :span-method="spanMethod" :row-class-name="rowClass" border>
      <el-table-column label="序号" width="56" align="center" fixed="left">
        <template #default="{ row }">{{ contractNumber(row) }}</template>
      </el-table-column>
      <el-table-column label="客户 / 合同" min-width="210">
        <template #default="{ row }">
          <strong>{{ row.customer_name }}</strong>
          <small class="record-secondary">{{ row.sale_code }}<template v-if="row.contract_number"> · 合同 {{ row.contract_number }}</template></small>
          <small class="record-secondary">合同额 ¥ {{ money(row.contract_amount) }} · {{ groupOf.get(row.sale)?.group.rows.length }} 个收款节点</small>
          <small class="record-secondary">合计待收 <strong :class="{ 'tone-danger': (groupOf.get(row.sale)?.group.balance ?? 0) < 0 }">¥ {{ money(groupOf.get(row.sale)?.group.balance) }}</strong></small>
          <span v-if="!canFinanceAct" class="cr-contract-link">
            <router-link v-if="canProjectLink" :to="`/projects/${row.project}`">打开项目</router-link>
            <router-link v-else :to="{ path: '/sales', query: { section: 'orders', resource: 'sales', focus: row.sale } }">查看销售单</router-link>
          </span>
        </template>
      </el-table-column>
      <el-table-column label="项目 / 交付进度" min-width="190">
        <template #default="{ row }">
          <span>{{ row.project_code }} · {{ row.project_name }}</span>
          <small class="record-secondary">已发 {{ row.shipped_quantity }}/{{ row.equipment_quantity }} 台 · 已验收 {{ row.accepted_quantity }} 台</small>
        </template>
      </el-table-column>
      <el-table-column label="合同已开票 / 未开票" width="150" align="right">
        <template #default="{ row }">
          <span>{{ money(row.invoiced_amount) }}</span>
          <small class="record-secondary">未开 {{ money(row.uninvoiced_amount) }}</small>
        </template>
      </el-table-column>
      <el-table-column label="收款节点 / 到期日" min-width="190">
        <template #default="{ row }">
          <span>{{ row.title }}</span>
          <small class="record-secondary">{{ duePrimary(row) }}<template v-if="dueTrigger(row)"> · {{ dueTrigger(row) }}</template></small>
        </template>
      </el-table-column>
      <el-table-column label="状态" width="90">
        <template #default="{ row }">
          <span class="cr-status" :class="statusTone(row.status)">{{ row.status_label }}</span>
        </template>
      </el-table-column>
      <el-table-column label="净应收" width="115" align="right">
        <template #default="{ row }">{{ money(row.net_amount) }}</template>
      </el-table-column>
      <el-table-column label="已回款" width="115" align="right">
        <template #default="{ row }">{{ money(row.paid) }}</template>
      </el-table-column>
      <el-table-column label="待收 / 待退" width="120" align="right">
        <template #default="{ row }">
          <strong :class="{ 'tone-danger': row.overdue || Number(row.balance) < 0 }">{{ money(row.balance) }}</strong>
        </template>
      </el-table-column>
      <el-table-column label="对账单" min-width="130">
        <template #default="{ row }">{{ reconciliationText(row) }}</template>
      </el-table-column>
      <el-table-column v-if="canFinanceAct" label="操作" width="175" fixed="right">
        <template #default="{ row }">
          <div class="cr-row-actions">
            <el-button v-if="draftReconciliation(row)" size="small" type="primary" plain @click="openConfirmReconciliation(row, draftReconciliation(row)!)">确认对账</el-button>
            <el-button v-else-if="Number(row.balance) !== 0" size="small" plain @click="openCreateReconciliation(row)">发起对账</el-button>
            <router-link :to="{ path: '/finance', query: { section: 'entries', resource: 'entries', focus: row.entry } }">收付款</router-link>
          </div>
        </template>
      </el-table-column>
    </BusinessTable>

    <ul v-else-if="rows.length" class="cr-cards" aria-label="客户对账明细">
      <li v-for="group in groups" :key="group.sale" class="cr-card">
        <div class="cr-card-top">
          <strong>{{ group.first.customer_name }}</strong>
          <span class="record-secondary">{{ group.first.sale_code }}<template v-if="group.first.contract_number"> · 合同 {{ group.first.contract_number }}</template></span>
        </div>
        <p class="record-secondary">{{ group.first.project_code }} · {{ group.first.project_name }} · 已发 {{ group.first.shipped_quantity }}/{{ group.first.equipment_quantity }} · 已验收 {{ group.first.accepted_quantity }}</p>
        <dl class="cr-card-amounts">
          <div><dt>合同额</dt><dd>{{ money(group.first.contract_amount) }}</dd></div>
          <div><dt>合计待收/待退</dt><dd>{{ money(group.balance) }}</dd></div>
          <div><dt>合同已开票</dt><dd>{{ money(group.first.invoiced_amount) }}</dd></div>
          <div><dt>合同未开票</dt><dd>{{ money(group.first.uninvoiced_amount) }}</dd></div>
        </dl>
        <ul class="cr-nodes" :aria-label="`${group.first.sale_code} 收款节点`">
          <li v-for="row in group.rows" :key="row.entry" class="cr-node">
            <div class="cr-card-top">
              <span>{{ row.title }}</span>
              <span class="cr-status" :class="statusTone(row.status)">{{ row.status_label }}</span>
            </div>
            <p class="record-secondary">{{ duePrimary(row) }}<template v-if="dueTrigger(row)">（{{ dueTrigger(row) }}）</template></p>
            <p class="record-secondary">净应收 {{ money(row.net_amount) }} · 已回款 {{ money(row.paid) }} · 待收 <strong :class="{ 'tone-danger': row.overdue || Number(row.balance) < 0 }">{{ money(row.balance) }}</strong></p>
            <p v-if="row.latest_reconciliation" class="record-secondary">对账单 {{ reconciliationText(row) }}</p>
            <div v-if="canFinanceAct" class="cr-row-actions">
              <el-button v-if="draftReconciliation(row)" size="small" type="primary" plain @click="openConfirmReconciliation(row, draftReconciliation(row)!)">确认对账</el-button>
              <el-button v-else-if="Number(row.balance) !== 0" size="small" plain @click="openCreateReconciliation(row)">发起对账</el-button>
              <router-link :to="{ path: '/finance', query: { section: 'entries', resource: 'entries', focus: row.entry } }">收付款</router-link>
            </div>
          </li>
        </ul>
        <div v-if="!canFinanceAct" class="cr-row-actions">
          <router-link v-if="canProjectLink" :to="`/projects/${group.first.project}`">打开项目</router-link>
          <router-link v-else :to="{ path: '/sales', query: { section: 'orders', resource: 'sales', focus: group.first.sale } }">查看销售单</router-link>
        </div>
      </li>
    </ul>

    <ListPagination v-if="count > 0" :page="page" :total="count" @change="page = $event; load()" />
    <ActionDialog :command="command" @close="command = null" @saved="onSaved" />
  </section>
</template>
<style scoped>
.customer-reconciliation { display: flex; flex-direction: column; gap: 14px; }
.cr-header { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.cr-header h2 { margin: 0 0 4px; }
.cr-header p { margin: 0; font-size: 13px; line-height: 1.5; }
.cr-totals { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 10px; }
.cr-metric { display: flex; flex-direction: column; gap: 4px; padding: 12px 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); }
.cr-metric span { font-size: 12px; color: var(--ink-4); }
.cr-metric strong { font-size: 20px; font-variant-numeric: tabular-nums; color: var(--brand-ink); }
.cr-metric.tone-danger strong, .tone-danger { color: var(--risk); }
.cr-metric small { font-size: 12px; color: var(--ink-4); }
.cr-filters { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 10px; }
.cr-customer-picker { display: inline-flex; align-items: flex-start; gap: 8px; }
.cr-customer-picker > span { line-height: 38px; white-space: nowrap; }
.cr-customer-picker :deep(.remote-select) { width: min(260px, 68vw); }
.cr-search { min-width: 220px; max-width: none; flex: 1 1 220px; height: 38px; padding: 0 12px; border: 1px solid var(--field-line); border-radius: var(--r-field); font-size: 14px; }
.cr-check { display: inline-flex; align-items: center; gap: 6px; min-height: 38px; font-size: 13px; cursor: pointer; }
.cr-status { display: inline-flex; padding: 2px 8px; border-radius: 5px; font-size: 12px; font-weight: 500; white-space: nowrap; }
.cr-status.tone-danger { background: var(--risk-wash); color: var(--risk); }
.cr-status.tone-warning { background: var(--warn-wash); color: var(--warn); }
.cr-status.tone-ok { background: color-mix(in srgb, var(--ok, #16a34a) 12%, white); color: var(--ok, #15803d); }
.cr-row-actions { display: inline-flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.cr-cards { list-style: none; padding: 0; margin: 0; display: grid; gap: 10px; }
.cr-card { padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
.cr-card-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.cr-card-amounts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px 12px; margin: 4px 0; }
.cr-card-amounts dt { font-size: 11px; color: var(--ink-4); }
.cr-card-amounts dd { margin: 0; font-size: 13px; font-variant-numeric: tabular-nums; }
.cr-nodes { list-style: none; padding: 0; margin: 0; display: grid; gap: 6px; }
.cr-node { padding: 8px 10px; border-radius: 6px; background: var(--brand-wash-2); display: flex; flex-direction: column; gap: 4px; }
.cr-node p { margin: 0; }
.cr-contract-link { display: inline-block; margin-top: 4px; }
.customer-reconciliation :deep(.cr-group-start > td) { border-top: 2px solid var(--surface-border); }
@media (max-width: 600px) {
  .cr-totals { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .cr-customer-picker { flex-direction: column; align-items: stretch; width: 100%; gap: 4px; }
  .cr-customer-picker > span { line-height: 1.4; }
  .cr-customer-picker :deep(.remote-select) { width: 100%; }
  .cr-search { min-width: 0; width: 100%; flex-basis: 100%; }
}
</style>
