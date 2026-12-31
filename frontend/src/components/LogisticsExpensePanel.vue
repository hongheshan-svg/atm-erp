<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read } from '../api'
import { today } from '../forms'
import { pageSize } from '../pagination'
import { BUYER_ROLES, can, user } from '../session'
import { dateTimeText } from '../utils/datetime'
import { money } from '../utils/money'
import { message } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import BusinessTable from './BusinessTable.vue'
import ListPagination from './ListPagination.vue'
import StatusBadge from './StatusBadge.vue'
import TransferTools from './TransferTools.vue'

// 快递与物流费：采购登记/月结批量导入 -> 采购经理复核通过（自动进项目费用或公司公共费用）-> 财务对公合并付款核销银行流水。
const props = defineProps<{ projectId?: number; revision?: number }>()
const emit = defineEmits<{ changed: [] }>()
const PATH = '/business/logistics-expenses/'

const month = ref('')
const kind = ref('')
const status = ref('')
const scope = ref('')
const carrier = ref('')
const search = ref('')
const includeCancelled = ref(false)
const page = ref(1)

const list = ref<Row>({
  results: [],
  count: 0,
  total_amount: '0.00',
  pm_review_amount: '0.00',
  approved_amount: '0.00',
  paid_amount: '0.00',
  carriers: [],
})
const summaryRows = ref<Row[]>([])
const picked = ref<number[]>([])
const busy = ref(false)
const error = ref('')
const command = ref<Command | null>(null)

const canCreate = computed(() => can(['admin', ...BUYER_ROLES, 'purchase_manager']))
const canPmReview = computed(() => can(['purchase_manager']))
const canFinancePay = computed(() => can(['finance']))

const filters = computed(() => ({
  ...(month.value ? { month: month.value } : {}),
  ...(kind.value ? { kind: kind.value } : {}),
  ...(status.value ? { status: status.value } : {}),
  ...(carrier.value.trim() ? { carrier: carrier.value.trim() } : {}),
  ...(search.value.trim() ? { search: search.value.trim() } : {}),
  ...(scope.value === 'public' ? { project: 'public' } : props.projectId ? { project: props.projectId } : {}),
  ...(includeCancelled.value ? { include_cancelled: 'true' } : {}),
}))

const rows = computed<Row[]>(() => (list.value.results as Row[]) || [])
const pickedRows = computed(() => rows.value.filter(r => picked.value.includes(Number(r.id))))
const pickedTotal = computed(() => pickedRows.value.reduce((acc, r) => acc + Number(r.amount || 0), 0))
const canBatchReview = computed(() => canPmReview.value && pickedRows.value.length > 0 && pickedRows.value.every(r => r.status === 'pm_review'))
const canBatchPay = computed(() => canFinancePay.value && pickedRows.value.length > 0 && pickedRows.value.every(r => r.status === 'approved'))
const canBatchMatchBank = computed(() => canFinancePay.value && pickedRows.value.length > 0 && pickedRows.value.every(r => r.status === 'paid' && !r.bank_matched))
const canCancelRow = (row: Row) => {
  if (['paid', 'cancelled'].includes(String(row.status))) return false
  if (row.status === 'approved') return canPmReview.value || canFinancePay.value
  return canPmReview.value || (canCreate.value && row.created_by === user.value?.id)
}
const canEditRow = (row: Row) => {
  if (!['pm_review', 'rejected'].includes(String(row.status))) return false
  return canPmReview.value || (canCreate.value && row.created_by === user.value?.id)
}
const canBatchCancel = computed(() => pickedRows.value.length > 0 && pickedRows.value.every(canCancelRow))

const selectableIds = computed(() => rows.value.filter(r => r.status !== 'cancelled').map(r => Number(r.id)))
const allPicked = computed(() => selectableIds.value.length > 0 && selectableIds.value.every(id => picked.value.includes(id)))

const statusTone = (value: unknown) => (
  { pm_review: 'submitted', approved: 'approved', paid: 'confirmed', rejected: 'overdue', cancelled: 'cancelled' } as Record<string, string>
)[String(value)] || 'pending'

