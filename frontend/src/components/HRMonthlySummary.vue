<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { ElDatePicker } from 'element-plus'
import { download, read } from '../api'
import { today } from '../forms'
import { useNarrow } from '../utils/media'
import { message } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'

const props = defineProps<{ revision?: number }>()
const narrow = useNarrow()

const month = ref(today().slice(0, 7))
const applicant = ref('')
const people = ref<Row[]>([])
const report = ref<Row | null>(null)
const busy = ref(false)
const exporting = ref(false)
const error = ref('')

let generation = 0
onBeforeUnmount(() => { generation++ })

async function loadPeople() {
  try {
    const list = await read('/auth/directory/')
    people.value = Array.isArray(list) ? list : []
  } catch {
    people.value = []
  }
}

async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const data = await read('/business/hr-requests/monthly-summary/', {
      month: month.value,
      ...(applicant.value ? { applicant: applicant.value } : {}),
    })
    if (current === generation) report.value = data
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

async function exportSummary(fileFormat: 'xlsx' | 'csv') {
  if (exporting.value) return
  exporting.value = true
  error.value = ''
  try {
    await download(
      '/business/hr-requests/monthly-summary/',
      `月度考勤汇总-${month.value}.${fileFormat}`,
      {
        month: month.value,
        ...(applicant.value ? { applicant: applicant.value } : {}),
        file_format: fileFormat,
      },
    )
  } catch (e) {
    error.value = message(e)
  } finally {
    exporting.value = false
  }
}

watch(() => props.revision, () => { void load() })
void loadPeople()
void load()
</script>

<template>
  <section class="panel hr-summary" aria-label="月度汇总">
    <div class="hrs-header">
      <div>
        <h2>月度考勤汇总</h2>
        <p class="muted">
          按自然月统计已批准的请假、出差、外出与加班有效时长（跨月申请按落入当月天数精确分摊，已提前销假按核销后时长统计，已整单取消不计入）。
        </p>
      </div>
      <div class="toolbar">
        <el-button :loading="exporting" @click="exportSummary('xlsx')">导出 Excel</el-button>
        <el-button :loading="exporting" @click="exportSummary('csv')">导出 CSV</el-button>
      </div>
    </div>

    <form class="toolbar hrs-filters" @submit.prevent="load">
      <label class="hrs-field">
        <span>统计月份</span>
        <input v-if="!narrow" v-model="month" type="month" required class="hrs-month-input" aria-label="统计月份" />
        <ElDatePicker v-else v-model="month" type="month" value-format="YYYY-MM" format="YYYY年MM月" :clearable="false" aria-label="统计月份" placeholder="选择月份" />
      </label>
      <label class="hrs-field">
        <span>员工</span>
        <select v-model="applicant" class="hrs-select" aria-label="筛选员工">
          <option value="">全部员工</option>
          <option v-for="u in people" :key="u.id" :value="u.id">{{ u.display_name || u.username }}（{{ u.username }}）</option>
        </select>
      </label>
      <el-button native-type="submit" type="primary" :loading="busy">查询汇总</el-button>
    </form>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />

    <template v-if="report">
      <div class="hrs-kpis" aria-label="月度汇总指标">
        <div class="hrs-kpi"><span>涉及员工</span><strong>{{ report.totals.employee_count }} 人</strong><small>截至 {{ report.through }}，共 {{ report.totals.request_count }} 笔已批</small></div>
        <div class="hrs-kpi"><span>请假合计</span><strong>{{ report.totals.leave_days }} 天</strong><small>年假 {{ report.totals.annual_days }} · 事假 {{ report.totals.personal_days }} · 病假 {{ report.totals.sick_days }}</small></div>
        <div class="hrs-kpi"><span>出差合计</span><strong>{{ report.totals.business_trip_days }} 天</strong><small>按自然月精确分摊</small></div>
        <div class="hrs-kpi"><span>外出合计</span><strong>{{ report.totals.outing_days }} 天</strong><small>客户拜访与公出登记</small></div>
        <div class="hrs-kpi"><span>加班合计</span><strong>{{ report.totals.overtime_hours }} 小时</strong><small>全公司有效加班时长</small></div>
      </div>

      <p v-if="!report.rows.length" class="muted" role="status">{{ report.month }} 暂无已批准的人力行政考勤记录。</p>

      <BusinessTable v-else-if="!narrow" label="月度考勤汇总表" :data="report.rows" :numbered="true" stripe>
        <el-table-column label="员工" min-width="140">
          <template #default="{ row }">
            <strong>{{ row.applicant_name }}</strong>
            <small class="record-secondary">{{ row.username }}</small>
          </template>
        </el-table-column>
        <el-table-column prop="role_labels" label="岗位" min-width="140" />
        <el-table-column prop="annual_days" label="年假(天)" width="90" align="right" />
        <el-table-column prop="personal_days" label="事假(天)" width="90" align="right" />
        <el-table-column prop="sick_days" label="病假(天)" width="90" align="right" />
        <el-table-column prop="comp_days" label="调休(天)" width="90" align="right" />
        <el-table-column prop="other_leave_days" label="其他假(天)" width="96" align="right" />
        <el-table-column prop="leave_days" label="请假合计(天)" width="112" align="right" />
        <el-table-column prop="business_trip_days" label="出差(天)" width="92" align="right" />
        <el-table-column prop="outing_days" label="外出(天)" width="92" align="right" />
        <el-table-column prop="overtime_hours" label="加班(小时)" width="100" align="right" />
        <el-table-column prop="request_count" label="已批单数" width="88" align="right" />
      </BusinessTable>

      <ul v-else class="hrs-cards" aria-label="月度考勤汇总明细">
        <li v-for="row in report.rows" :key="row.applicant" class="hrs-card">
          <strong>{{ row.applicant_name }}（{{ row.username }}）</strong>
          <small class="record-secondary">{{ row.role_labels }}</small>
          <dl>
            <div><dt>请假合计</dt><dd>{{ row.leave_days }} 天</dd></div>
            <div><dt>出差</dt><dd>{{ row.business_trip_days }} 天</dd></div>
            <div><dt>外出</dt><dd>{{ row.outing_days }} 天</dd></div>
            <div><dt>加班</dt><dd>{{ row.overtime_hours }} 小时</dd></div>
          </dl>
          <small class="record-secondary">细分：年假 {{ row.annual_days }} · 事假 {{ row.personal_days }} · 病假 {{ row.sick_days }} · 调休 {{ row.comp_days }} · 其他 {{ row.other_leave_days }} 天（共 {{ row.request_count }} 笔）</small>
        </li>
      </ul>
    </template>
  </section>
