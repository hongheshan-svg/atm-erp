<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { EChartsOption } from 'echarts'
import EChart from './EChart.vue'
import { read } from '../api'
import { money } from '../utils/money'
import { message } from '../utils/request'

interface ForecastItem {
  direction: 'in' | 'out'
  kind: string
  kind_label: string
  due_date: string
  title: string
  project: number | null
  project_code: string
  partner_name: string
  amount: string
  pending?: boolean
  path: string
}

interface ForecastWeek {
  index: number
  label: string
  start_date: string
  end_date: string
  confirmed_inflow: string
  pending_inflow: string
  total_inflow: string
  payable_outflow: string
  committed_po_outflow: string
  payroll_outflow: string
  company_expense_outflow: string
  total_outflow: string
  net_cashflow: string
  conservative_net: string
  cumulative_net: string
  cumulative_conservative: string
  items: ForecastItem[]
}

interface ForecastData {
  generated_at: string
  as_of: string
  horizon_days: number
  summary: {
    confirmed_inflow: string
    pending_inflow: string
    total_inflow: string
    payable_outflow: string
    committed_po_outflow: string
    payroll_outflow: string
    company_expense_outflow: string
    total_outflow: string
    net_cashflow: string
    conservative_net: string
    min_cumulative_net: string
    min_cumulative_week: string
  }
  overdue: {
    receivable: string
    payable: string
    refund_in: string
    refund_out: string
    items: ForecastItem[]
  }
  assumptions: {
    payroll_monthly: string
    payroll_source_month: string
    payroll_pay_day: number
    company_expense_monthly: string
    company_expense_months: number
  }
  weeks: ForecastWeek[]
  opening_cash?: { amount: string | null; as_of: string; accounts: { label: string; balance: string; opening_date: string; as_of: string }[]; missing: string[] }
  on_hand_bills?: { total: string; bank: string; commercial: string; count: number; expiring_30d: string; matured: string; in_horizon: string }
}

const props = defineProps<{ revision?: number; compact?: boolean }>()

const horizon = ref<number>(90)
const openingCashInput = ref<string>('')
const openingTouched = ref(false)
const conservativeMode = ref(false)
const includeOverduePayable = ref(true)
const selectedWeekIndex = ref<number | null>(null)

const data = ref<ForecastData | null>(null)
const loading = ref(false)
const error = ref('')
let generation = 0

