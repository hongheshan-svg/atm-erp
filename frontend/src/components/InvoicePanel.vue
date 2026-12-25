<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { all, read } from '../api'
import { today } from '../forms'
import { openDocumentPreview } from '../document-preview'
import { remote } from '../modules/shared'
import { pageSize } from '../pagination'
import { can } from '../session'
import { useNarrow } from '../utils/media'
import { money } from '../utils/money'
import { message } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import BusinessTable from './BusinessTable.vue'
import InvoiceMatchDialog from './InvoiceMatchDialog.vue'
import InvoicePurchaseDialog from './InvoicePurchaseDialog.vue'
import ListPagination from './ListPagination.vue'
import TransferTools from './TransferTools.vue'

const props = defineProps<{ projectId?: number; revision?: number }>()
const emit = defineEmits<{ changed: [] }>()

const narrow = useNarrow()
const canWrite = computed(() => can(['admin', 'finance']))
const direction = ref('')
const invoiceType = ref('')
const month = ref('')
const search = ref('')
const includeVoid = ref(false)
const page = ref(1)
const count = ref(0)
const rows = ref<Row[]>([])
const summary = ref<Row | null>(null)
const busy = ref(false)
const error = ref('')
const command = ref<Command | null>(null)
const matching = ref(false)
const choosing = ref<Row | null>(null)

let generation = 0
onBeforeUnmount(() => { generation++ })

function queryParams(includePage = true) {
  return {
    ...(props.projectId ? { project: props.projectId } : {}),
    ...(direction.value ? { direction: direction.value } : {}),
    ...(invoiceType.value ? { invoice_type: invoiceType.value } : {}),
    ...(month.value ? { month: month.value } : {}),
    ...(search.value.trim() ? { search: search.value.trim() } : {}),
    ...(includeVoid.value ? { include_void: 'true' } : {}),
    ...(includePage ? { page: page.value, page_size: pageSize.value } : {}),
  }
}

async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const res = await read('/business/invoices/', queryParams(true))
    if (current !== generation) return
    rows.value = Array.isArray(res?.results) ? res.results : []
    count.value = Number(res?.count) || 0
    summary.value = res?.summary || null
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
  direction.value = ''
  invoiceType.value = ''
  month.value = ''
  search.value = ''
  includeVoid.value = false
  page.value = 1
  void load()
}

// 收款节点下拉按已选项目收窄；同一项目返回同一个筛选函数，避免下拉反复重载。
const acceptAll = () => true
const nodeFilters = new Map<string, (row: Row) => boolean>()
function nodeFilterFor(data: Row) {
  const project = data.project == null || data.project === '' ? '' : String(data.project)
  if (!project) return acceptAll
  if (!nodeFilters.has(project)) nodeFilters.set(project, (row: Row) => String(row.project) === project)
  return nodeFilters.get(project)!
}

async function openAttach(row: Row) {
  error.value = ''
  try {
    const docs = await all('/business/documents/', { project: row.project, category: 'receipt' })
    command.value = {
      title: `${row.document ? '更换' : '上传'}发票附件 · ${row.invoice_number}`,
      path: `/business/invoices/${row.id}/attach/`,
      subject: `${row.direction_label} · ${row.partner_name} · ¥ ${money(row.amount)}`,
      fields: [{
        key: 'document',
        label: '发票扫描件 / PDF',
        type: 'select',
        upload: { context: { project: row.project }, category: 'receipt' },
        options: docs.map((d: Row) => ({ value: d.id, label: d.original_name })),
      }],
      initial: row.document ? { document: row.document } : {},
      notice: { type: 'info', text: '附件保存在该发票所属项目的结算凭证中；更换后原文件仍保留在项目附件里，并记录审计。' },
    }
  } catch (e) {
    error.value = message(e)
  }
}

function previewAttachment(row: Row) {
  if (row.document) openDocumentPreview(row.document, row.document_name)
}