let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const [data, summary] = await Promise.all([
      read(PATH, { ...filters.value, page: page.value, page_size: pageSize.value }),
      read(`${PATH}summary/`, filters.value),
    ])
    if (current !== generation) return
    list.value = data
    summaryRows.value = summary.results || []
    picked.value = []
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

function query() {
  page.value = 1
  void load()
}

function resetFilters() {
  month.value = ''
  kind.value = ''
  status.value = ''
  scope.value = ''
  carrier.value = ''
  search.value = ''
  includeCancelled.value = false
  query()
}

function focusSummary(row: Row) {
  month.value = String(row.billing_month || '')
  carrier.value = String(row.carrier || '')
  query()
}

function toggleAll(checked: boolean) {
  picked.value = checked ? [...selectableIds.value] : []
}

function toggleOne(id: number) {
  picked.value = picked.value.includes(id) ? picked.value.filter(v => v !== id) : [...picked.value, id]
}

const formFields = () => [
  { key: 'kind', label: '费用类型', type: 'select' as const, options: [{ value: 'courier', label: '快递费' }, { value: 'freight', label: '物流货运' }] },
  { key: 'ship_date', label: '寄件 / 发货日期', type: 'date' as const, initial: today() },
  { key: 'billing_month', label: '账期月份（YYYY-MM，留空按寄件月）', optional: true, placeholder: today().slice(0, 7) },
  { key: 'carrier', label: '快递 / 物流公司', placeholder: '例如：顺丰速运、德邦物流、跨越速运' },
  { key: 'waybill_no', label: '运单号 / 快递单号', optional: true, placeholder: '选填，填写后系统自动防重' },
  {
    key: 'project', label: '归属项目（留空归为公司公共快递/物流费）', type: 'select' as const,
    remotePath: '/business/projects/',
    remoteFilter: (row: Row) => !['draft', 'quoted', 'closed', 'cancelled'].includes(String(row.status)) && !row.is_stock_pool,
    optional: true,
  },
  { key: 'amount', label: '含税金额（元）', numeric: { scale: 2, min: 0.01 } },
  { key: 'description', label: '事由 / 寄件内容', placeholder: '例如：寄送气缸加急件、整机发货专车' },
  { key: 'note', label: '备注', type: 'textarea' as const, optional: true },
]

function openCreate() {
  const isPm = canPmReview.value
  command.value = {
    title: '登记快递 / 物流费',
    path: PATH,
    submitLabel: isPm ? '保存并复核生效' : '保存并提交采购经理复核',
    notice: {
      type: 'info',
      text: isPm
        ? '采购经理本人登记视为已复核通过：填写项目将自动生成该项目费用成本，留空将归入公司公共费用，直接流转至财务对公付款。'
        : '提交后进入「待采购经理复核」；采购经理复核通过后，填写项目的将自动计入该项目费用成本，留空则归入公司公共费用，再由财务统一对公付款。',
    },
    fields: formFields(),
    initial: { kind: 'courier', ship_date: today(), ...(props.projectId ? { project: props.projectId } : {}) },
    prepare: data => ({ ...data, project: data.project || null }),
  }
}

function openEdit(row: Row) {
  command.value = {
    title: '修改快递 / 物流费',
    subject: `#${row.id} · ${row.carrier}`,
    path: `${PATH}${row.id}/edit/`,
    submitLabel: canPmReview.value ? '保存并复核生效' : '保存并重新提交复核',
    fields: formFields(),
    initial: {
      kind: row.kind,
      ship_date: row.ship_date,
      billing_month: row.billing_month,
      carrier: row.carrier,
      waybill_no: row.waybill_no || '',
      project: row.project || '',
      amount: row.amount,
      description: row.description,
      note: row.note || '',
    },
    prepare: data => ({ ...data, project: data.project || null }),
  }
}

