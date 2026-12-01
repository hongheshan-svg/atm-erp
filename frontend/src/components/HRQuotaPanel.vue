<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { download, read } from '../api'
import { today } from '../forms'
import { useNarrow } from '../utils/media'
import { message } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import BusinessTable from './BusinessTable.vue'

const props = defineProps<{ revision?: number }>()
const emit = defineEmits<{ changed: [] }>()
const narrow = useNarrow()

const year = ref(Number(today().slice(0, 4)))
const search = ref('')
const report = ref<Row | null>(null)
const busy = ref(false)
const exporting = ref(false)
const error = ref('')
const command = ref<Command | null>(null)

const yearOptions = Array.from({ length: 5 }, (_, idx) => Number(today().slice(0, 4)) - 2 + idx)

let generation = 0
onBeforeUnmount(() => { generation++ })

const filteredRows = computed(() => {
  const rows: Row[] = report.value?.rows || []
  const q = search.value.trim().toLowerCase()
  if (!q) return rows
  return rows.filter(r =>
    String(r.employee_name || '').toLowerCase().includes(q)
    || String(r.username || '').toLowerCase().includes(q)
    || String(r.role_labels || '').toLowerCase().includes(q),
  )
})

async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const data = await read('/business/hr-quotas/', { year: year.value })
    if (current === generation) report.value = data
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

async function exportQuotas(fileFormat: 'xlsx' | 'csv') {
  if (exporting.value) return
  exporting.value = true
  error.value = ''
  try {
    await download('/business/hr-quotas/', `员工假期额度台账-${year.value}.${fileFormat}`, {
      year: year.value,
      file_format: fileFormat,
    })
  } catch (e) {
    error.value = message(e)
  } finally {
    exporting.value = false
  }
}

function openBatchInit() {
  command.value = {
    title: `批量初始化 ${year.value} 年度标准年假`,
    path: '/business/hr-quotas/batch-init/',
    subject: `仅为尚未配置 ${year.value} 年年假额度的在职员工初始化，不覆盖已单独设置的员工`,
    fields: [
      { key: 'annual_days', label: '标准年假天数', initial: '5.0', hint: '单位：天（支持 0.5 天精度）' },
      { key: 'note', label: '说明（选填）', optional: true, initial: '批量初始化年度标准年假' },
    ],
    prepare: data => ({ ...data, year: year.value }),
  }
}

function openSetAnnual(row: Row) {
  command.value = {
    title: `设置年假额度 · ${row.employee_name}（${year.value} 年）`,
    path: '/business/hr-quotas/annual/',
    subject: `${row.employee_name}（${row.username}）· 当年已休 ${row.annual_used_days} 天`,
    fields: [
      { key: 'annual_days', label: '当年年假额度（天）', initial: row.quota_configured ? String(row.annual_days) : '5.0' },
      { key: 'carryover_days', label: '上年结转年假（天）', initial: String(row.carryover_days || '0.0'), optional: true },
      { key: 'note', label: '备注（选填）', optional: true, initial: String(row.quota_note || '') },
    ],
    prepare: data => ({ ...data, employee: row.employee, year: year.value }),
  }
}

function openAdjustComp(row: Row) {
  command.value = {
    title: `调休期初与手工调账 · ${row.employee_name}`,
    path: '/business/hr-quotas/comp-off-adjust/',
    subject: `${row.employee_name}（${row.username}）· 当前可用调休 ${row.comp_available_hours} 小时（约 ${row.comp_available_days} 天）`,
    fields: [
      {
        key: 'kind',
        label: '调账类型',
        type: 'select',
        initial: 'opening',
        options: [
          { value: 'opening', label: '期初结余（增加）' },
          { value: 'manual_add', label: '手工增调（增加）' },
          { value: 'manual_deduct', label: '手工扣减（扣减）' },
        ],
      },
      { key: 'hours', label: '调整小时数（正数）', hint: '1 天 = 8.0 小时；手工扣减不允许扣至负数' },
      { key: 'effective_date', label: '生效日期', type: 'date', initial: today() },
      { key: 'reason', label: '调账原因', type: 'textarea', placeholder: '必填；如：导入历史未休调休结余 / 离职折算清零' },
    ],
    prepare: data => ({ ...data, employee: row.employee }),
  }
}