function openCreate(dir: 'output' | 'input') {
  const isOut = dir === 'output'
  command.value = {
    title: isOut ? '登记销项开票（开给客户）' : '登记进项收票（供应商来票）',
    path: '/business/invoices/',
    fields: [
      {
        key: 'invoice_type',
        label: '发票类型',
        type: 'select',
        initial: 'vat_special',
        options: [
          { value: 'vat_special', label: '增值税专用发票' },
          { value: 'vat_normal', label: '增值税普通发票' },
          { value: 'other', label: '其他票据 / 收据' },
        ],
      },
      { key: 'invoice_number', label: '发票号码', placeholder: '20位全电发票号或纸质发票号' },
      { key: 'invoice_date', label: '开票日期', type: 'date', initial: today() },
      { key: 'amount', label: '含税金额（元）' },
      { key: 'tax_rate', label: '税率（%）', initial: '13.00', hint: '常见专票 13%、服务 6%、小规模 1%/3%；留空税额按含税价自动反算。' },
      { key: 'tax_amount', label: '税额（元，选填留空自动算）', optional: true },
      isOut
        ? remote('sale', '关联销售单（选填，选后自动带出客户与项目）', '/business/sales/', { optional: true })
        : remote('purchase', '采购单（选填，留空按已对账金额自动关联）', '/business/purchases/', { optional: true }),
      ...(isOut
        ? [remote('entry', '关联收款节点（选填，按预付款、验收款等节点开票）', '/business/entries/', {
            optional: true,
            remoteParams: { kind: 'receivable' },
            remoteFilterFor: nodeFilterFor,
            remoteLabel: (row: Row) => `${row.project_name} · ${row.title} · ¥ ${money(row.amount)}`,
            hint: '选了收款节点会自动带出该合同的销售单、客户和项目；同时选了销售单或项目时须属于同一合同。',
          })]
        : []),
      remote('partner', isOut ? '客户（未选销售单时必填）' : '供应商（未选采购单时必填）', '/business/partners/', { optional: true }),
      remote('project', '关联项目（选填）', '/business/projects/', { optional: true }),
      { key: 'note', label: '备注（选填）', type: 'textarea', optional: true },
    ],
    initial: { ...(props.projectId ? { project: props.projectId } : {}) },
    prepare: data => ({
      direction: dir,
      ...Object.fromEntries(Object.entries(data).filter(([, v]) => v !== '' && v != null)),
    }),
    notice: {
      type: 'info',
      text: isOut
        ? '登记后自动计入「客户对账 → 合同已开票 / 未开票」及销项税额汇总。'
        : '只填供应商和金额就可以：登记后按已对账未开票的金额自动分到采购单，并计入「供应商月度对账」的已收票；还没对账的，采购完成对账后自动关联。只有专票税额计入进项抵扣估算，普票请改选发票类型。',
    },
  }
}

const linked = (row: Row) => Boolean(row.sale || row.purchase || row.entry)
function openLink(row: Row) {
  if (row.direction === 'input') {
    choosing.value = row
    return
  }
  command.value = {
    title: `${linked(row) ? '更换关联单据' : '关联单据'} · ${row.invoice_number}`,
    path: '/business/invoices/match/',
    subject: `${row.direction_label} · ${row.partner_name} · ¥ ${money(row.amount)}`,
    fields: [
      remote('sale', '销售单', '/business/sales/', { remoteParams: { customer: row.partner, status: 'signed' } }),
      remote('entry', '收款节点（选填，按预付款、验收款等节点开票）', '/business/entries/', {
        optional: true,
        remoteParams: { kind: 'receivable' },
        remoteLabel: (entry: Row) => `${entry.project_name} · ${entry.title} · ¥ ${money(entry.amount)}`,
        hint: '须属于所选销售单，否则不能保存。',
      }),
    ],
    initial: { ...(row.sale ? { sale: row.sale } : {}), ...(row.entry ? { entry: row.entry } : {}) },
    prepare: data => ({
      links: [{ invoice: row.id, ...Object.fromEntries(Object.entries(data).filter(([, v]) => v !== '' && v != null)) }],
    }),
    notice: { type: 'info', text: '关联后计入该合同的已开票金额，项目随单据带出，并记录审计。' },
  }
}