function openFlow(row: Row) {
  command.value = {
    title: `快递 / 物流费详情 · #${row.id}`,
    path: '',
    readonly: true,
    subject: `${row.carrier} · ${row.description} · ¥${money(row.amount)}`,
    approvalResource: `logisticsexpense:${row.id}`,
    initial: {
      kind_label: row.kind_label,
      ship_date: row.ship_date,
      billing_month: row.billing_month,
      carrier: row.carrier,
      waybill_no: row.waybill_no || '—',
      scope_label: row.scope_label,
      amount: `${money(row.amount)} 元`,
      status_label: row.status_label,
      bank_match_text: row.status === 'paid'
        ? (row.bank_matched ? `已核销：${row.bank_label}` : '未核销银行流水（可点击列表「核销银行流水」补关联）')
        : '尚未付款',
      description: row.description,
      note: row.note || '—',
    },
    fields: [
      { key: 'kind_label', label: '费用类型' },
      { key: 'ship_date', label: '寄件日期' },
      { key: 'billing_month', label: '账期月份' },
      { key: 'carrier', label: '承运商' },
      { key: 'waybill_no', label: '运单号' },
      { key: 'scope_label', label: '归属' },
      { key: 'amount', label: '含税金额' },
      { key: 'status_label', label: '状态' },
      { key: 'bank_match_text', label: '银行流水核销', wide: true },
      { key: 'description', label: '事由', wide: true },
      { key: 'note', label: '备注', type: 'textarea', wide: true },
    ],
  }
}

function openReview(ids: number[], totalText: string) {
  command.value = {
    title: ids.length > 1 ? `批量复核通过（${ids.length} 条）` : '采购经理复核通过',
    subject: `合计 ¥${totalText}`,
    path: `${PATH}review/`,
    ...(ids.length === 1 ? { approvalResource: `logisticsexpense:${ids[0]}` } : {}),
    submitLabel: '复核通过，转财务付款',
    notice: {
      type: 'info',
      text: '复核通过后，归属项目的记录将自动生成唯一项目费用计入项目成本，未指定项目的将自动归入公司公共费用，并全部流转至财务对公付款（不重复计费）。',
    },
    fields: [{ key: 'reason', label: '复核意见', type: 'textarea', optional: true, placeholder: '选填；不填按「采购经理复核通过」记录' }],
    prepare: data => ({ ids, ...(data.reason ? { reason: data.reason } : {}) }),
  }
}

function openReject(ids: number[], totalText: string) {
  command.value = {
    title: ids.length > 1 ? `批量退回（${ids.length} 条）` : '退回快递 / 物流费',
    subject: `合计 ¥${totalText}`,
    path: `${PATH}reject/`,
    ...(ids.length === 1 ? { approvalResource: `logisticsexpense:${ids[0]}` } : {}),
    submitLabel: '退回采购修改',
    notice: { type: 'warning', text: '退回后不计入项目成本，由采购修改核对后重新提交复核。' },
    fields: [{ key: 'reason', label: '退回原因', type: 'textarea', placeholder: '请写明金额、项目或运单号核对问题' }],
    prepare: data => ({ ids, reason: data.reason }),
  }
}

function bankSearchContext(targetRows: Row[]) {
  const ids = targetRows.map(r => Number(r.id))
  const totalText = targetRows.reduce((acc, r) => acc + Number(r.amount || 0), 0).toFixed(2)
  const carriers = [...new Set(targetRows.map(r => String(r.carrier || '').trim()).filter(Boolean))]
  const commonCarrier = carriers.length === 1 ? carriers[0] : ''
  const remoteParams = { ...(commonCarrier ? { carrier: commonCarrier } : {}), amount: totalText }
  return { ids, totalText, commonCarrier, remoteParams }
}

