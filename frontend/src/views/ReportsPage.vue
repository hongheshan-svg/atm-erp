<script setup lang="ts">
import { projectTypes } from '../resource-ui'
import BusinessTable from '../components/BusinessTable.vue'
import { onMounted, ref, watch } from 'vue'
import { useNarrow } from '../utils/media'
import { read } from '../api'
import { message } from '../utils/request'
import { money } from '../utils/money'
import { resourceFilters } from '../resource-ui'
import type { Row } from '../types'
import ListPagination from '../components/ListPagination.vue'
import TransferTools from '../components/TransferTools.vue'
import { pageSize } from '../pagination'
import ReportAttention from '../components/ReportAttention.vue'
import StatusBadge from '../components/StatusBadge.vue'
import ReportCharts from '../components/ReportCharts.vue'
import CashflowForecastPanel from '../components/CashflowForecastPanel.vue'
import WeeklyReport from '../components/WeeklyReport.vue'
import { can, reports } from '../session'

function healthLink(action: string) {
  if (action === 'projects' || action === 'purchases') return '/' + action
  if (!can(['admin', 'finance'])) return ''
  if (action === 'payroll') return '/hr?section=payroll'
  return '/finance?section=' + action
}

const data = ref<Row | null>(null)
// 逾期账龄是全公司口径，与项目筛选无关：只在进入页面和点「刷新」时取，筛选不重复计算。
const aging = ref<Row | null>(null)
const loading = ref(false)
const error = ref('')
const search = ref('')
const status = ref('')
const risk = ref('')
let applied = { search: '', status: '', risk: '' }
const exportFilters = ref(applied)
let generation = 0
// 窄屏（≤600px）：明细只留「项目、状态」两列，关键金额并入项目名下方摘要；口径说明收起。
const narrow = useNarrow()
const basisText = '人民币含税经营口径；全部指标按当前筛选项目累计，不是期间收入或会计利润。合同额不等于已收款，未完成项目的实际成本不代表完工成本。已承诺采购仅含未收货采购，人工和费用使用实际记录，采购净额超材料预算同样计入超预算项目。取消项目不计合同额，但其待退款仍保留，退款与正向待收待付分别展示。'
const riskLabel: Record<string, string> = { red: '高风险', yellow: '关注', green: '正常' }
function attention(row: Row) { return row.over_budget ? '超预算' : row.overdue ? '逾期' : row.unbudgeted ? '未设预算' : '' }
const metrics: { key: string; label: string; note: string; overdue?: string }[] = [
  { key: 'contract_amount', label: '已签约合同额', note: '筛选项目累计合同金额，不含已取消项目' },
  { key: 'actual_cost', label: '实际成本', note: '材料、人工、费用及退货价差' },
  { key: 'receivable', label: '待收款', note: '应收余额，不含待退客户款', overdue: 'overdue_receivable' },
  { key: 'payable', label: '待付款', note: '采购与费用余额，不含待收退款', overdue: 'overdue_payable' },
]
// 两项逾期金额已经在待收款、待付款主卡的说明里，这里不再重复一遍。
const watchAmounts: { key: string; label: string }[] = [
  { key: 'committed_cost', label: '已承诺采购' },
  { key: 'refund_out', label: '待退客户款' },
  { key: 'refund_in', label: '待收退款' },
]
async function load(page = 1) {
  const current = ++generation
  loading.value = true
  error.value = ''
  data.value = null
  try {
    const result = await read('/business/reports/', { ...applied, page, page_size: pageSize.value })
    if (current === generation) data.value = result
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}
async function loadAging() {
  try { aging.value = (await read('/business/reports/', { view: 'aging', page_size: 1 })).summary ?? null }
  catch { aging.value = null }
}
function refresh() { void load(data.value?.page || 1); void loadAging() }
function focusRisk(value: string) { risk.value = value; filter() }
function filter() {
  applied = { search: search.value, status: status.value, risk: risk.value }
  exportFilters.value = applied
  void load()
}
onMounted(() => { void load(); void loadAging() })
watch(pageSize, () => load())
</script>
<template>
  <header class="page-heading">
    <div><p class="eyebrow">经营全景 / 项目累计</p><h1>经营报表</h1><p class="muted">从合同、成本和收付款看经营进度，定位需要跟进的项目。</p></div>
    <div class="toolbar"><WeeklyReport v-if="reports()" scope="business" /><TransferTools resource="reports" path="/business/reports/" export-path="/business/reports/" :params="exportFilters" /><el-button :loading="loading" @click="refresh">刷新</el-button></div>
  </header>
  <section class="panel report-filters">
    <form @submit.prevent="filter">
      <label>项目<input v-model="search" aria-label="搜索项目" placeholder="项目名称或编号" maxlength="150" /></label>
      <label>项目状态<select v-model="status" aria-label="项目状态"><option value="">全部状态</option><option v-for="(label, key) in resourceFilters.projects!.options" :key="key" :value="key">{{ label }}</option></select></label>
      <label>关注事项<select v-model="risk" aria-label="关注事项"><option value="">全部项目</option><option value="over_budget">超预算</option><option value="overdue">交付逾期</option><option value="unbudgeted">未设置预算</option></select></label>
      <el-button type="primary" native-type="submit" :loading="loading">查询</el-button>
    </form>
  </section>
  <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
  <p v-if="loading" role="status">正在汇总经营数据…</p>
  <template v-if="data">
    <section v-if="data.company?.health" class="panel report-health" aria-label="数据健康检查">
      <h2>数据健康检查 · 全公司</h2>
      <p>银行流水截至 {{ data.company.health.last_bank_date || '暂无记录' }} · 启用账户 {{ data.company.health.accounts }} 个 ·
        银行推算余额 <strong>{{ data.company.health.complete ? money(data.company.health.balance, { currency: true }) : '待核实' }}</strong>
      </p>
      <details v-if="data.company.health.issues.length" open>
        <summary>有 {{ data.company.health.issues.length }} 项需核对，毛利和现金流仅供参考</summary>
        <ul><li v-for="item in data.company.health.issues" :key="item.key">
          <component :is="healthLink(item.action) ? 'router-link' : 'span'" :to="healthLink(item.action)">
            {{ item.label }} · {{ item.count }}<template v-if="item.amount != null">（{{ money(item.amount, { currency: true }) }}）</template>
          </component>
        </li></ul>
      </details>
      <small v-else>当前规则未发现异常，仍需核对银行对账单。</small>
    </section>
    <section v-if="data.company" class="panel cockpit-strip" aria-label="公司经营驾驶舱">
      <header class="panel-heading"><h2>公司级经营驾驶舱</h2><small class="muted">全公司汇总（独立于下方项目筛选）</small></header>
      <div class="cockpit-kpis">
        <div class="cockpit-kpi"><span>在手订单积压</span><strong>{{ money(data.company.backlog_amount, { currency: true }) }}</strong><small>{{ data.company.backlog_count }} 个在执行/交付项目</small></div>
        <div class="cockpit-kpi"><span>商机报价池</span><strong>{{ money(data.company.quoted_pipeline_amount, { currency: true }) }}</strong><small>{{ data.company.quoted_pipeline_count }} 张已报价待签约</small></div>
        <div class="cockpit-kpi"><span>库存总占用</span><strong>{{ money(data.company.stock_total_value, { currency: true }) }}</strong><small :class="{ 'report-risk': Number(data.company.stale_stock_value) > 0 }">90天未动呆滞 {{ money(data.company.stale_stock_value, { currency: true }) }}</small></div>
        <div class="cockpit-kpi"><span>当年人工与公司费用</span><strong>{{ money(Number(data.company.ytd_payroll_employer_cost) + Number(data.company.ytd_company_expense) - Number(data.company.ytd_company_tax_social || 0), { currency: true }) }}</strong><small>人工全口径 {{ money(data.company.ytd_payroll_employer_cost) }} · 运营费用 {{ money(Number(data.company.ytd_company_expense) - Number(data.company.ytd_company_tax_social || 0)) }}<template v-if="Number(data.company.ytd_company_tax_social || 0)"> · 税费社保 {{ money(data.company.ytd_company_tax_social) }} 另列（与工资社保可能重复，未相加）</template></small></div>
      </div>
      <details v-if="data.company.monthly_trend?.length" class="cockpit-trend">
        <summary>近 6 个月签单与现金收支趋势</summary>
        <p class="muted">左侧按 ERP 已登记收付款、实发工资和公司费用统计（不含承兑）；右侧对照当月导入银行流水的实际净流与待认领余额，存在大额待认领时请以银行流水为准。</p>
        <BusinessTable label="近6个月趋势" :data="data.company.monthly_trend" size="small" stripe>
          <el-table-column prop="month" label="月份" width="90" />
          <el-table-column label="新签合同" align="right" min-width="158"><template #default="{ row }">{{ money(row.signed) }}<small v-if="Number(row.cancelled_signed)" class="record-secondary">其中已取消 {{ money(row.cancelled_signed) }} · 有效 {{ money(row.effective_signed) }}</small></template></el-table-column>
          <el-table-column label="客户回款" align="right"><template #default="{ row }">{{ money(row.receipts) }}</template></el-table-column>
          <el-table-column label="采购/项目支出" align="right"><template #default="{ row }">{{ money(row.payments) }}</template></el-table-column>
          <el-table-column label="实发工资" align="right"><template #default="{ row }">{{ money(row.payroll_net) }}</template></el-table-column>
          <el-table-column label="公司运营费用" align="right"><template #default="{ row }">{{ money(row.company_expenses) }}</template></el-table-column>
          <el-table-column label="已登记净流" align="right"><template #default="{ row }"><strong :class="{ 'report-risk': Number(row.net_cashflow) < 0 }">{{ money(row.net_cashflow) }}</strong></template></el-table-column>
          <el-table-column v-if="data.company.monthly_trend.some((item: Row) => item.bank_net != null)" label="银行实际净流" align="right" min-width="150"><template #default="{ row }"><strong :class="{ 'report-risk': Number(row.bank_net) < 0 }">{{ money(row.bank_net) }}</strong><small v-if="Number(row.bank_inflow) || Number(row.bank_outflow)" class="report-cost-note">收 {{ money(row.bank_inflow) }} / 支 {{ money(row.bank_outflow) }}</small></template></el-table-column>
          <el-table-column v-if="data.company.monthly_trend.some((item: Row) => item.bank_unmatched != null)" label="银行待认领" align="right"><template #default="{ row }"><span :class="{ 'report-warning': Number(row.bank_unmatched) > 0 }">{{ money(row.bank_unmatched) }}</span></template></el-table-column>
        </BusinessTable>
      </details>
    </section>
    <div class="report-metrics">
      <section v-for="metric in metrics" :key="metric.key" class="panel report-metric" :aria-label="metric.label"><span>{{ metric.label }}</span><strong>{{ money(data.summary[metric.key], { currency: true }) }}</strong><small>{{ metric.note }}<template v-if="metric.overdue">；其中逾期 <span class="report-risk">{{ money(data.summary[metric.overdue]) }}</span></template><template v-if="metric.key === 'actual_cost' && Number(data.summary.internal_actual_cost || 0) > 0">；合同项目 {{ money(data.summary.contract_actual_cost) }} · 内部/无合同投入 {{ money(data.summary.internal_actual_cost) }}</template></small></section>
    </div>
    <section class="panel report-watch" aria-label="经营关注">
      <span>项目 <strong>{{ data.summary.projects }}</strong></span><span>执行 / 交付 / 质保 <strong>{{ data.summary.active_projects }}</strong></span>
      <span v-if="data.summary.gross_profit != null">筛选毛利 <strong>{{ money(data.summary.gross_profit, { currency: true }) }}</strong><template v-if="data.summary.gross_margin_pct != null">（{{ data.summary.gross_margin_pct }}%）</template><template v-if="Number(data.summary.internal_actual_cost || 0) > 0"> · 仅计合同项目</template></span>
      <el-button text @click="focusRisk('over_budget')">超预算 {{ data.summary.over_budget }}</el-button><el-button text @click="focusRisk('overdue')">交付逾期 {{ data.summary.overdue }}</el-button><el-button text @click="focusRisk('unbudgeted')">未设置预算 {{ data.summary.unbudgeted }}</el-button>
      <span v-for="amount in watchAmounts" :key="amount.key">{{ amount.label }} <strong>{{ money(data.summary[amount.key], { currency: true }) }}</strong></span>
    </section>
    <ReportCharts :data="data" :aging="aging" />
    <section class="panel" aria-label="项目经营明细">
      <header class="panel-heading"><h2>项目经营明细 <span class="record-count">{{ data.count }}</span></h2><small class="muted">更新于 {{ new Date(data.generated_at).toLocaleString('zh-CN') }}</small></header>
      <BusinessTable label="项目经营明细" :row-offset="(data.page - 1) * pageSize" :numbered="!narrow" :max-height="pageSize > 20 ? 560 : undefined" :data="data.results" stripe empty-text="没有符合筛选条件的项目">
        <el-table-column label="项目" :min-width="narrow ? 150 : 190" :fixed="!narrow"><template #default="{ row }"><span v-if="row.risk_level" class="risk-dot" :class="`risk-${row.risk_level}`" :title="riskLabel[row.risk_level] || ''" /><component :is="row.can_open === false ? 'span' : 'router-link'" :to="`/projects/${row.id}`">{{ row.name }}</component><small class="report-code">{{ [row.code, projectTypes[row.project_type], row.manager].filter(Boolean).join(' · ') }}</small><small v-if="row.labor_incomplete" class="report-warning">人工成本未齐，毛利仅供参考</small><small v-if="narrow" class="report-mobile-summary"><template v-if="!row.project_type || row.project_type === 'sales'">合同 {{ money(row.contract_amount) }} · </template>成本 {{ money(row.actual_cost) }}<br>待收 {{ money(row.receivable) }} · 待付 {{ money(row.payable) }}<template v-if="attention(row)"> · <span class="report-warning">{{ attention(row) }}</span></template></small></template></el-table-column>
        <el-table-column label="状态" :min-width="narrow ? 84 : 100"><template #default="{ row }"><StatusBadge :value="row.status" /></template></el-table-column>
        <el-table-column v-if="!narrow" label="合同额" min-width="145" align="right"><template #default="{ row }">{{ row.project_type && !['sales', 'trade'].includes(row.project_type) ? '—' : money(row.contract_amount) }}<small v-if="row.gross_profit != null && (!row.project_type || ['sales', 'trade'].includes(row.project_type))" class="report-cost-note" :class="{ 'report-risk': Number(row.gross_profit) < 0 }">毛利 {{ money(row.gross_profit) }}<template v-if="row.gross_margin_pct != null">（{{ row.gross_margin_pct }}%）</template><template v-if="row.projected_margin_pct != null"> · 预 {{ row.projected_margin_pct }}%</template></small></template></el-table-column>
        <el-table-column v-if="!narrow" label="实际成本 / 预算" min-width="190" align="right"><template #default="{ row }"><component :is="row.can_open === false ? 'span' : 'router-link'" :to="{ path: `/projects/${row.id}`, query: { tab: 'cost', section: 'actual' } }">{{ money(row.actual_cost) }}</component><small class="report-cost-note">{{ row.budget === null ? '未设置预算' : `预算 ${money(row.budget)}` }}{{ row.estimated_cost == null ? '' : ` · 报价测算 ${money(row.estimated_cost)}` }} · 在途 <component :is="row.can_open === false ? 'span' : 'router-link'" :to="{ path: `/projects/${row.id}`, query: { tab: 'purchases' } }">{{ money(row.committed_cost) }}</component></small></template></el-table-column>
        <el-table-column v-if="!narrow" label="待收 / 待付" min-width="165" align="right"><template #default="{ row }"><component :is="row.can_open === false ? 'span' : 'router-link'" :to="{ path: `/projects/${row.id}`, query: { tab: 'finance', section: 'entries' } }">{{ money(row.receivable) }} / {{ money(row.payable) }}</component></template></el-table-column>
        <el-table-column v-if="!narrow" label="关注" width="85"><template #default="{ row }">{{ attention(row) || '—' }}</template></el-table-column>
        <el-table-column type="expand" width="42"><template #default="{ row }"><div class="report-detail"><p v-if="row.labor_incomplete" class="report-warning">人工成本未齐，毛利仅供参考。已登记 {{ row.hours }} 小时，其中零费率 {{ row.unpriced_hours }} 小时。请核对工时和生效费率。</p><p>实际＋在途：{{ money(row.occupied_cost) }} · 完工预计成本：{{ money(row.forecast_cost) }} · 交付成本 {{ money(row.delivery_cost) }} / 质保售后成本 {{ money(row.service_cost) }}</p><span v-if="row.overdue" class="report-warning">交付逾期 · {{ row.due_date }}</span><span v-for="warning in row.warnings" :key="warning" class="report-warning">{{ warning }}</span><span v-if="!row.labor_incomplete && !row.overdue && !row.over_budget">{{ row.unbudgeted ? '尚未设置项目预算' : '当前无预算或交期预警' }}</span></div></template></el-table-column>
      </BusinessTable>
      <ListPagination :page="data.page" :total="data.count" @change="load" />
      <!-- 五行口径说明默认收起：标题直接写出最关键的一句，需要时再展开看全文。 -->
      <details class="report-basis-details"><summary>口径说明{{ narrow ? '' : '：人民币含税经营口径，按筛选项目累计，不是期间收入或会计利润' }}</summary><p class="muted report-basis">{{ basisText }}</p></details>
    </section>
  </template>
  <ReportAttention />
  <CashflowForecastPanel v-if="data?.company" :compact="true" />
</template>
<style scoped>
.report-health { margin-bottom: 14px; }
.report-health summary { color: #935112; cursor: pointer; }
.report-health ul { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 300px), 1fr)); gap: 8px 20px; padding-left: 20px; }
.report-detail { padding: 12px 24px; line-height: 1.8; }
.report-filters { padding: 14px 18px; margin-bottom: 12px; }
.report-filters form { display: flex; flex-wrap: wrap; gap: 12px 16px; align-items: end; }
.report-filters label { display: grid; flex: 0 1 200px; gap: 6px; min-width: 150px; color: var(--muted); font-size: 13px; }
.report-filters label:first-child { flex: 1 1 240px; max-width: 340px; }
.report-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin: 12px 0; padding: 12px; background: white; border: 1px solid var(--surface-border); border-radius: 8px; }
.report-metric { display: grid; gap: 6px; margin: 0; padding: 14px 16px; }
.report-metric strong { color: var(--brand); font-size: 27px; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.report-metric small, .report-code, .report-cost-note { color: var(--ink-6); font-size: 12px; }
.report-metric small { line-height: 1.6; }
.report-watch { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 18px; font-size: 12px; color: var(--muted); }
.report-watch strong { color: var(--brand-ink); margin-left: 4px; font-variant-numeric: tabular-nums; }
.report-watch :deep(.el-button) { font-size: 12px; height: auto; padding: 2px 4px; }
.report-risk { color: var(--risk); }
.report-basis { margin: 6px 0 0; font-size: 12px; line-height: 1.7; }
.report-basis-details { margin-top: 12px; font-size: 12px; }
.report-basis-details > summary { cursor: pointer; color: var(--ink-4); }
.report-code, .report-warning, .report-cost-note { display: block; margin-top: 5px; }
.report-cost-note { font-weight: 400; }
.report-warning { color: var(--warn); }
.cockpit-strip { display: flex; flex-direction: column; gap: 12px; margin-bottom: 12px; }
.cockpit-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
.cockpit-kpi { display: flex; flex-direction: column; gap: 4px; padding: 12px 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); }
.cockpit-kpi span, .cockpit-kpi small { font-size: 12px; color: var(--ink-4); }
.cockpit-kpi strong { font-size: 20px; font-variant-numeric: tabular-nums; color: var(--brand-ink); }
.cockpit-trend > summary { cursor: pointer; font-size: 13px; color: var(--brand-ink); padding: 4px 0; }
.risk-dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; vertical-align: middle; }
.risk-red { background: var(--risk); }
.risk-yellow { background: var(--warn); }
.risk-green { background: var(--ok); }
@media (max-width: 1000px) { .report-metrics, .cockpit-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 560px) { .report-filters label { min-width: 0; width: 100%; } .report-metric { padding: 16px; } .report-metric strong { font-size: 21px; } }
/* 手机端（≤600px）：筛选每项独占一行、汇总金额不折行、明细摘要与口径说明收起。 */
@media (max-width: 600px) {
  /* 筛选：项目搜索与查询按钮各占一行，两个下拉并排，少占首屏高度。 */
  .report-filters { padding: 12px 16px; }
  .report-filters form { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 12px; align-items: end; }
  .report-filters label { flex: none; min-width: 0; width: auto; gap: 6px; }
  .report-filters label:first-child, .report-filters .el-button { grid-column: 1 / -1; }
  .report-filters input, .report-filters select { min-height: 40px; box-sizing: border-box; width: 100%; min-width: 0; }
  .report-filters .el-button { width: 100%; min-height: 40px; margin: 0; }
  /* 汇总：两列卡片放不下千万级金额，改单列「名称 … 金额」一行，说明在下。 */
  .report-metrics { grid-template-columns: minmax(0, 1fr); gap: 8px; padding: 8px; }
  .report-metric { grid-template-columns: auto minmax(0, 1fr); align-items: baseline; gap: 2px 12px; padding: 10px 12px; }
  .report-metric strong { font-size: 18px; text-align: right; white-space: nowrap; }
  .report-metric small { grid-column: 1 / -1; }
  .report-mobile-summary { display: block; margin-top: 5px; color: var(--ink-6); font-size: 12px; line-height: 1.6; font-weight: 400; }
  .report-watch { gap: 6px 12px; font-size: 12px; }
  .report-basis-details { margin-top: 12px; font-size: 12px; }
  .report-basis-details > summary { min-height: 40px; display: flex; align-items: center; cursor: pointer; color: var(--brand-ink); }
}
</style>