function openVoid(row: Row) {
  command.value = {
    title: `作废发票 · ${row.invoice_number}`,
    path: `/business/invoices/${row.id}/void/`,
    subject: `${row.direction_label} · ${row.partner_name} · ¥ ${money(row.amount)}`,
    fields: [{ key: 'reason', label: '作废 / 红冲原因', type: 'textarea', placeholder: '如：开票信息有误已红冲重开' }],
    notice: { type: 'warning', text: '作废后保留历史与审计痕迹，不再计入有效开票与税额，同发票号可重新登记。' },
  }
}

function onImported() {
  emit('changed')
  void load()
}

function onSaved(result?: Row) {
  choosing.value = null
  if (result?.link_hint) ElMessage.warning({ message: `发票已登记，没有自动关联：${result.link_hint}。`, duration: 8000 })
  else ElMessage.success(result?.auto_linked ? `发票已登记，自动关联 ${result.auto_linked}。` : '发票台账已更新。')
  emit('changed')
  void load()
}

watch([() => props.projectId, () => props.revision], () => { page.value = 1; void load() })
watch(pageSize, () => { page.value = 1; void load() })
void load()
</script>

<template>
  <section class="panel inv-panel" aria-label="发票台账">
    <div class="inv-head">
      <div>
        <h2>进项 / 销项发票台账</h2>
        <p class="muted">补齐「货 — 票 — 款」闭环：销项开票同步汇总到客户对账，进项收票同步汇总到供应商对账，按筛选范围自动估算净增值税差额（进项只计专票）。</p>
      </div>
      <div class="toolbar">
        <template v-if="canWrite">
          <el-button type="primary" @click="openCreate('output')">登记销项开票</el-button>
          <el-button type="primary" plain @click="openCreate('input')">登记进项收票</el-button>
          <el-button @click="matching = true">自动匹配单据</el-button>
        </template>
        <TransferTools resource="invoices" path="/business/invoices/" export-path="/business/invoices/" :params="queryParams(false)" @changed="onImported" />
        <el-button :loading="busy" @click="load">刷新</el-button>
      </div>
    </div>

    <p v-if="projectId" class="muted">按项目筛选时，发票汇总按整张票面计算。跨项目收票请核对关联单据下的项目分摊金额，只参与部分项目时可在项目关联单据中查看本项目金额。</p>
    <div v-if="summary" class="inv-kpis" aria-label="发票汇总">
      <div class="inv-kpi"><span>有效销项开票</span><strong>¥ {{ money(summary.output_amount) }}</strong><small>销项税额 ¥ {{ money(summary.output_tax) }}</small></div>
      <div class="inv-kpi"><span>有效进项收票</span><strong>¥ {{ money(summary.input_amount) }}</strong><small>专票税额（可抵扣估算）¥ {{ money(summary.input_special_tax) }}</small><small>普票及其他税额（不计抵扣）¥ {{ money(summary.input_other_tax) }}</small></div>
      <div class="inv-kpi" :class="{ 'is-risk': Number(summary.vat_net_estimate) > 0 }"><span>销项减进项专票税额差</span><strong>¥ {{ money(summary.vat_net_estimate) }}</strong><small>共 {{ summary.active_count }} 张有效发票（经营估算，实际抵扣以税务系统勾选为准）</small></div>
    </div>

    <form class="toolbar inv-filters" @submit.prevent="submitFilter">
      <select v-model="direction" aria-label="发票方向" @change="submitFilter">
        <option value="">全部方向</option>
        <option value="output">销项开票（客户）</option>
        <option value="input">进项收票（供应商）</option>
      </select>
      <select v-model="invoiceType" aria-label="发票类型" @change="submitFilter">
        <option value="">全部类型</option>
        <option value="vat_special">增值税专票</option>
        <option value="vat_normal">增值税普票</option>
        <option value="other">其他票据</option>
      </select>
      <input v-model="month" type="month" aria-label="开票月份" @change="submitFilter" />
      <input v-model="search" type="search" class="inv-search" aria-label="搜索发票" placeholder="发票号、往来单位、项目或销售/采购单号" />
      <label class="inv-check"><input v-model="includeVoid" type="checkbox" @change="submitFilter" />含已作废</label>
      <el-button native-type="submit" :loading="busy">查询</el-button>
      <el-button :disabled="busy" @click="resetFilters">重置</el-button>
    </form>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="busy && !rows.length" role="status">正在加载发票台账…</p>
    <p v-else-if="!rows.length && !error" class="muted" role="status">当前筛选条件下暂无发票记录。</p>

    <BusinessTable v-if="rows.length && !narrow" label="发票台账列表" :data="rows" :numbered="true" stripe>
      <el-table-column label="方向 / 类型" width="125">
        <template #default="{ row }">
          <span class="inv-tag" :class="row.direction === 'output' ? 'tag-out' : 'tag-in'">{{ row.direction_label }}</span>
          <small class="record-secondary">{{ row.invoice_type_label }}</small>
        </template>
      </el-table-column>
      <el-table-column label="发票号码 / 日期" min-width="180">
        <template #default="{ row }">
          <strong :class="{ 'is-void': row.voided }">{{ row.invoice_number }}</strong>
          <small class="record-secondary">{{ row.invoice_date }}<template v-if="row.voided"> · 已作废（{{ row.void_reason }}）</template></small>
        </template>
      </el-table-column>
      <el-table-column label="往来单位" min-width="170">
        <template #default="{ row }">
          <span>{{ row.partner_name }}</span>
          <small v-if="row.partner_tax_id" class="record-secondary">税号 {{ row.partner_tax_id }}</small>
        </template>
      </el-table-column>
      <el-table-column label="关联单据 / 项目" min-width="180">
        <template #default="{ row }">
          <span>{{ row.sale_code || row.purchase_code || row.entry_title || '—' }}</span>
          <small v-for="part in row.allocations" :key="part.entry" class="record-secondary">{{ part.project_code }} · {{ part.code }} · ¥{{ money(part.amount) }}</small>
          <small v-if="row.entry_title && (row.sale_code || row.purchase_code)" class="record-secondary">节点 {{ row.entry_title }}</small>
          <small v-if="row.project_code" class="record-secondary">{{ row.project_code }} · {{ row.project_name }}</small>
        </template>
      </el-table-column>
      <el-table-column label="含税金额" width="120" align="right"><template #default="{ row }"><strong>{{ money(row.amount) }}</strong></template></el-table-column>
      <el-table-column label="税率 / 税额" width="120" align="right">
        <template #default="{ row }">{{ row.tax_rate }}%<small class="record-secondary">¥ {{ money(row.tax_amount) }}</small></template>
      </el-table-column>
      <el-table-column label="备注" min-width="120"><template #default="{ row }">{{ row.note || '—' }}</template></el-table-column>
      <el-table-column label="附件" min-width="130">
        <template #default="{ row }">
          <el-button v-if="row.document" size="small" text @click="previewAttachment(row)">{{ row.document_name || '查看附件' }}</el-button>
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column v-if="canWrite" label="操作" width="180" fixed="right">
        <template #default="{ row }">
          <template v-if="!row.voided">
            <el-button v-if="row.project" size="small" text @click="openAttach(row)">{{ row.document ? '更换附件' : '上传附件' }}</el-button>
            <el-button v-if="!row.allocations?.length" size="small" text @click="openLink(row)">{{ linked(row) ? '更换关联' : '关联单据' }}</el-button>
            <el-button size="small" type="danger" text @click="openVoid(row)">作废</el-button>
          </template>
          <span v-else class="muted">已作废</span>
        </template>
      </el-table-column>
    </BusinessTable>

    <ul v-else-if="rows.length" class="inv-cards" aria-label="发票台账列表">
      <li v-for="row in rows" :key="row.id" class="inv-card">
        <div class="inv-card-top">
          <strong :class="{ 'is-void': row.voided }">{{ row.invoice_number }}</strong>
          <span class="inv-tag" :class="row.direction === 'output' ? 'tag-out' : 'tag-in'">{{ row.direction_label }}</span>
        </div>
        <p class="record-secondary">{{ row.partner_name }} · {{ row.invoice_date }} · {{ row.invoice_type_label }}</p>
        <p class="record-secondary">含税 ¥ {{ money(row.amount) }} · 税率 {{ row.tax_rate }}% · 税额 ¥ {{ money(row.tax_amount) }}</p>
        <small v-for="part in row.allocations" :key="part.entry" class="record-secondary">{{ part.project_code }} · {{ part.code }} · ¥{{ money(part.amount) }}</small>
        <p v-if="row.sale_code || row.purchase_code || row.project_code || row.entry_title" class="record-secondary">{{ [row.sale_code, row.purchase_code, row.entry_title && `节点 ${row.entry_title}`, row.project_code].filter(Boolean).join(' · ') }}</p>
        <div class="inv-card-actions">
          <el-button v-if="row.document" size="small" plain @click="previewAttachment(row)">查看附件</el-button>
          <template v-if="canWrite && !row.voided">
            <el-button v-if="row.project" size="small" plain @click="openAttach(row)">{{ row.document ? '更换附件' : '上传附件' }}</el-button>
            <el-button v-if="!row.allocations?.length" size="small" plain @click="openLink(row)">{{ linked(row) ? '更换关联' : '关联单据' }}</el-button>
            <el-button size="small" type="danger" plain @click="openVoid(row)">作废发票</el-button>
          </template>
        </div>
      </li>
    </ul>

    <ListPagination v-if="count > 0" :page="page" :total="count" @change="page = $event; load()" />
    <InvoicePurchaseDialog v-if="choosing" :key="choosing.id" :invoice="choosing" @close="choosing = null" @saved="onSaved" />
    <InvoiceMatchDialog v-if="matching" v-model="matching" @saved="onSaved" />
    <ActionDialog :command="command" @close="command = null" @saved="onSaved" />
  </section>
