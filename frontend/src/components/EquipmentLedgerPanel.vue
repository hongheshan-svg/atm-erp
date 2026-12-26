<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { read } from '../api'
import { pageSize } from '../pagination'
import { message } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'
import ListPagination from './ListPagination.vue'
import RemoteSelect from './RemoteSelect.vue'
import { customerReader } from '../session'

const props = defineProps<{ revision?: number }>()

const notSupplier = (p: Row) => p.kind !== 'supplier'
const customer = ref<string | number>()
const warrantyStatus = ref('')
const search = ref('')
const page = ref(1)
const count = ref(0)
const rows = ref<Row[]>([])
const loading = ref(false)
const error = ref('')
let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const res = await read('/business/deliveries/ledger/', {
      ...(customer.value != null && customer.value !== '' ? { customer: customer.value } : {}),
      ...(warrantyStatus.value ? { warranty_status: warrantyStatus.value } : {}),
      ...(search.value.trim() ? { search: search.value.trim() } : {}),
      page: page.value,
      page_size: pageSize.value,
    })
    if (current !== generation) return
    rows.value = Array.isArray(res?.results) ? res.results : []
    count.value = Number(res?.count) || 0
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

function submit() { page.value = 1; void load() }
function resetFilters() {
  customer.value = undefined
  warrantyStatus.value = ''
  search.value = ''
  page.value = 1
  void load()
}
function tagType(status: string): 'success' | 'warning' | 'danger' | 'info' {
  if (status === 'expiring_30' || status === 'expired') return 'danger'
  if (status === 'expiring_60') return 'warning'
  if (status === 'in_warranty') return 'success'
  return 'info'
}

watch(pageSize, () => { page.value = 1; void load() })
watch(() => props.revision, () => { void load() })
void load()
</script>
<template>
  <section class="panel equipment-ledger" aria-label="已交付设备与质保台账">
    <div class="el-head">
      <div>
        <h2>已交付设备与质保台账</h2>
        <p class="muted">跨项目汇总已发货/已验收设备的出厂序列号、物流单号、质保到期与整改状态，便于提前 30/60 天提醒续保及快速追溯售后。</p>
      </div>
      <div class="toolbar"><el-button :loading="loading" @click="load">刷新</el-button></div>
    </div>
    <form class="toolbar el-filters" @submit.prevent="submit">
      <label v-if="customerReader()" class="el-picker"><span>客户</span><RemoteSelect v-model="customer" path="/business/partners/" label="按客户筛选设备" :accept="notSupplier" commit-on-select @update:model-value="submit" /></label>
      <select v-model="warrantyStatus" aria-label="按质保状态筛选" @change="submit">
        <option value="">全部质保状态</option>
        <option value="expiring_30">30 天内到期</option>
        <option value="expiring_60">60 天内到期</option>
        <option value="in_warranty">质保期内</option>
        <option value="expired">已过保</option>
        <option value="unaccepted">待验收</option>
      </select>
      <input v-model="search" type="search" aria-label="搜索设备序列号或项目" placeholder="搜索批次号、序列号、项目或客户" />
      <el-button native-type="submit" :loading="loading">筛选</el-button>
      <el-button :disabled="loading" @click="resetFilters">重置</el-button>
    </form>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <BusinessTable label="已交付设备质保台账" :data="rows" :row-offset="(page - 1) * pageSize" :aria-busy="loading" stripe>
      <el-table-column prop="code" label="交付批次" width="120" />
      <el-table-column label="项目" min-width="170">
        <template #default="{ row }"><router-link :to="`/projects/${row.project}`">{{ row.project_code }} · {{ row.project_name }}</router-link></template>
      </el-table-column>
      <el-table-column prop="customer_name" label="客户" min-width="140" />
      <el-table-column label="台数" width="66"><template #default="{ row }">{{ row.is_trade ? '—' : row.quantity }}</template></el-table-column>
      <el-table-column label="设备序列号 / 物流" min-width="180">
        <template #default="{ row }">
          <div v-if="row.serial_numbers" class="sn-text">{{ row.serial_numbers }}</div>
          <small v-if="row.logistics_info" class="muted">{{ row.logistics_info }}</small>
          <span v-if="!row.serial_numbers && !row.logistics_info" class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column prop="shipped_date" label="发货日" width="110" />
      <el-table-column label="验收日" width="110"><template #default="{ row }">{{ row.accepted_date || '待验收' }}</template></el-table-column>
      <el-table-column label="质保截止" width="150">
        <template #default="{ row }">
          <el-tag :type="tagType(row.warranty_status)" size="small">{{ row.warranty_label }}</el-tag>
          <div v-if="row.warranty_until" class="muted"><small>{{ row.warranty_until }}<template v-if="row.days_left != null">（{{ row.days_left >= 0 ? `剩 ${row.days_left} 天` : `已过 ${-row.days_left} 天` }}）</template></small></div>
        </template>
      </el-table-column>
      <el-table-column label="整改/售后" width="110">
        <template #default="{ row }">
          <span>待整改 {{ row.open_punch || 0 }}</span><br />
          <small class="muted">售后 {{ row.service_count || 0 }} 次</small>
        </template>
      </el-table-column>
      <el-table-column label="单据" width="110" fixed="right">
        <template #default="{ row }"><router-link :to="`/projects/deliveries/${row.id}/print`">打印验收单</router-link></template>
      </el-table-column>
    </BusinessTable>
    <ListPagination :page="page" :total="count" @change="page = $event; load()" />
  </section>
</template>
<style scoped>
.el-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.el-filters { gap: 10px; margin-bottom: 12px; align-items: center; }
.el-picker { display: flex; align-items: center; gap: 8px; }
.el-picker :deep(.remote-select) { width: min(240px, 70vw); }
.el-filters select { padding: 6px 10px; border: 1px solid var(--line); border-radius: var(--r-ctl); font: inherit; background: #fff; }
.sn-text { white-space: pre-line; font-family: var(--font-mono, monospace); font-size: 12px; }
</style>