async function load() {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const res = await read('/business/entries/cashflow-forecast/', { horizon: horizon.value })
    if (current !== generation) return
    data.value = res as ForecastData
    // 首次读取时用「账户期初余额 + 之后流水」推算的余额带入；财务手改或清空后不再覆盖。
    if (!openingTouched.value && data.value.opening_cash?.amount != null) openingCashInput.value = data.value.opening_cash.amount
    if (selectedWeekIndex.value != null && !data.value.weeks.some(w => w.index === selectedWeekIndex.value)) {
      selectedWeekIndex.value = null
    }
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

const openingCash = computed(() => {
  const parsed = Number(openingCashInput.value.replace(/,/g, '').trim())
  return Number.isFinite(parsed) ? parsed : 0
})

const hasOpeningCash = computed(() => openingCashInput.value.trim() !== '')
const openingNote = computed(() => {
  const info = data.value?.opening_cash
  if (!info) return ''
  const missing = info.missing.length ? `；${info.missing.length} 个账户未填期初余额，未计入` : ''
  if (info.amount == null) return info.missing.length ? '在「银行账户」填写期初余额后，可自动带入账面资金' : ''
  return `${openingTouched.value ? '已手动调整；推算余额' : '已按'} ${info.accounts.length} 个账户期初余额与流水推算，截至 ${info.as_of}${missing}`
})
const openingDetail = computed(() => (data.value?.opening_cash?.accounts || []).map(row => `${row.label}：${row.balance}（截至 ${row.as_of}）`).join('\n'))

const overdueOutflowPressure = computed(() => {
  if (!data.value) return 0
  return Number(data.value.overdue.payable || 0) + Number(data.value.overdue.refund_out || 0)
})

const simulatedWeeks = computed(() => {
  if (!data.value) return []
  let running = openingCash.value - (includeOverduePayable.value ? overdueOutflowPressure.value : 0)
  return data.value.weeks.map(w => {
    const inflow = conservativeMode.value ? Number(w.confirmed_inflow) : Number(w.total_inflow)
    const outflow = Number(w.total_outflow)
    const net = inflow - outflow
    running += net
    return {
      ...w,
      sim_inflow: inflow,
      sim_outflow: outflow,
      sim_net: net,
      sim_balance: running,
    }
  })
})

const totalSimInflow = computed(() => simulatedWeeks.value.reduce((s, w) => s + w.sim_inflow, 0))
const totalSimOutflow = computed(() => simulatedWeeks.value.reduce((s, w) => s + w.sim_outflow, 0))
const totalSimNet = computed(() => totalSimInflow.value - totalSimOutflow.value)

const lowestPoint = computed(() => {
  if (!simulatedWeeks.value.length) return { balance: 0, week: '' }
  return simulatedWeeks.value.reduce(
    (min, w) => (w.sim_balance < min.balance ? { balance: w.sim_balance, week: w.label } : min),
    { balance: simulatedWeeks.value[0].sim_balance, week: simulatedWeeks.value[0].label },
  )
})

const selectedWeek = computed(() => {
  if (!simulatedWeeks.value.length) return null
  if (selectedWeekIndex.value != null) {
    return simulatedWeeks.value.find(w => w.index === selectedWeekIndex.value) ?? simulatedWeeks.value[0]
  }
  return simulatedWeeks.value.find(w => w.items.length > 0) ?? simulatedWeeks.value[0]
})

const chartOption = computed<EChartsOption>(() => {
  const rows = simulatedWeeks.value
  return {
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
    },
    legend: { top: 0, textStyle: { fontSize: 12 } },
    grid: { left: 64, right: 24, top: 36, bottom: 48 },
    xAxis: {
      type: 'category',
      data: rows.map(w => `第${w.index}周\n${w.start_date.slice(5)}`),
      axisLabel: { fontSize: 11 },
    },
    yAxis: {
      type: 'value',
      axisLabel: {
        fontSize: 11,
        formatter: (v: number) => (Math.abs(v) >= 10000 ? `${(v / 10000).toFixed(1)}万` : `${v}`),
      },
    },
    series: [
      {
        name: conservativeMode.value ? '确定回款' : '预计流入',
        type: 'bar',
        itemStyle: { color: '#16a34a', borderRadius: [3, 3, 0, 0] },
        data: rows.map(w => Number(w.sim_inflow.toFixed(2))),
      },
      {
        name: '预计流出',
        type: 'bar',
        itemStyle: { color: '#ef4444', borderRadius: [3, 3, 0, 0] },
        data: rows.map(w => Number(w.sim_outflow.toFixed(2))),
      },
      {
        name: openingCash.value > 0 ? '模拟期末结余' : '累计净现金流',
        type: 'line',
        smooth: false,
        symbolSize: 6,
        lineStyle: { width: 2.5, color: '#1d4ed8' },
        itemStyle: { color: '#1d4ed8' },
        data: rows.map(w => Number(w.sim_balance.toFixed(2))),
      },
    ],
  }
})

function onHorizonChange() {
  void load()
}

function selectWeek(row: { index: number }) {
  selectedWeekIndex.value = row.index
}

watch(() => props.revision, () => {
  void load()
})

onMounted(() => {
  void load()
})
onBeforeUnmount(() => {
  generation++
})
</script>

