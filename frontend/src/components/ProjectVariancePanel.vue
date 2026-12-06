<script setup lang="ts">
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read } from '../api'
import { money } from '../utils/money'
import { quantityText as qty } from '../utils/quantity'
import { message } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'

const props = defineProps<{ projectId: number; revision?: number }>()

const data = ref<Row | null>(null)
const error = ref('')
const detailTab = ref<'ecn' | 'price' | 'tasks'>('ecn')
let generation = 0

const fmt = (val: unknown) => money(val, { currency: true })

async function load() {
  const current = ++generation
  error.value = ''
  try {
    const res = await read(`/business/projects/${props.projectId}/variance-analysis/`)
    if (current === generation) data.value = res
  } catch (e) {
    if (current === generation) error.value = message(e)
  }
}

watch(() => [props.projectId, props.revision], load, { immediate: true })

async function copyEvidence() {
  const d = data.value
  if (!d?.ecn_loss || !d?.price_variance) return
  const lines = [
    `【项目成本归因与变更损失清单】${d.project?.code || ''} ${d.project?.name || ''}`,
    `- 工程改版与报废损失：¥ ${d.ecn_loss.total}（换版 ${d.ecn_loss.revision_count} 次；报废 ¥ ${d.ecn_loss.scrap_cost} / 送修 ¥ ${d.ecn_loss.rework_move_cost} / 返修采购 ¥ ${d.ecn_loss.rework_purchase}）`,
    `- 采购涨价溢价合计：¥ ${d.price_variance.overrun_total}（议价节约 ¥ ${d.price_variance.savings_total}，净价差 ¥ ${d.price_variance.net_variance}）`,
    `- 质保与售后投入：¥ ${d.service_erosion?.total || '0.00'}`,
  ]
  for (const row of (d.ecn_loss.details || []) as Row[]) {
    lines.push(`  · [${row.kind}] ${row.date} ${row.item_code} ${row.item_name}：¥ ${row.amount}（${row.reason || '—'}）`)
  }
  const text = lines.join('\n')
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success('已复制成本归因与变更签证举证清单。')
  } catch {
    ElMessage.info(text)
  }
}
</script>
<template>
  <section v-if="data?.ecn_loss && data?.price_variance" class="variance-panel" aria-label="项目超支归因与变更损失">
    <header class="variance-head">
      <div>
        <h3>超支归因与工程变更损失账</h3>
        <small class="muted">按工程改版报废、采购涨价偏差、工时费用消耗与售后侵蚀四个维度复盘成本来源（只读投影）</small>
      </div>
      <el-button size="small" @click="copyEvidence">复制复盘 / 签证举证清单</el-button>
    </header>

    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />

    <div class="variance-cards">
      <div class="v-card" :class="{ 'is-risk': Number(data.ecn_loss.total) > 0 }">
        <span>工程改版与报废损失</span>
        <strong>{{ fmt(data.ecn_loss.total) }}</strong>
        <small>换版 {{ data.ecn_loss.revision_count }} 次 · 报废 {{ fmt(data.ecn_loss.scrap_cost) }} · 返修 {{ fmt(data.ecn_loss.rework_purchase) }}</small>
      </div>
      <div class="v-card" :class="{ 'is-warn': Number(data.price_variance.overrun_total) > 0 }">
        <span>采购涨价溢价</span>
        <strong>{{ fmt(data.price_variance.overrun_total) }}</strong>
        <small>相对协议/历史均价；议价节约 {{ fmt(data.price_variance.savings_total) }}</small>
      </div>
      <div class="v-card" :class="{ 'is-risk': Number(data.labor_expense?.labor_overrun) > 0 || Number(data.labor_expense?.expense_overrun) > 0 }">
        <span>人工 / 费用超预算</span>
        <strong>{{ fmt((Number(data.labor_expense?.labor_overrun || 0) + Number(data.labor_expense?.expense_overrun || 0)).toFixed(2)) }}</strong>
        <small>人工实际 {{ fmt(data.labor_expense?.labor_actual) }} · 费用实际 {{ fmt(data.labor_expense?.expense_actual) }}</small>
      </div>
      <div class="v-card" :class="{ 'is-warn': Number(data.service_erosion?.total) > 0 }">
        <span>质保 / 售后成本侵蚀</span>
        <strong>{{ fmt(data.service_erosion?.total) }}</strong>
        <small>材料 {{ fmt(data.service_erosion?.materials) }} · 人工 {{ fmt(data.service_erosion?.labor) }}</small>
      </div>
    </div>

    <div class="v-tabs" role="tablist">
      <button type="button" :class="{ active: detailTab === 'ecn' }" @click="detailTab = 'ecn'">改版与报废明细（{{ data.ecn_loss.details?.length || 0 }}）</button>
      <button type="button" :class="{ active: detailTab === 'price' }" @click="detailTab = 'price'">采购涨价 Top 明细（{{ data.price_variance.drivers?.length || 0 }}）</button>
      <button type="button" :class="{ active: detailTab === 'tasks' }" @click="detailTab = 'tasks'">高工时消耗任务（{{ data.labor_expense?.top_tasks?.length || 0 }}）</button>
    </div>

    <BusinessTable v-if="detailTab === 'ecn'" label="改版与报废损失明细" :data="data.ecn_loss.details || []" empty-text="本项目暂无改版报废或返修损失">
      <el-table-column prop="date" label="日期" width="110" />
      <el-table-column prop="kind" label="类型" width="110" />
      <el-table-column label="物料" min-width="180"><template #default="{ row }"><strong>{{ row.item_name }}</strong> <small class="muted">{{ row.item_code }}</small></template></el-table-column>
      <el-table-column prop="reason" label="原因 / 单号" min-width="160" />
      <el-table-column label="损失金额" width="120" align="right"><template #default="{ row }"><strong class="v-risk">{{ fmt(row.amount) }}</strong></template></el-table-column>
    </BusinessTable>

    <BusinessTable v-else-if="detailTab === 'price'" label="采购涨价明细" :data="data.price_variance.drivers || []" empty-text="本项目暂无高于协议价或历史均价的采购明细">
      <el-table-column prop="purchase_code" label="采购单" width="115" />
      <el-table-column label="物料" min-width="170"><template #default="{ row }"><strong>{{ row.item_name }}</strong> <small class="muted">{{ row.item_code }}</small></template></el-table-column>
      <el-table-column label="数量" width="90" align="right"><template #default="{ row }">{{ qty(row.quantity) }} {{ row.unit }}</template></el-table-column>
      <el-table-column label="基线价" width="115" align="right"><template #default="{ row }">{{ fmt(row.baseline_price) }} <small class="muted">({{ row.basis }})</small></template></el-table-column>
      <el-table-column label="实采单价" width="105" align="right"><template #default="{ row }">{{ fmt(row.actual_price) }}</template></el-table-column>
      <el-table-column label="涨价溢价" width="115" align="right"><template #default="{ row }"><strong class="v-warn">+{{ fmt(row.variance) }}</strong></template></el-table-column>
    </BusinessTable>

    <BusinessTable v-else label="高工时消耗任务" :data="data.labor_expense?.top_tasks || []" empty-text="本项目暂无任务工时记录">
      <el-table-column prop="title" label="任务" min-width="200" />
      <el-table-column prop="hours" label="累计工时（h）" width="130" align="right" />
      <el-table-column label="人工成本" width="130" align="right"><template #default="{ row }"><strong>{{ fmt(row.cost) }}</strong></template></el-table-column>
    </BusinessTable>
  </section>
</template>
<style scoped>
.variance-panel { margin-top: 20px; padding-top: 16px; border-top: 1px solid var(--surface-border); display: grid; gap: 12px; }
.variance-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.variance-head h3 { margin: 0; font-size: 15px; }
.variance-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 10px; }
.v-card { padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); display: grid; gap: 4px; }
.v-card span { font-size: 12px; color: var(--ink-4); }
.v-card strong { font-size: 18px; color: var(--brand-ink); font-variant-numeric: tabular-nums; }
.v-card small { font-size: 11px; color: var(--mute); line-height: 1.4; }
.v-card.is-risk strong { color: var(--risk); }
.v-card.is-warn strong { color: var(--warn); }
.v-tabs { display: flex; flex-wrap: wrap; gap: 6px; }
.v-tabs button { padding: 4px 10px; border: 1px solid var(--field-line); border-radius: 6px; background: var(--surface); color: var(--ink-2); font-size: 12px; cursor: pointer; }
.v-tabs button.active { border-color: var(--brand-line); background: var(--brand-wash-2); color: var(--brand-ink); font-weight: 600; }
.v-risk { color: var(--risk); }
.v-warn { color: var(--warn); }
</style>
