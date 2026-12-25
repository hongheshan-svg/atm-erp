<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { download, read } from '../api'
import { today } from '../forms'
import { pageSize } from '../pagination'
import { can } from '../session'
import { useNarrow } from '../utils/media'
import { money } from '../utils/money'
import { message } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import BusinessTable from './BusinessTable.vue'
import ListPagination from './ListPagination.vue'

const props = defineProps<{ revision?: number }>()
const emit = defineEmits<{ changed: [] }>()

const narrow = useNarrow()
const canWrite = computed(() => can(['admin', 'finance']))
const category = ref('')
const month = ref('')
const search = ref('')
const includeCancelled = ref(false)
const page = ref(1)
const count = ref(0)
const totalAmount = ref('0.00')
const rows = ref<Row[]>([])
const busy = ref(false)
const exporting = ref(false)
const error = ref('')
const command = ref<Command | null>(null)

const categoryOptions = [
  { value: 'rent', label: '房租与物业' },
  { value: 'utilities', label: '水电网费' },
  { value: 'software', label: '软件 / 云服务订阅' },
  { value: 'office', label: '办公与行政采购' },
  { value: 'presales', label: '售前差旅 / 招投标' },
  { value: 'aftersales_pool', label: '公共售后备件与运维' },
  { value: 'tax_fee', label: '税费 / 银行手续费' },
  { value: 'other', label: '其他公司费用' },
]

let generation = 0
onBeforeUnmount(() => { generation++ })

function queryParams(includePage = true) {
  return {
    ...(category.value ? { category: category.value } : {}),
    ...(month.value ? { month: month.value } : {}),
    ...(search.value.trim() ? { search: search.value.trim() } : {}),
    ...(includeCancelled.value ? { include_cancelled: 'true' } : {}),
    ...(includePage ? { page: page.value, page_size: pageSize.value } : {}),
  }
}

async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const res = await read('/business/company-expenses/', queryParams(true))
    if (current !== generation) return
    rows.value = Array.isArray(res?.results) ? res.results : []
    count.value = Number(res?.count) || 0
    totalAmount.value = String(res?.total_amount || '0.00')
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

async function exportFile(fileFormat: 'xlsx' | 'csv') {
  if (exporting.value) return
  exporting.value = true
  error.value = ''
  try {
    await download('/business/company-expenses/', `公司日常费用-${month.value || today()}.${fileFormat}`, {
      ...queryParams(false),
      file_format: fileFormat,
    })
  } catch (e) {
    error.value = message(e)
  } finally {
    exporting.value = false
  }
}

function openCreate() {
  command.value = {
    title: '登记公司日常运营费用',
    path: '/business/company-expenses/',
    fields: [
      { key: 'category', label: '费用类别', type: 'select', initial: 'rent', options: categoryOptions },
      { key: 'title', label: '费用事项', placeholder: '如：2026年6月厂房房租与物业费' },
      { key: 'amount', label: '金额（元）' },
      { key: 'date', label: '发生日期', type: 'date', initial: today() },
      { key: 'payee', label: '收款方（选填）', optional: true },
      { key: 'note', label: '备注（选填）', type: 'textarea', optional: true },
    ],
    notice: { type: 'info', text: '用于无法归属单个项目的公司级支出（房租/水电/软件/税费等），登记后可与「银行流水与认领」中的银行出账流水匹配核销，并自动汇入经营报表。' },
  }
}

function openCancel(row: Row) {
  command.value = {
    title: `取消公司费用 · ${row.title}`,
    path: `/business/company-expenses/${row.id}/cancel/`,
    subject: `${row.date} · ¥ ${money(row.amount)}`,
    fields: [{ key: 'reason', label: '取消原因', type: 'textarea' }],
  }
}

function onSaved() {
  ElMessage.success('公司费用已更新。')
  emit('changed')
  void load()
}

watch(() => props.revision, () => { void load() })
watch(pageSize, () => { page.value = 1; void load() })
void load()
</script>

