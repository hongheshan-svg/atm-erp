<script setup lang="ts">
// 经营报表的图形化视图：上排是全公司趋势与账龄（独立于项目筛选），下排跟随当前项目筛选。
// 每张图的精确数值都能在页面其余部分（趋势表、汇总卡片、明细表）读到，图只负责直观。
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import EChart from './EChart.vue'
import { resourceFilters } from '../resource-ui'
import { agingOption, balanceOption, outflowOption, riskOption, RISK, RISK_LABEL, statusOption, topProjectsOption, trendOption } from '../utils/report-charts'
import type { Row } from '../types'

const props = defineProps<{ data: Row; aging?: Row | null }>()
const router = useRouter()
const trend = computed<Row[]>(() => props.data.company?.monthly_trend ?? [])
const charts = computed<Row | null>(() => props.data.charts ?? null)
const risk = computed<Record<string, number>>(() => charts.value?.risk_counts ?? {})
const status = computed<Record<string, number>>(() => charts.value?.status_counts ?? {})
const top = computed<Row[]>(() => charts.value?.top_projects ?? [])
const statusLabels = resourceFilters.projects!.options
const hasAging = computed(() => Boolean(props.aging && (Number(props.aging.receivable_total) > 0 || Number(props.aging.payable_total) > 0)))
const hasBalance = computed(() => Number(props.data.summary?.receivable) > 0 || Number(props.data.summary?.payable) > 0)
const riskKeys = ['red', 'yellow', 'green'] as const

const options = computed(() => ({
  trend: trendOption(trend.value),
  outflow: outflowOption(trend.value),
  aging: props.aging ? agingOption(props.aging) : null,
  risk: riskOption(risk.value),
  status: statusOption(status.value, statusLabels),
  balance: balanceOption(props.data.summary ?? {}),
  top: topProjectsOption(top.value),
}))
function openProject(params: Record<string, unknown>) {
  const row = top.value[Number(params.dataIndex)]
  if (row && row.can_open !== false) void router.push(`/projects/${row.id}`)
}
</script>
<template>
  <section class="panel report-charts" aria-label="经营图表">
    <header class="panel-heading"><h2>经营图表</h2><small class="muted">悬停查看精确金额；精确数值以下方表格为准</small></header>
    <div v-if="trend.length" class="chart-grid">
      <figure class="chart-card">
        <figcaption>近 6 个月签单、回款与净现金流<small>全公司</small></figcaption>
        <EChart :option="options.trend" label="近 6 个月新签合同、客户回款柱状图与月净现金流折线" />
      </figure>
      <figure class="chart-card">
        <figcaption>近 6 个月现金支出构成<small>全公司</small></figcaption>
        <EChart :option="options.outflow" label="近 6 个月采购项目支出、实发工资、公司运营费用堆叠柱状图" />
      </figure>
    </div>
    <div class="chart-grid">
      <figure class="chart-card">
        <figcaption>项目风险分布<small>当前筛选 {{ data.summary?.projects ?? 0 }} 个项目</small></figcaption>
        <EChart v-if="data.summary?.projects" :option="options.risk" label="项目风险灯分布环形图" :height="240" />
        <p v-else class="chart-empty">筛选结果中暂无可统计的项目</p>
        <ul class="chart-key" aria-label="风险灯说明">
          <li v-for="key in riskKeys" :key="key"><span class="swatch" :style="{ background: RISK[key] }" />{{ RISK_LABEL[key] }} <strong>{{ risk[key] ?? 0 }}</strong></li>
        </ul>
      </figure>
      <figure class="chart-card">
        <figcaption>项目状态分布<small>当前筛选</small></figcaption>
        <EChart v-if="data.summary?.projects" :option="options.status" label="项目状态分布横向柱状图" :height="240" />
        <p v-else class="chart-empty">筛选结果中暂无可统计的项目</p>
      </figure>
      <figure class="chart-card">
        <figcaption>待收 / 待付中的逾期<small>当前筛选</small></figcaption>
        <EChart v-if="hasBalance" :option="options.balance" label="待收款与待付款中未逾期和已逾期金额堆叠条形图" :height="200" />
        <p v-else class="chart-empty">当前没有待收或待付余额</p>
      </figure>
      <figure class="chart-card">
        <figcaption>逾期账龄<small>全公司</small></figcaption>
        <EChart v-if="hasAging && options.aging" :option="options.aging" label="逾期应收与逾期应付按账龄段堆叠条形图" :height="200" />
        <p v-else class="chart-empty">{{ aging ? '当前没有逾期应收或应付' : '账龄数据加载中或无权查看' }}</p>
      </figure>
    </div>
    <figure v-if="top.length" class="chart-card chart-wide">
      <figcaption>合同额前 {{ top.length }} 的项目：合同额与实际成本<small>当前筛选 · 点击柱条打开项目</small></figcaption>
      <EChart :option="options.top" label="合同额最高项目的合同额与实际成本对比条形图" :height="Math.max(200, top.length * 40 + 60)" @select="openProject" />
    </figure>
  </section>
</template>
<style scoped>
.report-charts { display: flex; flex-direction: column; gap: 12px; margin-bottom: 12px; }
.chart-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.chart-card { margin: 0; padding: 12px 14px; border: 1px solid var(--line); border-radius: 8px; background: var(--panel); min-width: 0; }
.chart-card figcaption { display: flex; justify-content: space-between; gap: 8px; margin-bottom: 8px; font-size: 13px; font-weight: 600; color: var(--ink); }
.chart-card figcaption small { font-weight: 400; color: var(--ink-5); font-size: 12px; }
.chart-empty { display: grid; place-items: center; min-height: 160px; margin: 0; color: var(--ink-5); font-size: 13px; }
.chart-key { display: flex; flex-wrap: wrap; justify-content: center; gap: 6px 16px; margin: 4px 0 0; padding: 0; list-style: none; font-size: 12px; color: var(--ink-3); }
.chart-key strong { margin-left: 2px; color: var(--ink); font-variant-numeric: tabular-nums; }
.swatch { display: inline-block; width: 8px; height: 8px; margin-right: 6px; border-radius: 2px; }
@media (max-width: 900px) { .chart-grid { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 600px) {
  .chart-card { padding: 10px; }
  .chart-card figcaption { flex-direction: column; gap: 2px; }
}
</style>