function openPay(targetRows: Row[]) {
  const { ids, totalText, commonCarrier, remoteParams } = bankSearchContext(targetRows)
  command.value = {
    title: ids.length > 1 ? `合并付款 / 核销银行流水（${ids.length} 条）` : '付款 / 核销银行流水',
    subject: `合计 ¥${totalText}${commonCarrier ? ` · ${commonCarrier}` : ''}`,
    path: `${PATH}pay/`,
    ...(ids.length === 1 ? { approvalResource: `logisticsexpense:${ids[0]}` } : {}),
    submitLabel: '确认付款入账',
    notice: {
      type: 'info',
      text: '选择对应的银行支出流水后，系统将在同一事务内自动登记项目费用付款并同步核销该银行流水（含公共快递费用核销），不会重复计入项目成本或公司费用。未走银行流水时可留空，后续仍可补核销银行流水。',
    },
    fields: [
      {
        key: 'bank_record',
        label: '银行支出流水',
        type: 'select',
        optional: true,
        wide: true,
        remotePath: `${PATH}bank-options/`,
        remoteParams,
        remoteLabel: (row: Row) => String(row.detail || row.label || ''),
        hint: commonCarrier
          ? `已按「${commonCarrier}」与金额 ¥${totalText} 优先排序；支持输入对方户名、金额、日期（如 2026-07）或流水号搜索全部待核销支出流水，留空则仅登记付款。`
          : '支持输入对方户名、金额、日期（如 2026-07）或流水号搜索全部待核销银行支出流水；留空则仅登记付款，后续仍可补核销。',
      },
      {
        key: 'date',
        label: '付款日期',
        type: 'date',
        initial: today(),
        visibleWhen: (data: Row) => !data.bank_record,
      },
      {
        key: 'method',
        label: '结算方式',
        type: 'select',
        initial: 'bank',
        options: [
          { value: 'bank', label: '银行转账' },
          { value: 'bank_acceptance', label: '银行承兑' },
          { value: 'commercial_acceptance', label: '商业承兑' },
          { value: 'cash', label: '现金' },
          { value: 'other', label: '其他' },
        ],
        visibleWhen: (data: Row) => !data.bank_record,
      },
      { key: 'account', label: '付款账户标识', optional: true, visibleWhen: (data: Row) => !data.bank_record },
      { key: 'reference', label: '银行流水号 / 票据号', optional: true, visibleWhen: (data: Row) => !data.bank_record },
      { key: 'reason', label: '付款说明', type: 'textarea', optional: true, placeholder: '选填，如：顺丰 3 月月结付款' },
    ],
    initial: { date: today(), method: 'bank' },
    prepare: data => ({
      ids,
      ...(data.bank_record ? { bank_record: data.bank_record } : {
        date: data.date,
        method: data.method,
        ...(data.account ? { account: data.account } : {}),
        ...(data.reference ? { reference: data.reference } : {}),
      }),
      ...(data.reason ? { reason: data.reason } : {}),
    }),
  }
}

function openMatchBank(targetRows: Row[]) {
  const { ids, totalText, commonCarrier, remoteParams } = bankSearchContext(targetRows)
  command.value = {
    title: ids.length > 1 ? `合并核销银行流水（${ids.length} 条）` : '核销银行流水',
    subject: `合计 ¥${totalText}${commonCarrier ? ` · ${commonCarrier}` : ''}`,
    path: `${PATH}match-bank/`,
    submitLabel: '确认核销银行流水',
    notice: {
      type: 'info',
      text: '为已付款入账的快递/物流费补关联银行支出流水，不会重复计入项目成本或公司费用，仅建立银行核销关系并扣减该流水的未匹配余额。',
    },
    fields: [
      {
        key: 'bank_record',
        label: '银行支出流水',
        type: 'select',
        wide: true,
        remotePath: `${PATH}bank-options/`,
        remoteParams,
        remoteLabel: (row: Row) => String(row.detail || row.label || ''),
        hint: commonCarrier
          ? `已按「${commonCarrier}」与金额 ¥${totalText} 优先排序；支持输入对方户名、金额、日期（如 2026-07）或流水号搜索全部待核销支出流水。`
          : '支持输入对方户名、金额、日期（如 2026-07）或流水号搜索全部待核销银行支出流水。',
      },
      { key: 'reason', label: '核销说明', type: 'textarea', optional: true, placeholder: '选填，如：核销 2026 年 7 月鑫宇勋运费对公转账' },
    ],
    prepare: data => ({
      ids,
      bank_record: data.bank_record,
      ...(data.reason ? { reason: data.reason } : {}),
    }),
  }
}

