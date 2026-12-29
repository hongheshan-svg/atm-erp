<script setup lang="ts">
import BusinessTable from './BusinessTable.vue'
import { computed, defineAsyncComponent, ref, watch } from 'vue'
import { budgetOption } from '../utils/project-charts'
import { read, write } from '../api'
import { manager } from '../session'
import { message, requestKey } from '../utils/request'
import { money } from '../utils/money'
import { costReasonCommand } from '../modules/purchases'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import CostSources from './CostSources.vue'
import UnitBudgetPanel from './UnitBudgetPanel.vue'
import ProjectVariancePanel from './ProjectVariancePanel.vue'
const showSources = ref(false)
const amount = (value: unknown) => money(value, { placeholder: '未设置' })
// contract 只在有金额权限时由项目页传入，用于指标带里的毛利；不传则不显示合同与毛利。
const props = defineProps<{ projectId: number; revision: number; status: string; canManage?: boolean; contract?: unknown }>()
const report = ref<Row | null>(null)
// 图表按需加载 ECharts；精确金额仍看下方预算表。
const EChart = defineAsyncComponent(() => import('./EChart.vue'))
const chart = computed(() => (report.value?.rows?.length ? budgetOption(report.value.rows, Boolean(report.value.configured)) : null))
const perf = computed(() => report.value?.performance as Row | undefined)
const error = ref('')
const aiBudgetBusy = ref(false)
const command = ref<Command | null>(null)
// 材料一行下面按变更原因列出各部分；预算按材料整体控制，所以子行没有预算和余量。
const tableRows = computed(() => (report.value?.rows || []).flatMap((row: Row) => (row.key === 'materials' && report.value?.materials_split ? [row, ...report.value.materials_split.rows.map((part: Row) => ({ ...part, part: true }))] : [row])))
async function classify() {
  try { command.value = await costReasonCommand(props.projectId) } catch (e) { error.value = message(e) }
}
let generation = 0
async function load() {
  const current = ++generation
  error.value = ''
  try {
    const value = await read(`/business/projects/${props.projectId}/cost-analysis/`)
    if (current === generation) report.value = value
  } catch (e) {
    if (current === generation) error.value = message(e)
  }
}
watch(() => [props.projectId, props.revision], load, { immediate: true })
const figure = (value: unknown) => value == null || value === '' || !Number.isFinite(Number(value)) ? null : Number(value)
// 合同—预算—实际—预计完工—毛利放在同一行，不再分到两个子页签。金额均为含税经营口径。
const metrics = computed(() => {
  const data = report.value
  if (!data) return []
  const contract = figure(props.contract), actual = figure(data.actual_total), forecast = figure(data.forecast_total), budget = figure(data.budget_total)
  const signed = props.contract !== undefined
  const margin = (cost: number | null, missing: string) => {
    if (!contract || contract <= 0) return { value: '未签合同金额', risk: false }
    if (cost == null) return { value: missing, risk: false }
    const value = contract - cost
    return { value: `${money(value.toFixed(2), { currency: true })}（${((value / contract) * 100).toFixed(1)}%）`, risk: value < 0 }
  }
  return [
    ...(signed ? [{ key: 'contract', label: '合同金额', value: money(props.contract, { currency: true, placeholder: '未设置' }), risk: false }] : []),
    { key: 'budget', label: '预算合计', value: money(data.budget_total, { currency: true, placeholder: '未设置' }), risk: false },
    { key: 'actual', label: '实际成本', value: money(data.actual_total, { currency: true }), risk: budget != null && actual != null && actual > budget },
    { key: 'occupied', label: '实际＋在途', value: money(data.occupied_total, { currency: true }), risk: Boolean(data.over_budget) },
    { key: 'forecast', label: '预计完工成本', value: money(data.forecast_total, { currency: true, placeholder: '未估算' }), risk: budget != null && forecast != null && forecast > budget },
    ...(signed ? [
      { key: 'margin', label: '毛利（按实际）', ...margin(actual, '—') },
      { key: 'forecast_margin', label: '预计毛利（按完工估算）', ...margin(forecast, '未估算') },
    ] : []),
  ]
})
function edit() {
  if (!report.value) return
  const version = report.value.budget_revision
  command.value = {
    title: '设置项目预算', path: `/business/projects/${props.projectId}/budget/`,
    fields: [
      { key: 'materials', label: '材料预算（元）', initial: '0.00' },
      { key: 'labor', label: '人工预算（元）', initial: '0.00' },
      { key: 'expenses', label: '费用预算（元）', initial: '0.00' },
      // 首次设置是建立基线，说明选填；调整已有预算仍须写明原因。
      report.value.configured
        ? { key: 'reason', label: '调整原因', type: 'textarea' }
        : { key: 'reason', label: '说明', type: 'textarea', optional: true, placeholder: '选填' },
    ],
    initial: Object.fromEntries(report.value.rows.map((row: Row) => [row.key, row.budget ?? '0.00'])),
    notice: { type: 'info', text: '预算为 CNY 含税经营口径。0 表示零额度；保存后启用预算检查，所有修改保留审计。' },
    prepare: data => ({ ...data, expected_revision: version }),
  }
}
async function suggestBudget() {
  if (!report.value || aiBudgetBusy.value) return
  aiBudgetBusy.value = true
  error.value = ''
  try {
    const data = await write(`/business/projects/${props.projectId}/budget-suggestion/`, { use_ai: true }, requestKey())
    const version = report.value.budget_revision
    const sug = data.suggested || {}
    const benchText = Array.isArray(data.benchmarks) && data.benchmarks.length
      ? `对标项目：${data.benchmarks.slice(0, 3).map((b: Row) => `${b.code}（总成本 ¥${money(b.total_cost)}）`).join('、')}。`
      : ''
    const warnText = Array.isArray(data.warnings) && data.warnings.length ? ` 风险提示：${data.warnings.join('；')}` : ''
    command.value = {
      title: 'AI 历史对标预算草案',
      path: `/business/projects/${props.projectId}/budget/`,
      fields: [
        { key: 'materials', label: '材料预算（元）', initial: sug.materials ?? '0.00' },
        { key: 'labor', label: '人工预算（元）', initial: sug.labor ?? '0.00' },
        { key: 'expenses', label: '费用预算（元）', initial: sug.expenses ?? '0.00' },
        report.value.configured
          ? { key: 'reason', label: '调整原因', type: 'textarea' }
          : { key: 'reason', label: '说明', type: 'textarea', optional: true },
      ],
      initial: {
        materials: sug.materials ?? '0.00',
        labor: sug.labor ?? '0.00',
        expenses: sug.expenses ?? '0.00',
        reason: data.rationale || 'AI 历史对标预算基线',
      },
      notice: {
        type: data.warnings?.length ? 'warning' : 'info',
        text: `${data.rationale || ''} ${benchText}${warnText} 核对或修改后点击提交即正式保存预算。`.trim(),
      },
      prepare: form => ({ ...form, expected_revision: version }),
    }
  } catch (e) {
    error.value = message(e)
  } finally {
    aiBudgetBusy.value = false
  }
}
function estimate() {
  if (!report.value) return
  const version = report.value.forecast_revision
  command.value = { title: '更新完工估算', path: `/business/projects/${props.projectId}/forecast/`, fields: [
    { key: 'remaining_materials', label: '预计剩余材料成本（元）', hint: '包含未来领用共享库存和未下单材料；排除已计入实际成本、在途采购的部分。' }, { key: 'remaining_labor', label: '预计剩余人工成本（元）' }, { key: 'remaining_expenses', label: '预计剩余费用（元）' }, { key: 'reason', label: '估算依据', type: 'textarea', optional: true },
  ], initial: { remaining_materials: report.value.remaining_materials ?? '', remaining_labor: report.value.remaining_labor ?? '0.00', remaining_expenses: report.value.remaining_expenses ?? '0.00' }, notice: { type: 'info', text: '估算不生成成本或付款流水。预测包含实际、在途及剩余材料、人工和费用。材料估算需扣除已计入实际和在途部分，避免重复。' }, prepare: data => ({ ...data, expected_revision: version }) }
}
</script>
<template>
  <section class="panel" aria-label="项目预算与成本管控">
    <header class="panel-heading">
      <h2>预算与成本管控</h2>
      <div class="toolbar"><el-button @click="showSources = true">追溯成本明细</el-button><el-button @click="load">刷新</el-button><template v-if="manager() && canManage !== false && ['active', 'delivering', 'warranty'].includes(status)"><el-button type="primary" plain :loading="aiBudgetBusy" :disabled="!report || Boolean(error)" @click="suggestBudget">AI 预算草案</el-button><el-button :disabled="!report || Boolean(error)" @click="edit">设置预算</el-button></template></div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <template v-if="report">
      <dl class="cost-metrics" aria-label="项目成本指标">
        <div v-for="item in metrics" :key="item.key" :class="{ 'metric-risk': item.risk }"><dt>{{ item.label }}</dt><dd>{{ item.value }}</dd></div>
      </dl>
      <el-alert v-if="!report.configured" title="尚未设置预算，当前仅展示成本，不拦截采购审批。" type="info" :closable="false" />
      <el-alert v-else-if="report.over_budget" :title="report.warnings.join('；')" type="warning" :closable="false" show-icon role="alert" />
      <EChart v-if="chart" :option="chart" :label="report.configured ? '各类别预算与实际＋在途成本对比，红色为超出预算' : '各类别实际与在途成本'" :height="80 + report.rows.length * 46" class="budget-chart" />
      <BusinessTable label="项目预算" :data="tableRows" style="width:100%">
        <el-table-column label="类别" min-width="140"><template #default="{row}"><span :class="{ 'cost-part': row.part }">{{ row.label }}</span></template></el-table-column>
        <el-table-column label="预算（元）" min-width="135" align="right"><template #default="{row}">{{ row.part ? '' : amount(row.budget) }}</template></el-table-column>
        <el-table-column prop="actual" :formatter="(row: Row) => amount(row.actual)" label="实际成本" min-width="135" align="right" />
        <el-table-column prop="committed" :formatter="(row: Row) => amount(row.committed)" label="已承诺（在途）" min-width="145" align="right" />
        <el-table-column prop="occupied" :formatter="(row: Row) => amount(row.occupied)" label="实际＋在途" min-width="140" align="right" />
        <el-table-column label="预算余量" min-width="135" align="right"><template #default="{row}"><span :class="{ 'budget-overrun': Number(row.remaining) < 0 }">{{ row.part ? '' : amount(row.remaining) }}</span></template></el-table-column>
      </BusinessTable>
      <div v-if="report.materials_split" class="cost-split-note muted" data-testid="cost-split-note"><span>材料按采购单的「变更原因」拆分，各项相加等于材料。同一物料几类都买过时，按各类到货数量分摊；公司库存领用算采购物料。「生产丢失/损坏」只含重新采购的，从仓库直接补领的不在内。「生产辅料分摊」是按月照各项目用料比例分到的辅料。<template v-if="report.materials_split.unmarked">有 {{ report.materials_split.unmarked }} 行采购没有选变更原因，暂算采购物料。</template></span><el-button v-if="report.materials_split.suggested" size="small" type="primary" plain @click="classify">确认 {{ report.materials_split.suggested }} 行疑似变更采购</el-button></div>
      <div class="budget-totals"><span>预算合计 <strong>{{ amount(report.budget_total) }}</strong></span><span>实际＋在途合计 <strong>{{ money(report.occupied_total, { currency: true }) }}</strong></span><span>累计采购净额 <strong>{{ money(report.purchase_net, { currency: true }) }}</strong></span><span v-if="report.delivery_total != null">交付实绩成本 <strong>{{ money(report.delivery_total, { currency: true }) }}</strong></span><span v-if="report.service_total != null">质保 / 售后成本 <strong :class="{ 'budget-overrun': Number(report.service_total) > 0 }">{{ money(report.service_total, { currency: true }) }}</strong></span></div>
      <p class="muted budget-basis">已承诺仅含已批准未收货采购；实际材料含退货价差。人工、费用仅计已有实际记录，未付款费用不重复计入承诺。累计采购净额另与材料预算比较，收货不会释放采购额度；以上不代表完工成本预测。</p>
      <div v-if="report.quote_estimate" class="budget-totals" data-testid="quote-estimate"><span>报价测算 <strong>{{ money(report.quote_estimate.total, { currency: true }) }}</strong></span><span v-for="row in report.quote_estimate.rows" :key="row.key">{{ row.label }} 测算 {{ money(row.estimate) }} / 实际 {{ money(row.actual) }}</span><span v-if="report.quote_estimate.margin != null">测算毛利率 <strong>{{ report.quote_estimate.margin }}%</strong></span></div>
      <div class="budget-totals"><span>预计剩余材料 {{ money(report.remaining_materials, { placeholder: '未估算' }) }}</span><span>预计剩余人工 {{ money(report.remaining_labor, { placeholder: '未估算' }) }}</span><span>预计剩余费用 {{ money(report.remaining_expenses, { placeholder: '未估算' }) }}</span><strong :class="{ 'budget-overrun': report.configured && report.forecast_total != null && Number(report.forecast_total) > Number(report.budget_total) }">预计完工成本 {{ money(report.forecast_total, { placeholder: '未完整估算' }) }}</strong><el-button v-if="manager() && canManage !== false && ['active', 'delivering', 'warranty'].includes(status)" @click="estimate" :disabled="Boolean(error)">更新完工估算</el-button></div>
      <UnitBudgetPanel :project-id="projectId" :revision="revision" :can-edit="manager() && canManage !== false && ['active', 'delivering', 'warranty'].includes(status)" />
      <ProjectVariancePanel :project-id="projectId" :revision="revision" />
      <section v-if="perf" class="performance" aria-label="进度与成本表现" data-testid="project-performance">
        <h3>进度与成本表现</h3>
        <dl class="cost-metrics">
          <div><dt>完成进度（按阶段加权）</dt><dd>{{ perf.completion == null ? '尚无里程碑任务' : `${perf.completion}%` }}</dd></div>
          <div><dt>挣值（预算 × 进度）</dt><dd>{{ money(perf.earned_value, { currency: true, placeholder: '—' }) }}</dd></div>
          <div :class="{ 'metric-risk': perf.cpi != null && Number(perf.cpi) < 0.9 }"><dt>成本绩效 CPI</dt><dd>{{ perf.cpi ?? '—' }}</dd></div>
          <div><dt>按当前效率完工成本</dt><dd>{{ money(perf.eac_by_efficiency, { currency: true, placeholder: '—' }) }}</dd></div>
          <div v-if="contract !== undefined" :class="{ 'metric-risk': perf.projected_margin != null && Number(perf.projected_margin) < 0 }"><dt>预计毛利（{{ perf.margin_basis === 'manual' ? '按完工估算' : '按效率推算' }}）</dt><dd>{{ money(perf.projected_margin, { currency: true, placeholder: '—' }) }}</dd></div>
        </dl>
        <p class="muted stage-line"><span v-for="stage in perf.stages.filter((row: Row) => row.total)" :key="stage.key">{{ stage.label }} {{ stage.done }}/{{ stage.total }}（权重 {{ stage.weight }}）</span></p>
        <el-alert v-if="perf.warnings.length" :title="perf.warnings.join('；')" type="warning" :closable="false" show-icon role="alert" />
        <p class="muted budget-basis">进度按设计 15、采购 30、装配 25、调试 15、发运 5、现场 10 的权重，用各阶段已完成任务占比加权；没有任务的阶段不计。CPI = 挣值 ÷ 实际成本，低于 0.9 表示花钱快于进度。</p>
      </section>
      <p class="muted">完工估算包含实际、在途及剩余材料、人工和费用，不记入实际成本。估算人：{{ report.forecast_by || '—' }} · 更新于 {{ report.forecast_at ? new Date(report.forecast_at).toLocaleString() : '—' }}。{{ report.forecast_stale ? '估算待复核：项目已变更、尚未估算或超过30天。' : '' }}</p>
    </template>
    <ActionDialog :command="command" @close="command = null" @saved="load" />
    <el-dialog v-model="showSources" title="成本来源与主要贡献" width="min(960px, 94vw)" destroy-on-close><CostSources v-if="showSources" :project-id="projectId" /></el-dialog>
  </section>