<template>
  <section class="panel cashflow-panel" :class="{ 'cashflow-compact': compact }" aria-labelledby="cashflow-heading">
    <header class="cashflow-head">
      <div>
        <h2 id="cashflow-heading">资金滚动预测（现金流日历）</h2>
        <p class="muted">
          按周预测未来 {{ horizon }} 天回款、采购应付、在途采购、月度工资与固定运营费用，提前识别资金缺口。
        </p>
      </div>
      <div class="cashflow-controls">
        <el-radio-group v-model="horizon" size="small" aria-label="预测周期" @change="onHorizonChange">
          <el-radio-button :value="30">30 天</el-radio-button>
          <el-radio-button :value="60">60 天</el-radio-button>
          <el-radio-button :value="90">90 天</el-radio-button>
        </el-radio-group>
        <el-input
          v-model="openingCashInput"
          size="small"
          clearable
          @input="openingTouched = true"
          @clear="openingTouched = true"
          placeholder="账面可用资金（元，本地测算）"
          aria-label="账面可用资金测算"
          style="width: 210px"
        />
        <el-checkbox v-model="conservativeMode" size="small">保守口径（仅已触发回款）</el-checkbox>
        <el-checkbox v-model="includeOverduePayable" size="small">扣减已逾期应付</el-checkbox>
        <small v-if="openingNote" class="opening-note" :title="openingDetail">{{ openingNote }}</small>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </div>
    </header>

    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <p v-else-if="loading && !data" class="muted" role="status">正在测算未来 {{ horizon }} 天现金流…</p>

    <template v-if="data">
      <div class="cf-kpis">
        <div class="cf-kpi">
          <span>未来 {{ horizon }} 天预计流入</span>
          <strong class="tone-in">{{ money(totalSimInflow, { currency: true }) }}</strong>
          <small>
            已触发确定 {{ money(data.summary.confirmed_inflow) }}
            <template v-if="!conservativeMode"> · 待触发预计 {{ money(data.summary.pending_inflow) }}</template>
          </small>
        </div>
        <div class="cf-kpi">
          <span>未来 {{ horizon }} 天预计流出</span>
          <strong class="tone-out">{{ money(totalSimOutflow, { currency: true }) }}</strong>
          <small>
            应付 {{ money(data.summary.payable_outflow) }} · 在途 {{ money(data.summary.committed_po_outflow) }} · 工资 {{ money(data.summary.payroll_outflow) }} · 固定费 {{ money(data.summary.company_expense_outflow) }}
          </small>
        </div>
        <div class="cf-kpi">
          <span>期间净现金流</span>
          <strong :class="totalSimNet < 0 ? 'tone-out' : 'tone-in'">{{ money(totalSimNet, { currency: true }) }}</strong>
          <small>{{ conservativeMode ? '按保守口径（不含待触发节点）' : '按全口径（含待触发预计回款）' }}</small>
        </div>
        <!-- 没填期初资金时只是累计净现金流，负数不等于资金缺口，不按红色预警显示。 -->
        <div class="cf-kpi" :class="{ 'cf-kpi-alert': hasOpeningCash && lowestPoint.balance < 0 }">
          <span>{{ !hasOpeningCash ? '累计净现金流最低点' : lowestPoint.balance < 0 ? '资金缺口预警（最低点）' : '最低模拟结余' }}</span>
          <strong :class="lowestPoint.balance < 0 ? 'tone-out' : 'tone-in'">{{ money(lowestPoint.balance, { currency: true }) }}</strong>
          <small>{{ !hasOpeningCash ? '填写期初可用资金后判断是否有缺口' : lowestPoint.week ? `出现在 ${lowestPoint.week}` : '无缺口风险' }}</small>
        </div>
      </div>

      <div v-if="Number(data.overdue.receivable) > 0 || Number(data.overdue.payable) > 0" class="cf-overdue">
        <span>
          <strong>逾期积压池（不计入未来回款）：</strong>
          已逾期应收 <strong class="tone-in">{{ money(data.overdue.receivable, { currency: true }) }}</strong>
          · 已逾期应付 <strong class="tone-out">{{ money(data.overdue.payable, { currency: true }) }}</strong>
          <template v-if="includeOverduePayable">（已计入首周即时支出压力）</template>
        </span>
        <router-link to="/finance?section=entries">去应收应付处理 →</router-link>
      </div>

      <div v-if="data.on_hand_bills && Number(data.on_hand_bills.total) > 0" class="cf-bills">
        <span>
          <strong>在手未背书承兑汇票（{{ data.on_hand_bills.count }} 包）：</strong>
          总额 <strong class="tone-in">{{ money(data.on_hand_bills.total, { currency: true }) }}</strong>
          （银承 {{ money(data.on_hand_bills.bank) }} · 商承 {{ money(data.on_hand_bills.commercial) }}，预测期内到期 {{ money(data.on_hand_bills.in_horizon) }} 已计入流入）
          <template v-if="Number(data.on_hand_bills.matured) > 0">
            · <strong class="tone-out">已过到期日未结清 {{ money(data.on_hand_bills.matured, { currency: true }) }}</strong>
          </template>
        </span>
        <router-link to="/finance?section=bills">去承兑汇票台账 →</router-link>
      </div>

      <figure class="cf-chart">
        <figcaption>
          按周资金流入 / 流出与累计结余曲线
          <small>点击下方周次行可查看当周构成明细</small>
        </figcaption>
        <EChart :option="chartOption" label="未来按周资金流入流出与累计结余组合图" :height="260" />
      </figure>

      <div class="cf-grid">
        <div class="cf-weeks">
          <el-table
            :data="simulatedWeeks"
            size="small"
            border
            highlight-current-row
            @row-click="selectWeek"
          >
            <el-table-column prop="label" label="周期" min-width="150" />
            <el-table-column label="预计流入" width="110" align="right">
              <template #default="{ row }">{{ money(row.sim_inflow) }}</template>
            </el-table-column>
            <el-table-column label="应付+在途" width="110" align="right">
              <template #default="{ row }">{{ money(Number(row.payable_outflow) + Number(row.committed_po_outflow)) }}</template>
            </el-table-column>
            <el-table-column label="工资+固定费" width="110" align="right">
              <template #default="{ row }">{{ money(Number(row.payroll_outflow) + Number(row.company_expense_outflow)) }}</template>
            </el-table-column>
            <el-table-column label="周净流" width="110" align="right">
              <template #default="{ row }">
                <span :class="row.sim_net < 0 ? 'tone-out' : 'tone-in'">{{ money(row.sim_net) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="模拟结余" width="115" align="right">
              <template #default="{ row }">
                <strong :class="row.sim_balance < 0 ? 'tone-out' : ''">{{ money(row.sim_balance) }}</strong>
              </template>
            </el-table-column>
          </el-table>
        </div>

        <aside v-if="selectedWeek" class="cf-detail" aria-label="当周现金流明细">
          <header class="cf-detail-head">
            <strong>{{ selectedWeek.label }} 明细</strong>
            <span class="muted">共 {{ selectedWeek.items.length }} 笔</span>
          </header>
          <ul v-if="selectedWeek.items.length" class="cf-item-list">
            <li v-for="(item, idx) in selectedWeek.items" :key="idx" class="cf-item">
              <div class="cf-item-main">
                <el-tag :type="item.direction === 'in' ? 'success' : 'danger'" size="small" effect="plain">
                  {{ item.kind_label }}
                </el-tag>
                <router-link :to="item.path">{{ item.title }}</router-link>
                <small class="muted">{{ [item.project_code, item.partner_name, item.due_date].filter(Boolean).join(' · ') }}</small>
              </div>
              <strong :class="item.direction === 'in' ? 'tone-in' : 'tone-out'">
                {{ item.direction === 'in' ? '+' : '-' }}{{ money(item.amount) }}
              </strong>
            </li>
          </ul>
          <p v-else class="muted">该周暂无预计到期收支项。</p>
        </aside>
      </div>

      <p class="muted cf-note">
        测算基准（截至 {{ data.as_of }}，人民币含税经营口径，账面资金测算仅作本地推演不落库）：
        工资按 {{ data.assumptions.payroll_source_month || '暂无历史工资表' }} 全口径人工 {{ money(data.assumptions.payroll_monthly, { currency: true }) }}/月（每月 {{ data.assumptions.payroll_pay_day }} 日）估算；
        <template v-if="Number(data.assumptions.company_expense_months)">公司固定费用按近 {{ data.assumptions.company_expense_months }} 个月均值 {{ money(data.assumptions.company_expense_monthly, { currency: true }) }}/月估算；</template>
        <template v-else>近 3 个月没有公司费用记录，未估算固定费用；</template>
        已审批待核付的报销计入第一周流出；在手未背书银行承兑汇票按到期日计入确定回款，商业承兑汇票按到期日计入待触发预计回款。
      </p>
    </template>
  </section>
</template>

<style scoped>
.cashflow-panel { display: flex; flex-direction: column; gap: 14px; margin-bottom: 16px; min-width: 0; overflow: hidden; }
.cashflow-head { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.cashflow-head h2 { margin: 0 0 4px; font-size: 16px; }
.cashflow-head p { margin: 0; font-size: 13px; }
.cashflow-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; max-width: 100%; }
.cf-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; }
.cf-kpi { padding: 12px 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface-alt, #f8fafc); display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.cf-kpi-alert { border-color: #fca5a5; background: #fef2f2; }
.cf-kpi span { font-size: 12px; color: var(--ink-4); }
.cf-kpi strong { font-size: 20px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.cf-kpi small { font-size: 12px; color: var(--ink-4); line-height: 1.4; }
.tone-in { color: #15803d; }
.tone-out { color: var(--risk, #dc2626); }
.cf-overdue { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 10px 14px; border-radius: 6px; background: #fffbeb; border: 1px solid #fde68a; font-size: 13px; }
.cf-bills { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 10px 14px; border-radius: 6px; background: #f0f9ff; border: 1px solid #bae6fd; font-size: 13px; }
.cf-chart { margin: 0; padding: 12px 14px; border: 1px solid var(--line); border-radius: 8px; background: var(--panel); min-width: 0; overflow: hidden; }
.cf-chart figcaption { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; margin-bottom: 6px; font-size: 13px; font-weight: 600; }
.cf-chart figcaption small { font-weight: 400; color: var(--ink-5); }
.cf-grid { display: grid; grid-template-columns: minmax(0, 1.5fr) minmax(260px, 1fr); gap: 14px; align-items: start; min-width: 0; }
.cf-weeks { min-width: 0; overflow-x: auto; }
.cf-detail { border: 1px solid var(--line); border-radius: 8px; padding: 12px; background: var(--panel); max-height: 400px; overflow-y: auto; min-width: 0; }
.cf-detail-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; font-size: 13px; }
.cf-item-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.cf-item { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; padding-bottom: 8px; border-bottom: 1px solid var(--line-3); font-size: 12px; }
.cf-item:last-child { border-bottom: 0; padding-bottom: 0; }
.cf-item-main { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.cf-item-main a { font-weight: 500; color: var(--brand-ink); }
.cf-note { margin: 0; font-size: 12px; line-height: 1.5; }
@media (max-width: 960px) {
  .cf-grid { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 600px) {
  .cf-kpis { grid-template-columns: minmax(0, 1fr); }
}
.opening-note { color: var(--el-text-color-secondary); font-size: 12px; }
</style>
