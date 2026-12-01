<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { read } from '../api'
import { partTypeLabel, partTypes } from '../product-categories'
import { pageSize } from '../pagination'
import { useNarrow } from '../utils/media'
import { money } from '../utils/money'
import { quantityText } from '../utils/quantity'
import { message } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'
import ListPagination from './ListPagination.vue'

const props = defineProps<{ revision?: number; compact?: boolean }>()

const narrow = useNarrow()
const days = ref('90')
const partType = ref('')
const search = ref('')
const unusedOnly = ref(false)
const page = ref(1)
const count = ref(0)
const totalQty = ref('0')
const totalValue = ref<string | null>(null)
const rows = ref<Row[]>([])
const busy = ref(false)
const error = ref('')

const hasValue = computed(() => totalValue.value !== null)

let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const res = await read('/business/stocks/stale/', {
      days: days.value,
      ...(partType.value ? { part_type: partType.value } : {}),
      ...(search.value.trim() ? { search: search.value.trim() } : {}),
      ...(unusedOnly.value ? { unused_only: 'true' } : {}),
      page: page.value,
      page_size: pageSize.value,
    })
    if (current !== generation) return
    rows.value = Array.isArray(res?.results) ? res.results : []
    count.value = Number(res?.count) || 0
    totalQty.value = String(res?.total_quantity || '0')
    totalValue.value = res?.total_value != null ? String(res.total_value) : null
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

watch(() => props.revision, () => { void load() })
watch(pageSize, () => { page.value = 1; void load() })
void load()
</script>

<template>
  <section class="panel stale-panel" aria-label="呆滞料复用池">
    <div class="stale-head">
      <div>
        <h2>呆滞料复用池 <span class="record-count">{{ count }}</span></h2>
        <p class="muted">
          长期未出入库的在库物料（当前门槛 ≥ {{ days }} 天，在库总量 {{ quantityText(totalQty) }}<template v-if="hasValue"> · 占用资金 <strong>¥ {{ money(totalValue) }}</strong></template>）。设计选型与项目备料前可先核对复用，减少重复采购。
        </p>
      </div>
      <div class="toolbar">
        <el-button :loading="busy" @click="load">刷新</el-button>
      </div>
    </div>

    <form class="toolbar stale-filters" @submit.prevent="submitFilter">
      <select v-model="days" aria-label="呆滞天数" @change="submitFilter">
        <option value="60">60 天以上未动</option>
        <option value="90">90 天以上未动</option>
        <option value="180">180 天以上未动</option>
        <option value="365">1 年以上未动</option>
      </select>
      <select v-model="partType" aria-label="物料类别" @change="submitFilter">
        <option value="">全部类别</option>
        <option v-for="(label, val) in partTypes" :key="val" :value="val">{{ label }}</option>
      </select>
      <input v-model="search" type="search" class="stale-search" aria-label="搜索呆滞料" placeholder="物料编码、名称、规格、图号、品牌或库位" />
      <label class="stale-check"><input v-model="unusedOnly" type="checkbox" @change="submitFilter" />仅看在手项目未使用</label>
      <el-button native-type="submit" :loading="busy">查询</el-button>
    </form>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="busy && !rows.length" role="status">正在检索呆滞库存…</p>
    <p v-else-if="!rows.length && !error" class="muted" role="status">当前条件下没有呆滞物料。</p>

    <BusinessTable v-if="rows.length && !narrow && !compact" label="呆滞料列表" :data="rows" :numbered="true" stripe>
      <el-table-column prop="item_code" label="物料编码" width="130" />
      <el-table-column label="物料名称 / 规格" min-width="200">
        <template #default="{ row }">
          <strong>{{ row.item_name }}</strong>
          <small class="record-secondary">{{ [row.specification, row.brand, row.drawing_number ? `图号 ${row.drawing_number}` : ''].filter(Boolean).join(' · ') || '—' }}</small>
        </template>
      </el-table-column>
      <el-table-column label="类别" width="85"><template #default="{ row }">{{ partTypeLabel(row.part_type) || '—' }}</template></el-table-column>
      <el-table-column prop="location" label="库位" width="110" />
      <el-table-column label="现存数量" width="105" align="right"><template #default="{ row }"><strong>{{ quantityText(row.quantity) }}</strong> {{ row.unit }}</template></el-table-column>
      <el-table-column v-if="hasValue" label="结存金额" width="115" align="right"><template #default="{ row }">¥ {{ money(row.value) }}</template></el-table-column>
      <el-table-column label="未动天数 / 最近流水" width="150">
        <template #default="{ row }">
          <span class="stale-days">{{ row.idle_days }} 天</span>
          <small class="record-secondary">{{ row.last_move_date }}</small>
        </template>
      </el-table-column>
      <el-table-column label="在手项目占用" width="120">
        <template #default="{ row }">{{ row.active_bom_projects > 0 ? `${row.active_bom_projects} 个项目引用` : '无在手引用' }}</template>
      </el-table-column>
    </BusinessTable>

    <ul v-else-if="rows.length" class="stale-cards" aria-label="呆滞料列表">
      <li v-for="row in rows" :key="row.id" class="stale-card">
        <div class="stale-card-top">
          <strong>{{ row.item_code }} · {{ row.item_name }}</strong>
          <span class="stale-days">{{ row.idle_days }} 天未动</span>
        </div>
        <p class="record-secondary">{{ [row.specification, row.brand, row.location].filter(Boolean).join(' · ') }}</p>
        <p class="record-secondary">
          现存 <strong>{{ quantityText(row.quantity) }} {{ row.unit }}</strong>
          <template v-if="row.value != null"> · ¥ {{ money(row.value) }}</template>
          · {{ row.active_bom_projects > 0 ? `${row.active_bom_projects} 个在手项目引用` : '无在手项目引用（优先复用）' }}
        </p>
      </li>
    </ul>

    <ListPagination v-if="count > 0" :page="page" :total="count" @change="page = $event; load()" />
  </section>
</template>

<style scoped>
.stale-panel { display: flex; flex-direction: column; gap: 12px; }
.stale-head { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.stale-head h2 { margin: 0 0 4px; }
.stale-head p { margin: 0; font-size: 13px; }
.stale-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.stale-filters select, .stale-search { height: 36px; padding: 0 10px; border: 1px solid var(--field-line); border-radius: var(--r-field); background: #fff; font-size: 13px; }
.stale-search { flex: 1 1 200px; min-width: 180px; }
.stale-check { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; }
.stale-days { color: var(--warn); font-weight: 600; font-variant-numeric: tabular-nums; }
.stale-cards { list-style: none; margin: 0; padding: 0; display: grid; gap: 10px; }
.stale-card { padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 4px; }
.stale-card-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
</style>
