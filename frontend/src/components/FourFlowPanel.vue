<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { read } from '../api'
import { message } from '../utils/request'
import { money } from '../utils/money'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'

const props = withDefaults(defineProps<{ projectId?: number; revision?: number; mode?: 'project' | 'finance' }>(), {
  mode: 'project',
})

const data = ref<Row | null>(null)
const loading = ref(false)
const error = ref('')
const gapFilter = ref<'all' | 'shipped_uninvoiced' | 'invoiced_unpaid' | 'paid_uninvoiced' | 'received_uninvoiced'>('all')
let generation = 0

const fmt = (value: unknown) => money(value, { currency: true })
const hasPositive = (value: unknown) => Number(value || 0) > 0

const salesStages = computed(() => {
  const s = data.value?.sales
  if (!s) return []
  return [
    { key: 'contract', label: '合同额', amount: s.contract_amount, pct: Number(s.contract_amount) > 0 ? 100 : 0, sub: `${s.equipment_quantity ?? 0} 台设备` },
    { key: 'shipped', label: '发货额', amount: s.shipped_amount, pct: Number(s.shipped_pct || 0), sub: `已发 ${s.shipped_quantity ?? 0}/${s.equipment_quantity ?? 0} 台 · 验收 ${s.accepted_quantity ?? 0} 台` },
    { key: 'invoiced', label: '销项开票', amount: s.invoiced_amount, pct: Number(s.invoiced_pct || 0), sub: `开票进度 ${s.invoiced_pct ?? 0}%` },
    { key: 'paid', label: '客户回款', amount: s.paid_amount, pct: Number(s.paid_pct || 0), sub: `回款进度 ${s.paid_pct ?? 0}%` },
  ]
})

const purchaseStages = computed(() => {
  const p = data.value?.purchase
  if (!p) return []
  return [
    { key: 'ordered', label: '已批采购', amount: p.ordered_amount, pct: Number(p.ordered_amount) > 0 ? 100 : 0, sub: '已批准/收货净额' },
    { key: 'received', label: '采购收货', amount: p.received_amount, pct: Number(p.received_pct || 0), sub: `收货进度 ${p.received_pct ?? 0}%` },
    { key: 'invoiced', label: '进项收票', amount: p.invoiced_amount, pct: Number(p.invoiced_pct || 0), sub: `收票进度 ${p.invoiced_pct ?? 0}%` },
    { key: 'paid', label: '已付货款', amount: p.paid_amount, pct: Number(p.paid_pct || 0), sub: `付款进度 ${p.paid_pct ?? 0}%` },
  ]
})

const gapProjects = computed<Row[]>(() => {
  const list = (data.value?.projects || []) as Row[]
  if (gapFilter.value === 'all') return list
  if (gapFilter.value === 'shipped_uninvoiced') return list.filter(row => hasPositive(row.sales?.shipped_uninvoiced))
  if (gapFilter.value === 'invoiced_unpaid') return list.filter(row => hasPositive(row.sales?.invoiced_unpaid))
  if (gapFilter.value === 'paid_uninvoiced') return list.filter(row => hasPositive(row.purchase?.paid_uninvoiced))
  return list.filter(row => hasPositive(row.purchase?.received_uninvoiced))
})