</template>
<style scoped>
/* 换行后每行仍铺满；单元格的右、下边线用负外边距压进外框，不会出现双线或空格。 */
.cost-metrics { display: flex; flex-wrap: wrap; margin: 0 0 14px; border: 1px solid var(--surface-border); border-radius: 8px; overflow: hidden; }
.cost-metrics > div { flex: 1 1 130px; padding: 10px 14px; min-width: 0; border-right: 1px solid var(--surface-border); border-bottom: 1px solid var(--surface-border); margin: 0 -1px -1px 0; }
.cost-metrics dt { color: var(--mute); font-size: 12px; }
.cost-metrics dd { margin: 4px 0 0; font-size: 16px; font-weight: 600; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.metric-risk dd { color: var(--risk); }
.budget-chart { margin: 4px 0 14px; }
.budget-totals { display: flex; flex-wrap: wrap; gap: 16px 28px; margin-top: 20px; font-size: 13px; }
.budget-totals strong { margin-left: 8px; font-variant-numeric: tabular-nums; }
.cost-part { padding-left: 1.2em; color: var(--mute); }
.cost-split-note { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; margin-top: 10px; font-size: 12px; line-height: 1.8; }
.budget-basis { font-size: 12px; line-height: 1.8; margin-bottom: 0; }
.budget-overrun { color: var(--risk); font-weight: 600; }
.performance { margin-top: 20px; }
.performance h3 { margin: 0 0 10px; font-size: 15px; }
.stage-line { display: flex; flex-wrap: wrap; gap: 4px 16px; font-size: 12px; }
</style>
