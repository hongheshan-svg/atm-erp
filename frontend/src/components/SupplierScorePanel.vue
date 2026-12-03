<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import BusinessTable from './BusinessTable.vue'
import { read } from '../api'
import { message } from '../utils/request'
import type { Row } from '../types'

// 供应商评分卡：交期 40、质量 40、价格 20，由收货、退货、质保和成交价自动计算；收货不足 3 批只给参考分。
const props = defineProps<{ revision?: number }>()
const months = ref(12)
const data = ref<Row | null>(null)
const loading = ref(false)
const error = ref('')
async function load() {
  loading.value = true
  error.value = ''
  try { data.value = await read('/business/supplier-scorecard/', { months: months.value }) }
  catch (e) { error.value = message(e) }
  finally { loading.value = false }
}
const rate = (value: unknown) => value == null ? '—' : `${value}%`
watch(() => props.revision, load)
watch(months, load)
onMounted(load)
</script>

<template>
  <section class="panel" aria-label="供应商评价">
    <header class="panel-heading">
      <div>
        <h2>供应商评价</h2>
        <p class="muted">按收货记录自动打分：准时交货（40 分，实际收货日不晚于承诺交期）、质量（40 分，扣除退货率和质保问题率）、价格（20 分，与同物料其他供应商成交均价比较，100 为持平）。85 分以上 A、70 以上 B、60 以上 C，收货不足 {{ data?.min_batches ?? 3 }} 批不评级。</p>
      </div>
      <div class="toolbar">
        <select v-model.number="months" aria-label="统计期间"><option :value="6">近 6 个月</option><option :value="12">近 12 个月</option><option :value="24">近 24 个月</option></select>
        <el-button :loading="loading" @click="load">刷新</el-button>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <BusinessTable label="供应商评分卡" :data="data?.results || []" stripe>
      <el-table-column prop="code" label="编码" width="100" />
      <el-table-column prop="name" label="供应商" min-width="160" show-overflow-tooltip />
      <el-table-column label="评级" width="70"><template #default="{ row }"><strong :class="`grade grade-${row.grade || 'none'}`">{{ row.grade || '—' }}</strong></template></el-table-column>
      <el-table-column prop="score" label="总分" width="70" align="right" />
      <el-table-column prop="batches" label="收货批次" width="86" align="right" />
      <el-table-column label="准时率" width="86" align="right"><template #default="{ row }">{{ rate(row.on_time_rate) }}</template></el-table-column>
      <el-table-column label="平均延误" width="90" align="right"><template #default="{ row }">{{ row.average_late_days }} 天</template></el-table-column>
      <el-table-column label="退货率" width="80" align="right"><template #default="{ row }">{{ rate(row.return_rate) }}</template></el-table-column>
      <el-table-column prop="warranty_cases" label="质保问题" width="86" align="right" />
      <el-table-column label="价格指数" width="90" align="right"><template #default="{ row }">{{ row.price_index ?? '无可比' }}</template></el-table-column>
    </BusinessTable>
    <p v-if="!loading && data && !data.results.length" class="muted">所选期间没有收货记录。</p>
  </section>
</template>

<style scoped>
.grade-A { color: var(--el-color-success); }
.grade-C, .grade-D { color: var(--el-color-danger); }
</style>
