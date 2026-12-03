<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import BusinessTable from './BusinessTable.vue'
import { download, read } from '../api'
import { quantityText } from '../utils/quantity'
import { money } from '../utils/money'
import { message } from '../utils/request'
import type { Row } from '../types'

// 库存收发存汇总：期初 + 本期收入 − 本期发出 = 期末；收入按来源、发出按去向分类，金额只对能看库存成本的岗位显示。
const props = defineProps<{ revision?: number }>()
const today = new Date()
const pad = (value: number) => String(value).padStart(2, '0')
const iso = (value: Date) => `${value.getFullYear()}-${pad(value.getMonth() + 1)}-${pad(value.getDate())}`
const start = ref(iso(new Date(today.getFullYear(), today.getMonth(), 1)))
const end = ref(iso(today))
const search = ref('')
const data = ref<Row | null>(null)
const loading = ref(false)
const error = ref('')
const params = () => ({ start: start.value, end: end.value, ...(search.value.trim() ? { search: search.value.trim() } : {}) })

async function load() {
  loading.value = true
  error.value = ''
  try { data.value = await read('/business/stock-summary/', params()) }
  catch (e) { error.value = message(e) }
  finally { loading.value = false }
}
async function exportFile() {
  try { await download('/business/stock-summary/', `库存收发存-${start.value}至${end.value}.xlsx`, { ...params(), file_format: 'xlsx' }) }
  catch (e) { error.value = message(e) }
}
const rows = computed(() => (data.value?.rows || []) as Row[])
const visible = computed(() => Boolean(data.value?.value_visible))
const inflows = computed(() => ((data.value?.flows || []) as Row[]).filter(row => row.side === 'in'))
const outflows = computed(() => ((data.value?.flows || []) as Row[]).filter(row => row.side === 'out'))
const detail = (value: Record<string, string>) => Object.entries(value || {}).map(([label, qty]) => `${label} ${quantityText(qty)}`).join('；')
watch(() => props.revision, load)
onMounted(load)
</script>

<template>
  <section class="panel" aria-label="库存收发存汇总">
    <header class="panel-heading">
      <div>
        <h2>库存收发存汇总</h2>
        <p class="muted">期初 + 本期收入 − 本期发出 = 期末。收入按来源（采购收货、退料、盘盈、委外回料……）、发出按去向（项目领料、采购退货、盘亏、报废……）分类；库位调拨不计收发。</p>
      </div>
      <div class="toolbar">
        <label>开始 <input v-model="start" type="date" aria-label="开始日期" /></label>
        <label>结束 <input v-model="end" type="date" aria-label="结束日期" /></label>
        <input v-model="search" type="search" aria-label="搜索物料" placeholder="编码 / 名称 / 规格" @keyup.enter="load" />
        <el-button type="primary" :loading="loading" @click="load">查询</el-button>
        <el-button @click="exportFile">导出 Excel</el-button>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <template v-if="data">
      <el-alert v-if="data.checks?.mismatched" type="warning" :closable="false" role="alert" :title="`有 ${data.checks.mismatched} 种物料的流水累计与当前库存结存不一致，请联系管理员核对。`" />
      <div v-if="visible" class="summary-strip" aria-label="金额汇总">
        <span>期初 <b>¥{{ money(data.totals.opening_value) }}</b></span>
        <span>本期收入 <b>¥{{ money(data.totals.in_value) }}</b></span>
        <span>本期发出 <b>¥{{ money(data.totals.out_value) }}</b></span>
        <span>期末 <b>¥{{ money(data.totals.closing_value) }}</b></span>
        <span :class="data.balanced ? 'ok' : 'bad'">{{ data.balanced ? '✓ 收发存平衡' : '✗ 收发存不平衡' }}</span>
      </div>
      <div v-if="visible && (inflows.length || outflows.length)" class="flows">
        <p><strong>收入来源：</strong><span v-for="row in inflows" :key="row.kind">{{ row.label }} ¥{{ money(row.value) }}</span></p>
        <p><strong>发出去向：</strong><span v-for="row in outflows" :key="row.kind">{{ row.label }} ¥{{ money(row.value) }}</span></p>
      </div>
      <BusinessTable label="库存收发存汇总表" :data="rows" stripe>
        <el-table-column prop="item_code" label="物料编码" width="120" />
        <el-table-column label="物料名称" min-width="160">
          <template #default="{ row }">{{ row.item_name }}<span v-if="row.specification" class="muted"> · {{ row.specification }}</span></template>
        </el-table-column>
        <el-table-column label="期初" width="110"><template #default="{ row }">{{ quantityText(row.opening_quantity) }}<div v-if="visible" class="muted">¥{{ money(row.opening_value) }}</div></template></el-table-column>
        <el-table-column label="本期收入" width="110"><template #default="{ row }">{{ quantityText(row.in_quantity) }}<div v-if="visible" class="muted">¥{{ money(row.in_value) }}</div></template></el-table-column>
        <el-table-column label="本期发出" width="110"><template #default="{ row }">{{ quantityText(row.out_quantity) }}<div v-if="visible" class="muted">¥{{ money(row.out_value) }}</div></template></el-table-column>
        <el-table-column label="期末" width="110"><template #default="{ row }">{{ quantityText(row.closing_quantity) }}<div v-if="visible" class="muted">¥{{ money(row.closing_value) }}</div></template></el-table-column>
        <el-table-column label="收入构成" min-width="150"><template #default="{ row }">{{ detail(row.in_detail) || '—' }}</template></el-table-column>
        <el-table-column label="发出构成" min-width="150"><template #default="{ row }">{{ detail(row.out_detail) || '—' }}</template></el-table-column>
      </BusinessTable>
      <p v-if="!loading && !rows.length" class="muted">所选期间没有库存和收发记录。</p>
    </template>
  </section>
</template>

<style scoped>
.toolbar label { display: inline-flex; align-items: center; gap: 4px; font-size: 13px; white-space: nowrap; }
.summary-strip { display: flex; flex-wrap: wrap; gap: 18px; margin: 10px 0; font-size: 14px; }
.summary-strip .ok { color: var(--el-color-success); }
.summary-strip .bad { color: var(--el-color-danger); }
.flows { margin-bottom: 10px; font-size: 13px; }
.flows p { margin: 4px 0; display: flex; flex-wrap: wrap; gap: 12px; }
</style>