<template>
  <section class="panel ce-panel" aria-label="公司日常运营费用">
    <div class="ce-head">
      <div>
        <h2>公司级日常运营费用 <span class="record-count">{{ count }}</span></h2>
        <p class="muted">汇总不归属单个项目的厂房房租、水电、软件订阅、日常报销与税费支出（有效合计 <strong>¥ {{ money(totalAmount) }}</strong>），支持在银行出账流水直接核销。</p>
      </div>
      <div class="toolbar">
        <el-button v-if="canWrite" type="primary" @click="openCreate">登记公司费用</el-button>
        <el-button :loading="exporting" :disabled="!count" @click="exportFile('xlsx')">导出 Excel</el-button>
        <el-button :loading="busy" @click="load">刷新</el-button>
      </div>
    </div>

    <form class="toolbar ce-filters" @submit.prevent="submitFilter">
      <select v-model="category" aria-label="费用类别" @change="submitFilter">
        <option value="">全部类别</option>
        <option v-for="opt in categoryOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
      </select>
      <input v-model="month" type="month" aria-label="费用月份" @change="submitFilter" />
      <input v-model="search" type="search" class="ce-search" aria-label="搜索公司费用" placeholder="费用事项、收款方或备注" />
      <label class="ce-check"><input v-model="includeCancelled" type="checkbox" @change="submitFilter" />含已取消</label>
      <el-button native-type="submit" :loading="busy">查询</el-button>
    </form>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="busy && !rows.length" role="status">正在加载公司费用…</p>
    <p v-else-if="!rows.length && !error" class="muted" role="status">当前筛选条件下暂无公司级运营费用。</p>

    <BusinessTable v-if="rows.length && !narrow" label="公司日常费用列表" :data="rows" :numbered="true" stripe>
      <el-table-column prop="date" label="发生日期" width="110" />
      <el-table-column prop="category_label" label="类别" width="125" />
      <el-table-column label="费用事项" min-width="200">
        <template #default="{ row }">
          <strong :class="{ 'is-cancelled': row.cancelled }">{{ row.title }}</strong>
          <small v-if="row.cancelled" class="record-secondary">已取消（{{ row.cancel_reason }}）</small>
          <small v-else-if="row.boss_approval" class="record-secondary">{{ row.boss_approval }}</small>
        </template>
      </el-table-column>
      <el-table-column label="收款方" min-width="130"><template #default="{ row }">{{ row.payee || '—' }}</template></el-table-column>
      <el-table-column label="金额（元）" width="115" align="right"><template #default="{ row }"><strong>{{ money(row.amount) }}</strong></template></el-table-column>
      <el-table-column label="银行核销" width="130" align="right">
        <template #default="{ row }">
          <span>已核销 {{ money(row.bank_matched) }}</span>
          <small v-if="Number(row.bank_unmatched) > 0 && !row.cancelled" class="record-secondary">待核销 {{ money(row.bank_unmatched) }}</small>
        </template>
      </el-table-column>
      <el-table-column label="备注" min-width="120"><template #default="{ row }">{{ row.note || '—' }}</template></el-table-column>
      <el-table-column v-if="canWrite" label="操作" width="85" fixed="right">
        <template #default="{ row }">
          <el-button v-if="!row.cancelled" size="small" type="danger" text @click="openCancel(row)">取消</el-button>
          <span v-else class="muted">已取消</span>
        </template>
      </el-table-column>
    </BusinessTable>

    <ul v-else-if="rows.length" class="ce-cards" aria-label="公司日常费用列表">
      <li v-for="row in rows" :key="row.id" class="ce-card">
        <strong :class="{ 'is-cancelled': row.cancelled }">{{ row.title }}</strong>
        <p class="record-secondary">{{ row.date }} · {{ row.category_label }} · <strong>¥ {{ money(row.amount) }}</strong></p>
        <p class="record-secondary">收款方：{{ row.payee || '—' }} · 银行已核销 ¥ {{ money(row.bank_matched) }}</p>
        <el-button v-if="canWrite && !row.cancelled" size="small" type="danger" plain @click="openCancel(row)">取消费用</el-button>
      </li>
    </ul>

    <ListPagination v-if="count > 0" :page="page" :total="count" @change="page = $event; load()" />
    <ActionDialog :command="command" @close="command = null" @saved="onSaved" />
  </section>
</template>

<style scoped>
.ce-panel { display: flex; flex-direction: column; gap: 14px; margin-top: 16px; }
.ce-head { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.ce-head h2 { margin: 0 0 4px; }
.ce-head p { margin: 0; font-size: 13px; }
.ce-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.ce-filters select, .ce-filters input[type='month'], .ce-search { height: 36px; padding: 0 10px; border: 1px solid var(--field-line); border-radius: var(--r-field); background: #fff; font-size: 13px; }
.ce-search { flex: 1 1 200px; min-width: 180px; }
.ce-check { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; }
.is-cancelled { text-decoration: line-through; color: var(--ink-4); }
.ce-cards { list-style: none; margin: 0; padding: 0; display: grid; gap: 10px; }
.ce-card { padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
</style>
