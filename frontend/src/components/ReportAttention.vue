<script setup lang="ts">
import BusinessTable from './BusinessTable.vue'
import { computed, ref, watch } from 'vue'
import { useNarrow } from '../utils/media'
import { download, read } from '../api'
import { today } from '../forms'
import { money as fmtMoney } from '../utils/money'
import { message } from '../utils/request'
import type { Row } from '../types'
import ListPagination from './ListPagination.vue'
import { pageSize } from '../pagination'

const opened = ref(false), view = ref('cash30'), data = ref<Row | null>(null), error = ref(''), busy = ref(false), exporting = ref(false)
let generation = 0
const narrow = useNarrow()
const isCash = computed(() => ['cash30', 'cash60', 'cash90'].includes(view.value))
const moneyView = computed(() => isCash.value || view.value === 'aging')
const exportable = computed(() => ['aging', 'stale_stock', 'cash30', 'cash60', 'cash90'].includes(view.value))

function summary(row: Row) {
  return [[row.project, row.date, row.amount != null && row.amount !== '' ? (moneyView.value ? `${row.amount} 元` : `数量 ${row.amount}`) : ''], [row.status, view.value === 'aging' ? row.age_band : '']]
    .map(parts => parts.filter(Boolean).join(' · ')).filter(Boolean)
}
async function load(page = 1) {
  const current = ++generation
  busy.value = true; error.value = ''; data.value = null
  try { const result = await read('/business/reports/', { view: view.value, page, page_size: pageSize.value }); if (current === generation) data.value = result }
  catch (e) { if (current === generation) error.value = message(e) }
  finally { if (current === generation) busy.value = false }
}
async function exportView() {
  if (exporting.value) return
  exporting.value = true; error.value = ''
  try { await download('/business/reports/', `经营关注-${view.value}-${today()}.xlsx`, { view: view.value, file_format: 'xlsx' }) }
  catch (e) { error.value = message(e) }
  finally { exporting.value = false }
}
watch([view, pageSize], () => { if (opened.value) void load() })
</script>
<template>
  <section class="panel report-attention">
    <el-button @click="opened = !opened; opened && load()">{{ opened ? '收起' : '展开' }}资金与采购库存关注</el-button>
    <template v-if="opened">
      <p class="muted">全公司只读原业务明细，独立于上方项目筛选；不授予项目编辑或财务记账权限。</p>
      <div class="attention-controls">
        <label>关注视图
          <select v-model="view" aria-label="经营关注视图">
            <option value="cash30">未来30天资金缺口</option>
            <option value="cash60">未来60天资金缺口</option>
            <option value="cash90">未来90天资金缺口</option>
            <option value="aging">逾期账龄分析</option>
            <option value="late_purchase">采购逾期</option>
            <option value="stale_stock">90天未动呆滞库存</option>
          </select>
        </label>
        <el-button :loading="busy" @click="load()">刷新明细</el-button>
        <el-button v-if="exportable" :loading="exporting" :disabled="!data?.count" @click="exportView">导出 Excel</el-button>
      </div>
      <el-alert v-if="error" :title="error" type="error" :closable="false" />
      <template v-if="data">
        <p class="attention-definition">{{ data.definition }}</p>
        <div v-if="isCash && data.summary" class="att-kpis" aria-label="资金预测汇总">
          <div class="att-kpi"><span>预计回款流入</span><strong>¥ {{ fmtMoney(data.summary.inflow) }}</strong></div>
          <div class="att-kpi"><span>预计到期流出</span><strong>¥ {{ fmtMoney(data.summary.outflow) }}</strong></div>
          <div class="att-kpi"><span>刚性发薪估算</span><strong>¥ {{ fmtMoney(data.summary.payroll_outflow) }}</strong><small>{{ data.summary.payroll_note }}</small></div>
          <div class="att-kpi" :class="{ 'is-risk': Number(data.summary.net_gap) < 0 }"><span>预测净资金余缺</span><strong>¥ {{ fmtMoney(data.summary.net_gap) }}</strong><small v-if="data.summary.bank_balance_hint?.account_count">已导入银行参考余额 ¥ {{ fmtMoney(data.summary.bank_balance_hint.total_balance) }}</small></div>
        </div>
        <div v-else-if="view === 'aging' && data.summary" class="att-aging" aria-label="逾期账龄汇总">
          <div class="att-kpis">
            <div class="att-kpi is-risk"><span>逾期应收合计</span><strong>¥ {{ fmtMoney(data.summary.receivable_total) }}</strong><small v-for="(val, band) in data.summary.receivable_bands" :key="band">{{ band }} ¥{{ fmtMoney(val) }} </small></div>
            <div class="att-kpi"><span>逾期应付合计</span><strong>¥ {{ fmtMoney(data.summary.payable_total) }}</strong><small v-for="(val, band) in data.summary.payable_bands" :key="band">{{ band }} ¥{{ fmtMoney(val) }} </small></div>
          </div>
          <div v-if="data.summary.top_overdue_customers?.length || data.summary.top_overdue_suppliers?.length" class="att-tops">
            <div v-if="data.summary.top_overdue_customers?.length"><strong>逾期应收前五客户：</strong><span v-for="c in data.summary.top_overdue_customers" :key="c.name" class="att-chip">{{ c.name }} ¥{{ fmtMoney(c.amount) }}</span></div>
            <div v-if="data.summary.top_overdue_suppliers?.length"><strong>逾期应付前五供应商：</strong><span v-for="s in data.summary.top_overdue_suppliers" :key="s.name" class="att-chip">{{ s.name }} ¥{{ fmtMoney(s.amount) }}</span></div>
          </div>
        </div>
        <div v-else-if="view === 'stale_stock' && data.summary" class="att-kpis" aria-label="呆滞库存金额">
          <div class="att-kpi is-risk"><span>90天未动库存总金额</span><strong>¥ {{ fmtMoney(data.summary.total_value) }}</strong><small>共 {{ data.count }} 条库位记录</small></div>
        </div>
        <BusinessTable label="经营关注" :row-offset="(data.page - 1) * pageSize" :numbered="!narrow" :data="data.results" stripe max-height="430">
          <el-table-column prop="source" label="来源单据 / 物料" min-width="220">
            <template #default="{ row }">{{ row.source }}<small v-if="narrow" class="attention-summary"><span v-for="(line, index) in summary(row)" :key="index">{{ line }}</span></small></template>
          </el-table-column>
          <template v-if="!narrow">
            <el-table-column v-if="view === 'aging' || isCash" prop="partner" label="往来单位" min-width="130" />
            <el-table-column prop="project" label="项目" />
            <el-table-column prop="date" label="到期 / 最后移动" />
            <el-table-column prop="amount" :label="moneyView ? '金额（元）' : '数量'" />
            <el-table-column v-if="view === 'stale_stock'" prop="value" label="结存金额（元）" align="right" />
            <el-table-column prop="status" label="跟进事项" />
            <el-table-column v-if="view === 'aging'" prop="age_band" label="账龄段" />
          </template>
        </BusinessTable>
        <ListPagination :page="data.page" :total="data.count" @change="load" />
      </template>
    </template>
  </section>