async function load() {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const result =
      props.mode === 'project' && props.projectId
        ? await read(`/business/projects/${props.projectId}/four-flow/`)
        : await read('/business/entries/four-flow/', props.projectId ? { project: props.projectId } : undefined)
    if (current === generation) data.value = result
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

watch(() => [props.mode, props.projectId, props.revision], load, { immediate: true })
</script>
<template>
  <section class="four-flow" aria-label="四流合一进度">
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <template v-else-if="data?.sales && data?.purchase">
      <div class="four-flow-grid" :aria-busy="loading">
        <article class="panel four-flow-card" aria-label="销售四流">
          <header class="four-flow-head">
            <div>
              <h3>销售四流</h3>
              <small class="muted">合同 → 发货 → 开票 → 回款</small>
            </div>
            <div class="four-flow-badges">
              <span v-if="hasPositive(data.sales.shipped_uninvoiced)" class="ff-badge is-warn">已发未开票 {{ fmt(data.sales.shipped_uninvoiced) }}</span>
              <span v-if="hasPositive(data.sales.invoiced_unpaid)" class="ff-badge is-risk">已开票未回款 {{ fmt(data.sales.invoiced_unpaid) }}</span>
              <span v-if="!hasPositive(data.sales.shipped_uninvoiced) && !hasPositive(data.sales.invoiced_unpaid)" class="ff-badge is-ok">货票款一致</span>
            </div>
          </header>
          <div class="four-flow-stages">
            <div v-for="stage in salesStages" :key="stage.key" class="ff-stage">
              <div class="ff-stage-top">
                <span>{{ stage.label }}</span>
                <strong>{{ fmt(stage.amount) }}</strong>
              </div>
              <div class="ff-track"><span :style="{ width: `${stage.pct}%` }" /></div>
              <small>{{ stage.sub }}</small>
            </div>
          </div>
        </article>

        <article class="panel four-flow-card" aria-label="采购四流">
          <header class="four-flow-head">
            <div>
              <h3>采购四流</h3>
              <small class="muted">已批采购 → 收货 → 收票 → 付款</small>
            </div>
            <div class="four-flow-badges">
              <span v-if="hasPositive(data.purchase.paid_uninvoiced)" class="ff-badge is-risk">已付未收票 {{ fmt(data.purchase.paid_uninvoiced) }}</span>
              <span v-if="hasPositive(data.purchase.received_uninvoiced)" class="ff-badge is-warn">已收货未收票 {{ fmt(data.purchase.received_uninvoiced) }}</span>
              <span v-if="!hasPositive(data.purchase.paid_uninvoiced) && !hasPositive(data.purchase.received_uninvoiced)" class="ff-badge is-ok">货票款一致</span>
            </div>
          </header>
          <div class="four-flow-stages">
            <div v-for="stage in purchaseStages" :key="stage.key" class="ff-stage">
              <div class="ff-stage-top">
                <span>{{ stage.label }}</span>
                <strong>{{ fmt(stage.amount) }}</strong>
              </div>
              <div class="ff-track"><span class="is-purchase" :style="{ width: `${stage.pct}%` }" /></div>
              <small>{{ stage.sub }}</small>
            </div>
          </div>
        </article>
      </div>

      <section v-if="mode === 'finance'" class="panel four-flow-gaps" aria-label="四流差异项目清单">
        <header class="panel-heading">
          <div>
            <h3>四流差异预警项目 <small class="muted">（共 {{ data.project_count ?? 0 }} 个项目，{{ data.gap_count ?? 0 }} 个存在欠票或欠款差异）</small></h3>
          </div>
          <div class="ff-filter-tabs" role="group" aria-label="筛选四流差异类型">
            <button type="button" :class="{ active: gapFilter === 'all' }" @click="gapFilter = 'all'">全部差异</button>
            <button type="button" :class="{ active: gapFilter === 'shipped_uninvoiced' }" @click="gapFilter = 'shipped_uninvoiced'">已发未开票</button>
            <button type="button" :class="{ active: gapFilter === 'invoiced_unpaid' }" @click="gapFilter = 'invoiced_unpaid'">已开票未回款</button>
            <button type="button" :class="{ active: gapFilter === 'paid_uninvoiced' }" @click="gapFilter = 'paid_uninvoiced'">已付未收票</button>
            <button type="button" :class="{ active: gapFilter === 'received_uninvoiced' }" @click="gapFilter = 'received_uninvoiced'">已收货未收票</button>
          </div>
        </header>
        <BusinessTable label="四流差异项目" :data="gapProjects" empty-text="当前筛选下暂无货票款差异项目">
          <el-table-column label="项目" min-width="190">
            <template #default="{ row }">
              <router-link :to="{ path: `/projects/${row.id}`, query: { tab: 'finance' } }"><strong>{{ row.name }}</strong></router-link>
              <small class="ff-sub-code">{{ row.code }} · {{ row.customer_name }}</small>
            </template>
          </el-table-column>
          <el-table-column label="合同 / 回款" min-width="140" align="right">
            <template #default="{ row }">
              <span>{{ fmt(row.sales.contract_amount) }}</span>
              <small class="ff-sub-code">回款 {{ fmt(row.sales.paid_amount) }}</small>
            </template>
          </el-table-column>
          <el-table-column label="已发未开票" min-width="115" align="right">
            <template #default="{ row }">
              <strong :class="hasPositive(row.sales.shipped_uninvoiced) ? 'ff-num-warn' : 'muted'">{{ fmt(row.sales.shipped_uninvoiced) }}</strong>
            </template>
          </el-table-column>
          <el-table-column label="已开票未回款" min-width="120" align="right">
            <template #default="{ row }">
              <strong :class="hasPositive(row.sales.invoiced_unpaid) ? 'ff-num-risk' : 'muted'">{{ fmt(row.sales.invoiced_unpaid) }}</strong>
            </template>
          </el-table-column>
          <el-table-column label="已付未收票" min-width="115" align="right">
            <template #default="{ row }">
              <strong :class="hasPositive(row.purchase.paid_uninvoiced) ? 'ff-num-risk' : 'muted'">{{ fmt(row.purchase.paid_uninvoiced) }}</strong>
            </template>
          </el-table-column>
          <el-table-column label="已收货未收票" min-width="120" align="right">
            <template #default="{ row }">
              <strong :class="hasPositive(row.purchase.received_uninvoiced) ? 'ff-num-warn' : 'muted'">{{ fmt(row.purchase.received_uninvoiced) }}</strong>
            </template>
          </el-table-column>
        </BusinessTable>
      </section>
    </template>
  </section>
</template>
<style scoped>
.four-flow { display: grid; gap: 12px; margin-bottom: 12px; }
.four-flow-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.four-flow-card { margin: 0; padding: 12px 16px; display: grid; gap: 10px; }
.four-flow-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.four-flow-head h3 { margin: 0; font-size: 14px; }
.four-flow-head small { font-size: 12px; }
.four-flow-badges { display: flex; flex-wrap: wrap; gap: 6px; }
.ff-badge { display: inline-flex; align-items: center; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 500; font-variant-numeric: tabular-nums; }
.ff-badge.is-ok { background: var(--ok-wash); color: var(--ok); }
.ff-badge.is-warn { background: var(--warn-wash); color: var(--warn); }
.ff-badge.is-risk { background: var(--risk-wash); color: var(--risk); }
.four-flow-stages { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
.ff-stage { display: grid; gap: 4px; padding: 8px 10px; border: 1px solid var(--surface-border); border-radius: 6px; background: var(--surface); }
.ff-stage-top { display: grid; gap: 2px; }
.ff-stage-top span { font-size: 12px; color: var(--ink-4); }
.ff-stage-top strong { font-size: 14px; color: var(--brand-ink); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.ff-track { height: 5px; border-radius: 999px; background: var(--subtle-2); overflow: hidden; }
.ff-track span { display: block; height: 100%; border-radius: 999px; background: var(--brand); }
.ff-track span.is-purchase { background: var(--ok); }
.ff-stage small { font-size: 11px; color: var(--mute); line-height: 1.4; }
.four-flow-gaps { margin: 0; padding: 14px 16px; }
.four-flow-gaps h3 { margin: 0; font-size: 15px; }
.four-flow-gaps h3 small { font-weight: 400; font-size: 12px; }
.ff-filter-tabs { display: flex; flex-wrap: wrap; gap: 6px; }
.ff-filter-tabs button { padding: 4px 10px; border: 1px solid var(--field-line); border-radius: 6px; background: var(--surface); color: var(--ink-2); font-size: 12px; cursor: pointer; }
.ff-filter-tabs button.active { border-color: var(--brand-line); background: var(--brand-wash-2); color: var(--brand-ink); font-weight: 600; }
.ff-sub-code { display: block; color: var(--mute); font-size: 12px; font-variant-numeric: tabular-nums; }
.ff-num-warn { color: var(--warn); font-variant-numeric: tabular-nums; }
.ff-num-risk { color: var(--risk); font-variant-numeric: tabular-nums; }
@media (max-width: 980px) { .four-flow-grid { grid-template-columns: 1fr; } }
@media (max-width: 640px) { .four-flow-stages { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
</style>