</template>

<style scoped>
.hr-summary { display: flex; flex-direction: column; gap: 14px; }
.hrs-header { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.hrs-header h2 { margin: 0 0 4px; }
.hrs-header p { margin: 0; font-size: 13px; line-height: 1.5; }
.hrs-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.hrs-field { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--ink-3); }
.hrs-field > span { white-space: nowrap; }
.hrs-month-input { width: 160px; max-width: none; }
.hrs-select { width: auto; min-width: 180px; }
.hrs-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 10px; }
.hrs-kpi { display: flex; flex-direction: column; gap: 4px; padding: 12px 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); }
.hrs-kpi span { font-size: 12px; color: var(--ink-4); }
.hrs-kpi strong { font-size: 20px; font-variant-numeric: tabular-nums; color: var(--brand-ink); }
.hrs-kpi small { font-size: 12px; color: var(--ink-4); }
.hrs-cards { list-style: none; padding: 0; margin: 0; display: grid; gap: 10px; }
.hrs-card { padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
.hrs-card dl { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px 12px; margin: 4px 0; }
.hrs-card dt { font-size: 11px; color: var(--ink-4); }
.hrs-card dd { margin: 0; font-size: 14px; font-variant-numeric: tabular-nums; }
@media (max-width: 600px) {
  .hrs-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hrs-field { flex-direction: column; align-items: stretch; width: 100%; }
  .hrs-field :deep(.el-date-editor), .hrs-select { width: 100%; }
  .hrs-field :deep(.el-date-editor .el-input__wrapper) { min-height: 40px; }
  .hrs-field :deep(.el-date-editor input) { border: 0; box-shadow: none; padding: 0; min-height: 0; max-width: none; background: transparent; }
}
</style>