</template>
<style scoped>
.attention-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; margin-bottom: 8px; }
.attention-controls label { display: inline-flex; align-items: center; gap: 8px; font-size: 13px; white-space: nowrap; }
.attention-controls select { width: auto; min-width: 170px; }
.attention-summary { display: none; }
.att-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 10px; margin: 10px 0; }
.att-kpi { display: flex; flex-direction: column; gap: 4px; padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); }
.att-kpi span, .att-kpi small { font-size: 12px; color: var(--ink-4); }
.att-kpi strong { font-size: 18px; font-variant-numeric: tabular-nums; color: var(--brand-ink); }
.att-kpi.is-risk strong { color: var(--risk); }
.att-tops { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; font-size: 12px; }
.att-chip { display: inline-block; margin-right: 10px; color: var(--ink-3); font-variant-numeric: tabular-nums; }
@media (max-width: 600px) {
  .report-attention > .el-button { width: 100%; min-height: 40px; }
  .attention-controls label { display: grid; flex: 1 1 100%; gap: 6px; color: var(--muted); font-size: 13px; }
  .attention-controls select { min-height: 40px; width: 100%; }
  .attention-controls .el-button { min-height: 40px; }
  .attention-definition { font-size: 13px; line-height: 1.6; }
  .attention-summary { display: grid; margin-top: 4px; color: var(--ink-6); font-size: 12px; line-height: 1.6; }
}
</style>