function openCancel(ids: number[]) {
  command.value = {
    title: ids.length > 1 ? `批量作废（${ids.length} 条）` : '作废快递 / 物流费',
    path: `${PATH}cancel/`,
    submitLabel: '确认作废',
    notice: { type: 'warning', text: '作废后保留历史留痕；已生成但尚未付款的项目费用或公司费用将同步取消并从成本中扣回。' },
    fields: [{ key: 'reason', label: '作废原因', type: 'textarea' }],
    prepare: data => ({ ids, reason: data.reason }),
  }
}

function saved() {
  command.value = null
  ElMessage.success('操作已完成。')
  void load()
  emit('changed')
}

watch(() => [props.revision, props.projectId], () => { page.value = 1; void load() })
watch(pageSize, query)
void load()
</script>

<template>
  <section class="panel logistics-panel" aria-label="快递与物流费">
    <header class="panel-heading">
      <div>
        <h2>快递与物流费</h2>
        <p class="muted">
          采购登记或批量导入快递/物流月结账单（指定项目自动计入该项目费用成本，留空归入公司公共费用）→ 采购经理复核通过 → 财务按承运商与账期合并对公付款并核销银行流水，不重复计费。
        </p>
      </div>
      <div class="toolbar">
        <TransferTools resource="logistics-expenses" :path="PATH" :params="filters" @changed="load(); emit('changed')" />
        <el-button v-if="canCreate" type="primary" @click="openCreate">登记快递 / 物流费</el-button>
      </div>
    </header>

    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />

    <div class="kpi-strip">
      <div class="kpi-card">
        <span>筛选有效合计</span>
        <strong>{{ money(list.total_amount, { currency: true }) }}</strong>
      </div>
      <div class="kpi-card">
        <span>待采购经理复核</span>
        <strong>{{ money(list.pm_review_amount, { currency: true }) }}</strong>
      </div>
      <div class="kpi-card">
        <span>待财务付款</span>
        <strong>{{ money(list.approved_amount, { currency: true }) }}</strong>
      </div>
      <div class="kpi-card">
        <span>已付款入账</span>
        <strong>{{ money(list.paid_amount, { currency: true }) }}</strong>
      </div>
    </div>

    <details v-if="summaryRows.length" class="carrier-summary">
      <summary>按承运商与账期月结汇总（{{ summaryRows.length }} 组）· 点击可展开按承运商快速筛选核对/付款</summary>
      <div class="summary-grid">
        <div v-for="item in summaryRows" :key="`${item.billing_month}:${item.carrier}`" class="summary-item">
          <div class="summary-head">
            <strong>{{ item.carrier }} · {{ item.billing_month }}</strong>
            <el-button link type="primary" @click="focusSummary(item)">筛选本组</el-button>
          </div>
          <small class="muted">共 {{ item.count }} 笔（涉及 {{ item.project_count }} 个项目{{ item.public_count ? ` + ${item.public_count} 笔公共` : '' }}）</small>
          <div class="summary-amounts">
            <span>合计 <b>{{ money(item.total, { currency: true }) }}</b></span>
            <span v-if="Number(item.pm_review) > 0">待复核 {{ money(item.pm_review) }}</span>
            <span v-if="Number(item.approved) > 0">待付 {{ money(item.approved) }}</span>
            <span v-if="Number(item.paid) > 0">已付 {{ money(item.paid) }}</span>
          </div>
        </div>
      </div>
    </details>

    <form class="filter-bar" @submit.prevent="query">
      <label>账期<input v-model="month" type="month" aria-label="账期月份" @change="query"></label>
      <label>类型
        <select v-model="kind" aria-label="费用类型" @change="query">
          <option value="">全部</option>
          <option value="courier">快递费</option>
          <option value="freight">物流货运</option>
        </select>
      </label>
      <label>状态
        <select v-model="status" aria-label="状态筛选" @change="query">
          <option value="">全部有效</option>
          <option value="pm_review">待采购经理复核</option>
          <option value="approved">待财务付款</option>
          <option value="paid">已付款入账</option>
          <option value="rejected">采购经理已退回</option>
          <option value="cancelled">已作废</option>
        </select>
      </label>
      <label>归属
        <select v-model="scope" aria-label="归属筛选" @change="query">
          <option value="">全部</option>
          <option value="public">仅公司公共</option>
        </select>
      </label>
      <input v-model="carrier" type="search" placeholder="承运商（如顺丰）" aria-label="筛选承运商">
      <input v-model="search" type="search" placeholder="运单号 / 事由 / 项目" aria-label="搜索快递物流费">
      <el-button native-type="submit" :loading="busy">查询</el-button>
      <el-button @click="resetFilters">重置</el-button>
    </form>

    <div v-if="pickedRows.length" class="batch-bar">
      <span>已选 <strong>{{ pickedRows.length }}</strong> 条 · 合计 <strong>{{ money(pickedTotal.toFixed(2), { currency: true }) }}</strong></span>
      <el-button v-if="canBatchReview" type="primary" size="small" @click="openReview(picked, pickedTotal.toFixed(2))">批量复核通过</el-button>
      <el-button v-if="canBatchReview" type="danger" plain size="small" @click="openReject(picked, pickedTotal.toFixed(2))">批量退回</el-button>
      <el-button v-if="canBatchPay" type="primary" size="small" @click="openPay(pickedRows)">合并付款 / 核销银行流水</el-button>
      <el-button v-if="canBatchMatchBank" type="primary" size="small" @click="openMatchBank(pickedRows)">{{ pickedRows.length > 1 ? '合并核销银行流水' : '核销银行流水' }}</el-button>
      <el-button v-if="canBatchCancel" size="small" @click="openCancel(picked)">批量作废</el-button>
      <el-button link size="small" @click="picked = []">清空勾选</el-button>
    </div>

    <p v-if="!busy && !rows.length" class="muted" role="status">暂无符合条件的快递或物流费记录。</p>
    <BusinessTable v-else label="快递与物流费列表" :data="rows" stripe>
      <el-table-column width="46" fixed="left">
        <template #header>
          <input type="checkbox" aria-label="全选当前页" :checked="allPicked" @change="toggleAll(($event.target as HTMLInputElement).checked)">
        </template>
        <template #default="{ row }">
          <input
            v-if="row.status !== 'cancelled'"
            type="checkbox"
            :checked="picked.includes(Number(row.id))"
            :aria-label="`选择记录 #${row.id}`"
            @change="toggleOne(Number(row.id))"
          >
        </template>
      </el-table-column>
      <el-table-column label="日期 / 账期" width="120">
        <template #default="{ row }">
          <div>{{ row.ship_date }}</div>
          <small class="muted">{{ row.billing_month }}</small>
        </template>
      </el-table-column>
      <el-table-column prop="kind_label" label="类型" width="88" />
      <el-table-column label="承运商 / 运单号" min-width="165">
        <template #default="{ row }">
          <strong>{{ row.carrier }}</strong>
          <small v-if="row.waybill_no" class="record-secondary">{{ row.waybill_no }}</small>
        </template>
      </el-table-column>
      <el-table-column label="归属项目" min-width="170">
        <template #default="{ row }">
          <router-link v-if="row.project" :to="{ path: `/projects/${row.project}`, query: { tab: 'cost' } }">{{ row.project_code }} · {{ row.project_name }}</router-link>
          <span v-else class="muted">公司公共（未指定项目）</span>
        </template>
      </el-table-column>
      <el-table-column label="事由 / 备注" min-width="180">
        <template #default="{ row }">
          <div>{{ row.description }}</div>
          <small v-if="row.note" class="record-secondary">{{ row.note }}</small>
        </template>
      </el-table-column>
      <el-table-column label="含税金额" width="110" align="right">
        <template #default="{ row }"><strong>{{ money(row.amount) }}</strong></template>
      </el-table-column>
      <el-table-column label="状态 / 经办" min-width="175">
        <template #default="{ row }">
          <StatusBadge :value="statusTone(row.status)" :text="row.status_label" />
          <small class="record-secondary">登记：{{ row.created_by_name }}</small>
          <small v-if="row.reviewed_by_name" class="record-secondary">
            {{ row.status === 'rejected' ? '退回' : '复核' }}：{{ row.reviewed_by_name }} {{ dateTimeText(row.reviewed_at, '') }}{{ row.review_note ? `（${row.review_note}）` : '' }}
          </small>
          <small v-if="row.paid_by_name" class="record-secondary">付款：{{ row.paid_by_name }} {{ dateTimeText(row.paid_at, '') }}</small>
          <small v-if="row.status === 'paid' && row.bank_matched" class="record-secondary bank-matched-note">银行已核销：{{ row.bank_label }}</small>
          <small v-else-if="row.status === 'paid'" class="record-secondary bank-unmatched-note">银行流水待核销</small>
          <small v-if="row.cancel_reason" class="record-secondary">作废：{{ row.cancel_reason }}</small>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="245" fixed="right">
        <template #default="{ row }">
          <el-button link @click="openFlow(row)">详情</el-button>
          <el-button v-if="canPmReview && row.status === 'pm_review'" link type="primary" @click="openReview([row.id], row.amount)">复核通过</el-button>
          <el-button v-if="canPmReview && row.status === 'pm_review'" link type="danger" @click="openReject([row.id], row.amount)">退回</el-button>
          <el-button v-if="canFinancePay && row.status === 'approved'" link type="primary" @click="openPay([row])">付款</el-button>
          <el-button v-if="canFinancePay && row.status === 'paid' && !row.bank_matched" link type="primary" @click="openMatchBank([row])">核销银行流水</el-button>
          <el-button v-if="canEditRow(row)" link type="primary" @click="openEdit(row)">修改</el-button>
          <el-button v-if="canCancelRow(row)" link @click="openCancel([row.id])">作废</el-button>
        </template>
      </el-table-column>
    </BusinessTable>

    <ListPagination v-if="Number(list.count || 0) > 0" :page="page" :total="Number(list.count || 0)" @change="page = $event; load()" />
    <ActionDialog :command="command" @close="command = null" @saved="saved" />
  </section>