</template>

<style scoped>
.inv-panel { display: flex; flex-direction: column; gap: 14px; }
.inv-head { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.inv-head h2 { margin: 0 0 4px; }
.inv-card-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.inv-head p { margin: 0; font-size: 13px; }
.inv-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 10px; }
.inv-kpi { display: flex; flex-direction: column; gap: 4px; padding: 12px 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); }
.inv-kpi span, .inv-kpi small { font-size: 12px; color: var(--ink-4); }
.inv-kpi strong { font-size: 20px; font-variant-numeric: tabular-nums; color: var(--brand-ink); }
.inv-kpi.is-risk strong { color: var(--risk); }
.inv-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.inv-filters select, .inv-filters input[type='month'], .inv-search { height: 36px; padding: 0 10px; border: 1px solid var(--field-line); border-radius: var(--r-field); background: #fff; font-size: 13px; }
.inv-search { flex: 1 1 200px; min-width: 180px; }
.inv-check { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; }
.inv-tag { display: inline-flex; padding: 2px 8px; border-radius: 5px; font-size: 12px; font-weight: 500; }
.tag-out { background: var(--brand-wash); color: var(--brand); }
.tag-in { background: var(--ok-wash); color: var(--ok); }
.is-void { text-decoration: line-through; color: var(--ink-4); }
.inv-cards { list-style: none; margin: 0; padding: 0; display: grid; gap: 10px; }
.inv-card { padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
.inv-card-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
</style>