function onSaved() {
  emit('changed')
  void load()
}

watch(() => props.revision, () => { void load() })
watch(year, () => { void load() })
void load()
</script>

<template>
  <section class="panel hr-quota" aria-label="假期额度">
    <div class="hrq-header">
      <div>
        <h2>年假与调休额度台账</h2>
        <p class="muted">
          管理全员年度年假额度与调休期初/调账；企业微信考勤导入后自动扣减已休年假与调休，并自动入账「加班转调休」小时数，员工可在「我的假期与工资条」实时自助查询。
        </p>
      </div>
      <div class="toolbar">
        <el-button v-if="report?.can_manage" type="primary" @click="openBatchInit">批量初始化年假</el-button>
        <el-button :loading="exporting" :disabled="!report?.rows?.length" @click="exportQuotas('xlsx')">导出 Excel</el-button>
        <el-button :loading="exporting" :disabled="!report?.rows?.length" @click="exportQuotas('csv')">导出 CSV</el-button>
      </div>
    </div>

    <div class="toolbar hrq-filters">
      <label class="hrq-field">
        <span>年度</span>
        <select v-model.number="year" aria-label="选择额度年度">
          <option v-for="y in yearOptions" :key="y" :value="y">{{ y }} 年</option>
        </select>
      </label>
      <input v-model="search" type="search" class="hrq-search" aria-label="搜索员工假期额度" placeholder="搜索员工姓名、账号或岗位" />
      <el-button :loading="busy" @click="load">刷新</el-button>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />

    <template v-if="report">
      <div class="hrq-kpis" aria-label="假期额度汇总指标">
        <div class="hrq-kpi"><span>在册员工</span><strong>{{ report.totals.employee_count }} 人</strong><small>已配年假 {{ report.totals.configured_count }} 人</small></div>
        <div class="hrq-kpi"><span>{{ report.year }} 年年假总额</span><strong>{{ report.totals.annual_entitled_days }} 天</strong><small>已休 {{ report.totals.annual_used_days }} 天</small></div>
        <div class="hrq-kpi"><span>全员剩余年假</span><strong>{{ report.totals.annual_remaining_days }} 天</strong><small>随企微月报自动扣减</small></div>
        <div class="hrq-kpi"><span>全员可用调休</span><strong>{{ report.totals.comp_available_hours }} 小时</strong><small>含期初、企微转入与已休扣减</small></div>
        <div class="hrq-kpi" :class="{ 'is-danger': report.totals.overdrawn_count > 0 }"><span>超额预警人数</span><strong>{{ report.totals.overdrawn_count }} 人</strong><small>年假或调休余额为负</small></div>
      </div>

      <BusinessTable v-if="filteredRows.length && !narrow" label="员工假期额度表" :data="filteredRows" :numbered="true" stripe>
        <el-table-column label="员工" min-width="145">
          <template #default="{ row }">
            <strong>{{ row.employee_name }}</strong>
            <small class="record-secondary">{{ row.username }} · {{ row.role_labels }}</small>
          </template>
        </el-table-column>
        <el-table-column label="年假总额 / 已休 / 剩余" min-width="200">
          <template #default="{ row }">
            <span>{{ row.annual_entitled_days }} / {{ row.annual_used_days }} / <strong :class="{ 'hrq-risk': row.annual_overdrawn }">{{ row.annual_remaining_days }} 天</strong></span>
            <small class="record-secondary">当年 {{ row.annual_days }} + 结转 {{ row.carryover_days }}<template v-if="!row.quota_configured">（未配置）</template></small>
          </template>
        </el-table-column>
        <el-table-column label="调休入账（期初/企微转入）" min-width="175" align="right">
          <template #default="{ row }">{{ row.comp_adjustment_hours }}h / {{ row.comp_earned_hours }}h</template>
        </el-table-column>
        <el-table-column label="已休调休" width="110" align="right">
          <template #default="{ row }">{{ row.comp_used_days }} 天 ({{ row.comp_used_hours }}h)</template>
        </el-table-column>
        <el-table-column label="当前可用调休" width="145" align="right">
          <template #default="{ row }">
            <strong :class="{ 'hrq-risk': row.comp_overdrawn }">{{ row.comp_available_hours }} 小时</strong>
            <small class="record-secondary">约 {{ row.comp_available_days }} 天</small>
          </template>
        </el-table-column>
        <el-table-column v-if="report.can_manage" label="操作" width="175" fixed="right">
          <template #default="{ row }">
            <div class="hrq-actions">
              <el-button size="small" plain @click="openSetAnnual(row)">设置年假</el-button>
              <el-button size="small" type="primary" plain @click="openAdjustComp(row)">调休调账</el-button>
            </div>
          </template>
        </el-table-column>
      </BusinessTable>

      <ul v-else-if="filteredRows.length" class="hrq-cards" aria-label="员工假期额度明细">
        <li v-for="row in filteredRows" :key="row.employee" class="hrq-card">
          <strong>{{ row.employee_name }}（{{ row.username }}）</strong>
          <small class="record-secondary">{{ row.role_labels }}</small>
          <p class="record-secondary">
            {{ report.year }} 年假：总 {{ row.annual_entitled_days }} 天 · 已休 {{ row.annual_used_days }} 天 · 剩 <strong :class="{ 'hrq-risk': row.annual_overdrawn }">{{ row.annual_remaining_days }} 天</strong>
          </p>
          <p class="record-secondary">
            调休余额：<strong :class="{ 'hrq-risk': row.comp_overdrawn }">{{ row.comp_available_hours }} 小时</strong>（期初/调 {{ row.comp_adjustment_hours }}h + 转入 {{ row.comp_earned_hours }}h - 已休 {{ row.comp_used_hours }}h）
          </p>
          <div v-if="report.can_manage" class="hrq-actions">
            <el-button size="small" plain @click="openSetAnnual(row)">设置年假</el-button>
            <el-button size="small" type="primary" plain @click="openAdjustComp(row)">调休调账</el-button>
          </div>
        </li>
      </ul>

      <section v-if="report.adjustments?.length" class="hrq-adj-section" aria-label="近期调休调账记录">
        <h3>近期调休期初与手工调账记录</h3>
        <ul class="hrq-adj-list">
          <li v-for="item in report.adjustments" :key="item.id">
            <strong>{{ item.employee_name }} · {{ item.kind_label }} {{ Number(item.hours) > 0 ? `+${item.hours}` : item.hours }} 小时</strong>
            <span class="record-secondary">{{ item.effective_date }} · {{ item.reason }}（操作人：{{ item.created_by_name || '系统' }}）</span>
          </li>
        </ul>
      </section>
    </template>

    <ActionDialog :command="command" @close="command = null" @saved="onSaved" />
  </section>