</template>

<style scoped>
.kpi-strip { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; margin: 12px 0; }
.kpi-card { border: 1px solid var(--surface-border); border-radius: 8px; padding: 10px 12px; background: var(--surface-2, transparent); }
.kpi-card span { display: block; font-size: 12px; color: var(--ink-4); }
.kpi-card strong { display: block; margin-top: 4px; font-size: 18px; font-variant-numeric: tabular-nums; }
.carrier-summary { margin: 10px 0 12px; border: 1px solid var(--surface-border); border-radius: 8px; padding: 8px 12px; }
.carrier-summary summary { cursor: pointer; font-weight: 500; }
.summary-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 10px; margin-top: 10px; }
.summary-item { border: 1px solid var(--surface-border); border-radius: 6px; padding: 8px 10px; }
.summary-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.summary-amounts { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 4px; font-size: 12px; font-variant-numeric: tabular-nums; }
.filter-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin: 12px 0; }
.filter-bar label { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.filter-bar input[type="search"] { width: 168px; max-width: 100%; }
.filter-bar input[type="month"] { width: 148px; }
.filter-bar select { width: auto; min-width: 112px; }
.batch-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 8px 12px; margin-bottom: 10px; border-radius: 8px; background: var(--brand-wash); }
.record-secondary { display: block; color: var(--ink-4); }
.bank-matched-note { color: var(--ok, #16794f); }
.bank-unmatched-note { color: var(--warn, #b54708); font-weight: 500; }
</style>