</template>

<style scoped>
.hr-quota { display: flex; flex-direction: column; gap: 14px; }
.hrq-header { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.hrq-header h2 { margin: 0 0 4px; }
.hrq-header p { margin: 0; font-size: 13px; line-height: 1.5; }
.hrq-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.hrq-field { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--ink-3); }
.hrq-field select { width: auto; min-width: 100px; }
.hrq-search { min-width: 200px; max-width: none; flex: 1 1 200px; height: 38px; padding: 0 12px; }
.hrq-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; }
.hrq-kpi { display: flex; flex-direction: column; gap: 4px; padding: 12px 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); }
.hrq-kpi.is-danger { border-color: var(--risk); background: var(--risk-wash); }
.hrq-kpi span { font-size: 12px; color: var(--ink-4); }
.hrq-kpi strong { font-size: 19px; font-variant-numeric: tabular-nums; color: var(--brand-ink); }
.hrq-kpi.is-danger strong { color: var(--risk); }
.hrq-kpi small { font-size: 12px; color: var(--ink-4); }
.hrq-risk { color: var(--risk); }
.hrq-actions { display: inline-flex; gap: 6px; flex-wrap: wrap; }
.hrq-cards { list-style: none; padding: 0; margin: 0; display: grid; gap: 10px; }
.hrq-card { padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
.hrq-adj-section h3 { margin: 4px 0 8px; font-size: 15px; }
.hrq-adj-list { list-style: none; padding: 0; margin: 0; display: grid; gap: 8px; }
.hrq-adj-list li { display: flex; flex-direction: column; gap: 2px; padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; }
@media (max-width: 600px) {
  .hrq-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hrq-search { width: 100%; flex-basis: 100%; min-width: 0; }
}
</style>
