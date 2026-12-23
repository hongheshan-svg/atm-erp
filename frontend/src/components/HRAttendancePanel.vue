<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { ElDatePicker, ElMessage } from 'element-plus'
import { download, read, write } from '../api'
import { today } from '../forms'
import { useNarrow } from '../utils/media'
import { message, requestKey } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import BusinessTable from './BusinessTable.vue'
import ImportColumns from './ImportColumns.vue'

const props = defineProps<{ revision?: number }>()
const emit = defineEmits<{ changed: [] }>()
const narrow = useNarrow()

const month = ref(today().slice(0, 7))
const reviewFilter = ref('')
const search = ref('')
const report = ref<Row | null>(null)
const busy = ref(false)
const exporting = ref(false)
const error = ref('')
const command = ref<Command | null>(null)

// 企微考勤导入预览弹窗状态
const importOpen = ref(false)
const importFile = ref<File | null>(null)
const preview = ref<Row | null>(null)
const previewBusy = ref(false)
const confirmBusy = ref(false)
const importError = ref('')

let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const data = await read('/business/hr-attendance/', {
      month: month.value,
      ...(reviewFilter.value ? { review_status: reviewFilter.value } : {}),
      ...(search.value.trim() ? { search: search.value.trim() } : {}),
    })
    if (current === generation) report.value = data
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

async function exportSheet(fileFormat: 'xlsx' | 'csv') {
  if (exporting.value) return
  exporting.value = true
  error.value = ''
  try {
    await download('/business/hr-attendance/', `月度考勤结算底表-${month.value}.${fileFormat}`, {
      month: month.value,
      ...(reviewFilter.value ? { review_status: reviewFilter.value } : {}),
      ...(search.value.trim() ? { search: search.value.trim() } : {}),
      file_format: fileFormat,
    })
  } catch (e) {
    error.value = message(e)
  } finally {
    exporting.value = false
  }
}

async function downloadTemplate(fileFormat: 'xlsx' | 'csv') {
  try {
    await download('/business/hr-attendance/template/', `企微月度考勤导入模板.${fileFormat}`, { file_format: fileFormat })
  } catch (e) {
    importError.value = message(e)
  }
}

function openImportDialog() {
  importFile.value = null
  preview.value = null
  importError.value = ''
  importOpen.value = true
}

function onFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  importFile.value = input.files?.[0] || null
  preview.value = null
  importError.value = ''
}

async function runPreview(mapping?: Row) {
  if (!importFile.value) {
    importError.value = '请先选择企业微信月度考勤 XLSX/CSV 文件或标准模板文件。'
    return
  }
  previewBusy.value = true
  importError.value = ''
  preview.value = null
  try {
    const fd = new FormData()
    fd.append('month', month.value)
    fd.append('file', importFile.value)
    if (mapping) fd.append('mapping', JSON.stringify(mapping))
    preview.value = await write('/business/hr-attendance/preview/', fd, requestKey())
  } catch (e) {
    importError.value = message(e)
  } finally {
    previewBusy.value = false
  }
}

// 从企业微信打卡月报直接取，不用先导出文件；结果同样先预览再确认。
async function fetchWecom() {
  previewBusy.value = true
  importError.value = ''
  preview.value = null
  importFile.value = null
  try {
    preview.value = await write('/business/hr-attendance/fetch/', { month: month.value }, requestKey())
  } catch (e) {
    importError.value = message(e)
  } finally {
    previewBusy.value = false
  }
}

async function confirmImport() {
  if (!preview.value?.preview_token) return
  confirmBusy.value = true
  importError.value = ''
  try {
    report.value = await write('/business/hr-attendance/confirm/', { preview_token: preview.value.preview_token }, requestKey())
    importOpen.value = false
    ElMessage.success(`${month.value} 企业微信考勤已导入。`)
    emit('changed')
  } catch (e) {
    importError.value = message(e)
  } finally {
    confirmBusy.value = false
  }
}

function openResolve(row: Row) {
  command.value = {
    title: `核销调整月度考勤 · ${row.employee_name}（${row.month}）`,
    path: `/business/hr-attendance/${row.id}/resolve/`,
    subject: `原始企微：旷工 ${row.absent_days} 天、缺卡 ${row.missing_card_count} 次、迟到 ${row.late_count} 次、早退 ${row.early_leave_count} 次`,
    fields: [
      { key: 'scheduled_days', label: '应出勤天数', initial: String(row.scheduled_days) },
      { key: 'actual_days', label: '实出勤天数', initial: String(row.actual_days) },
      { key: 'effective_absent_days', label: '最终计扣旷工天数', initial: String(row.effective_absent_days) },
      { key: 'effective_missing_cards', label: '最终计扣缺卡次数', initial: String(row.effective_missing_cards) },
      { key: 'effective_late_count', label: '最终计扣迟到次数', initial: String(row.effective_late_count) },
      { key: 'effective_early_leave_count', label: '最终计扣早退次数', initial: String(row.effective_early_leave_count) },
      { key: 'overtime_workday_hours', label: '工作日加班费（1.5倍小时）', initial: String(row.overtime_workday_hours) },
      { key: 'overtime_weekend_hours', label: '休息日加班费（2倍小时）', initial: String(row.overtime_weekend_hours) },
      { key: 'overtime_holiday_hours', label: '节假日加班费（3倍小时）', initial: String(row.overtime_holiday_hours) },
      { key: 'overtime_comp_hours', label: '加班转调休（小时）', initial: String(row.overtime_comp_hours) },
      { key: 'resolution_note', label: '核销说明', type: 'textarea', placeholder: '如：企微缺卡已核实外勤补卡豁免 / 拆分周末加班 8h' },
    ],
    notice: row.auto_findings?.length
      ? { type: 'warning', text: `自动核对提示：${row.auto_findings.join('；')}` }
      : undefined,
  }
}

function openLock() {
  command.value = {
    title: `锁定 ${month.value} 月度考勤底表`,
    path: '/business/hr-attendance/lock/',
    subject: `${month.value} 共 ${report.value?.totals?.employee_count || 0} 人，全部异常已核销完毕`,
    fields: [{ key: 'note', label: '锁账备注（选填）', type: 'textarea', optional: true }],
    prepare: data => ({ ...data, month: month.value }),
    notice: { type: 'info', text: '锁定后将作为当月自动算薪的唯一考勤依据，期间禁止直接覆盖导入；如需修改可由人事行政或管理员填写原因解锁。' },
  }
}

function openUnlock() {
  command.value = {
    title: `解锁 ${month.value} 月度考勤底表`,
    path: '/business/hr-attendance/unlock/',
    subject: `${month.value} 考勤解锁后可重新导入或核销调整`,
    fields: [{ key: 'reason', label: '解锁原因', type: 'textarea', placeholder: '必填；说明解锁重核原因，将永久记录审计日志' }],
    prepare: data => ({ ...data, month: month.value }),
    notice: { type: 'warning', text: '仅当月工资表尚未提交财务复核时允许解锁；解锁操作永久写入操作审计。' },
  }
}

function onSaved() {
  emit('changed')
  void load()
}

function statusTone(status: string) {
  if (status === 'matched' || status === 'resolved' || status === 'locked') return 'tone-ok'
  if (status === 'pending_review' || status === 'open') return 'tone-warning'
  return 'tone-muted'
}

watch(() => props.revision, () => { void load() })
void load()
</script>

<template>
  <section class="panel hr-att" aria-label="企微考勤核对">
    <div class="hra-header">
      <div>
        <h2>企业微信月度考勤核对</h2>
        <p class="muted">
          导入企业微信导出的最终月度考勤表（自动识别原表或标准模板），完成缺卡/旷工/假期额度预警核销并锁定后，即可用于当月自动算薪。
        </p>
      </div>
      <div class="toolbar">
        <el-button v-if="report?.can_manage && report?.period?.status !== 'locked'" type="primary" @click="openImportDialog">导入企微考勤</el-button>
        <el-button v-if="report?.can_lock" type="success" @click="openLock">锁定本月考勤</el-button>
        <el-button v-if="report?.can_unlock" type="warning" plain @click="openUnlock">解锁考勤</el-button>
        <el-button :loading="exporting" :disabled="!report?.rows?.length" @click="exportSheet('xlsx')">导出 Excel</el-button>
        <el-button :loading="exporting" :disabled="!report?.rows?.length" @click="exportSheet('csv')">导出 CSV</el-button>
      </div>
    </div>

    <form class="toolbar hra-filters" @submit.prevent="load">
      <label class="hra-field">
        <span>考勤月份</span>
        <input v-if="!narrow" v-model="month" type="month" required class="hra-month-input" aria-label="考勤月份" @change="load" />
        <ElDatePicker v-else v-model="month" type="month" value-format="YYYY-MM" format="YYYY年MM月" :clearable="false" aria-label="考勤月份" placeholder="选择月份" @change="load" />
      </label>
      <select v-model="reviewFilter" class="hra-select" aria-label="筛选核对状态" @change="load">
        <option value="">全部核对状态</option>
        <option value="pending_review">待人事核销</option>
        <option value="matched">核对无异常</option>
        <option value="resolved">已核销确认</option>
      </select>
      <input v-model="search" type="search" class="hra-search" aria-label="搜索考勤员工" placeholder="搜索姓名、账号或部门" />
      <el-button native-type="submit" type="primary" :loading="busy">查询</el-button>
    </form>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />

    <template v-if="report">
      <div class="hra-status-bar">
        <span class="hra-badge" :class="statusTone(report.period.status)">{{ report.period.status_label }}</span>
        <span v-if="report.period.source_filename" class="record-secondary">
          最近导入：{{ report.period.source_filename }}（{{ report.period.imported_by_name }}）
        </span>
        <span v-if="report.period.status === 'locked'" class="record-secondary">
          已由 {{ report.period.locked_by_name }} 锁定{{ report.period.lock_note ? `：${report.period.lock_note}` : '' }}
        </span>
        <span v-else-if="report.period.unlock_reason" class="record-secondary">
          上次解锁（{{ report.period.unlocked_by_name }}）：{{ report.period.unlock_reason }}
        </span>
      </div>

      <div class="hra-kpis" aria-label="月度考勤核对指标">
        <div class="hra-kpi"><span>考勤人数</span><strong>{{ report.totals.employee_count }} 人</strong><small>截至 {{ report.through }}</small></div>
        <div class="hra-kpi" :class="{ 'is-warn': report.totals.pending_review_count > 0 }"><span>待核销差异</span><strong>{{ report.totals.pending_review_count }} 条</strong><small>清零后方可锁定算薪</small></div>
        <div class="hra-kpi"><span>请假 / 出差</span><strong>{{ report.totals.leave_days }} / {{ report.totals.business_trip_days }} 天</strong><small>按企微终表统计</small></div>
        <div class="hra-kpi"><span>加班费 / 转调休</span><strong>{{ report.totals.overtime_pay_hours }}h / {{ report.totals.overtime_comp_hours }}h</strong><small>算薪与调休自动入账</small></div>
        <div class="hra-kpi"><span>有效计扣旷工</span><strong>{{ report.totals.effective_absent_days }} 天</strong><small>人事核销后最终天数</small></div>
      </div>

      <p v-if="!report.rows.length" class="muted" role="status">
        {{ report.month }} 尚未导入企业微信月度考勤表{{ report.can_manage ? '，请点击右上角「导入企微考勤」上传。' : '。' }}
      </p>

      <BusinessTable v-else-if="!narrow" label="企微月度考勤明细表" :data="report.rows" :numbered="true" stripe>
        <el-table-column label="员工 / 部门" min-width="150">
          <template #default="{ row }">
            <strong>{{ row.employee_name }}</strong>
            <small class="record-secondary">{{ row.username }}<template v-if="row.department"> · {{ row.department }}</template></small>
          </template>
        </el-table-column>
        <el-table-column label="出勤（实/应）" width="115" align="right">
          <template #default="{ row }">{{ row.actual_days }} / {{ row.scheduled_days }}</template>
        </el-table-column>
        <el-table-column label="有效异常（旷/缺/迟/早）" min-width="170">
          <template #default="{ row }">
            旷 {{ row.effective_absent_days }}天 · 缺 {{ row.effective_missing_cards }} · 迟 {{ row.effective_late_count }} · 早 {{ row.effective_early_leave_count }}
          </template>
        </el-table-column>
        <el-table-column label="假勤（年/事/病/调/差）" min-width="200">
          <template #default="{ row }">
            年 {{ row.annual_leave_days }} · 事 {{ row.personal_leave_days }} · 病 {{ row.sick_leave_days }} · 调 {{ row.comp_leave_days }} · 差 {{ row.business_trip_days }}
          </template>
        </el-table-column>
        <el-table-column label="加班（1.5x/2x/3x/调休）" min-width="180">
          <template #default="{ row }">
            {{ row.overtime_workday_hours }} / {{ row.overtime_weekend_hours }} / {{ row.overtime_holiday_hours }}h · 调 {{ row.overtime_comp_hours }}h
          </template>
        </el-table-column>
        <el-table-column label="核对状态与提示" min-width="220">
          <template #default="{ row }">
            <span class="hra-badge" :class="statusTone(row.review_status)">{{ row.review_status_label }}</span>
            <small v-if="row.resolution_note" class="record-secondary">核销：{{ row.resolution_note }}</small>
            <small v-else-if="row.auto_findings?.length" class="record-secondary">{{ row.auto_findings.join('；') }}</small>
          </template>
        </el-table-column>
        <el-table-column v-if="report.can_manage && report.period.status !== 'locked'" label="操作" width="105" fixed="right">
          <template #default="{ row }">
            <el-button size="small" :type="row.review_status === 'pending_review' ? 'primary' : 'default'" plain @click="openResolve(row)">核销调整</el-button>
          </template>
        </el-table-column>
      </BusinessTable>

      <ul v-else class="hra-cards" aria-label="企微月度考勤明细">
        <li v-for="row in report.rows" :key="row.id" class="hra-card">
          <div class="hra-card-top">
            <strong>{{ row.employee_name }}（{{ row.username }}）</strong>
            <span class="hra-badge" :class="statusTone(row.review_status)">{{ row.review_status_label }}</span>
          </div>
          <p class="record-secondary">出勤 {{ row.actual_days }} / {{ row.scheduled_days }} 天 · 旷 {{ row.effective_absent_days }}天 · 缺 {{ row.effective_missing_cards }} · 迟 {{ row.effective_late_count }} · 早 {{ row.effective_early_leave_count }}</p>
          <p class="record-secondary">假勤：年 {{ row.annual_leave_days }} · 事 {{ row.personal_leave_days }} · 病 {{ row.sick_leave_days }} · 调 {{ row.comp_leave_days }} · 差 {{ row.business_trip_days }} 天</p>
          <p class="record-secondary">加班：1.5x {{ row.overtime_workday_hours }}h · 2x {{ row.overtime_weekend_hours }}h · 3x {{ row.overtime_holiday_hours }}h · 转调休 {{ row.overtime_comp_hours }}h</p>
          <p v-if="row.resolution_note || row.auto_findings?.length" class="record-secondary">{{ row.resolution_note || row.auto_findings.join('；') }}</p>
          <el-button v-if="report.can_manage && report.period.status !== 'locked'" size="small" type="primary" plain @click="openResolve(row)">核销调整</el-button>
        </li>
      </ul>
    </template>

    <el-dialog
      v-model="importOpen"
      class="action-dialog"
      :title="`导入 ${month} 企业微信月度考勤`"
      width="min(760px, 95vw)"
      append-to-body
    >
      <div class="hra-import-body">
        <el-alert
          type="info"
          :closable="false"
          show-icon
          title="支持直接上传企业微信「考勤 → 统计 → 月度汇总」导出的 XLSX/CSV 原表，或下载标准模板填写后上传；管理员启用 AI 识别后，其他考勤软件导出的月度汇总表也可以上传。先预览核对人员匹配与异常，确认后写入。"
        />
        <div class="toolbar">
          <el-button size="small" type="primary" plain :loading="previewBusy" :disabled="confirmBusy" @click="fetchWecom">直接从企业微信取</el-button>
          <el-button size="small" @click="downloadTemplate('xlsx')">下载标准 Excel 模板</el-button>
          <el-button size="small" @click="downloadTemplate('csv')">下载标准 CSV 模板</el-button>
        </div>
        <label class="hra-file-field">
          <span>选择考勤文件</span>
          <input type="file" accept=".xlsx,.xls,.csv,.txt,.pdf,.docx,.jpg,.jpeg,.png" aria-label="选择企微考勤文件" @change="onFileChange" />
        </label>
        <el-alert v-if="importError" :title="importError" type="error" :closable="false" show-icon role="alert" />

        <ImportColumns v-if="preview?.recognized" :recognized="preview.recognized" :busy="previewBusy" @submit="runPreview" />
        <div v-if="preview" class="hra-preview" aria-label="考勤导入预览结果">
          <p>
            <strong>识别格式：{{ preview.source_format_label }}</strong> ·
            匹配成功 <strong>{{ preview.matched_count }}</strong> 人 ·
            待核销差异 <strong>{{ preview.pending_review_count }}</strong> 条 ·
            错误 <strong>{{ preview.error_count }}</strong> 条
          </p>
          <ul v-if="preview.errors?.length" class="hra-err-list" role="alert">
            <li v-for="err in preview.errors" :key="`${err.line}-${err.employee}`">
              第 {{ err.line }} 行（{{ err.employee }}）：{{ err.message }}
            </li>
          </ul>
          <p v-if="preview.missing?.length" class="record-secondary">没有取到 {{ preview.missing.length }} 人：{{ preview.missing.join('；') }}</p>
          <ul v-if="preview.rows?.length" class="hra-preview-list">
            <li v-for="r in preview.rows" :key="r.employee">
              <strong>{{ r.employee_name }}（{{ r.username }}）</strong>：出勤 {{ r.actual_days }}/{{ r.scheduled_days }} 天，请假（年 {{ r.annual_leave_days }} / 事 {{ r.personal_leave_days }} / 病 {{ r.sick_leave_days }} / 调 {{ r.comp_leave_days }}），出差 {{ r.business_trip_days }} 天，加班费 {{ r.overtime_workday_hours }}/{{ r.overtime_weekend_hours }}/{{ r.overtime_holiday_hours }}h，转调休 {{ r.overtime_comp_hours }}h
              <span v-if="r.auto_findings?.length" class="record-secondary"> — {{ r.auto_findings.join('；') }}</span>
            </li>
          </ul>
        </div>
      </div>
      <template #footer>
        <el-button :disabled="previewBusy || confirmBusy" @click="importOpen = false">取消</el-button>
        <el-button :loading="previewBusy" :disabled="!importFile || confirmBusy" @click="runPreview()">解析预览</el-button>
        <el-button type="primary" :loading="confirmBusy" :disabled="!preview?.can_confirm" @click="confirmImport">确认导入</el-button>
      </template>
    </el-dialog>

    <ActionDialog :command="command" @close="command = null" @saved="onSaved" />
  </section>
</template>

<style scoped>
.hr-att { display: flex; flex-direction: column; gap: 14px; }
.hra-header { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.hra-header h2 { margin: 0 0 4px; }
.hra-header p { margin: 0; font-size: 13px; line-height: 1.5; }
.hra-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.hra-field { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--ink-3); }
.hra-field > span { white-space: nowrap; }
.hra-month-input { width: 155px; max-width: none; }
.hra-select { width: auto; min-width: 132px; }
.hra-search { min-width: 190px; max-width: none; flex: 1 1 190px; height: 38px; padding: 0 12px; }
.hra-status-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.hra-badge { display: inline-flex; padding: 2px 8px; border-radius: 5px; font-size: 12px; font-weight: 500; white-space: nowrap; }
.hra-badge.tone-ok { background: var(--ok-wash); color: var(--ok); }
.hra-badge.tone-warning { background: var(--warn-wash); color: var(--warn); }
.hra-badge.tone-muted { background: var(--line-2); color: var(--ink-4); }
.hra-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; }
.hra-kpi { display: flex; flex-direction: column; gap: 4px; padding: 12px 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); }
.hra-kpi.is-warn { border-color: var(--warn); background: var(--warn-wash); }
.hra-kpi span { font-size: 12px; color: var(--ink-4); }
.hra-kpi strong { font-size: 19px; font-variant-numeric: tabular-nums; color: var(--brand-ink); }
.hra-kpi small { font-size: 12px; color: var(--ink-4); }
.hra-cards { list-style: none; padding: 0; margin: 0; display: grid; gap: 10px; }
.hra-card { padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
.hra-card-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.hra-import-body { display: flex; flex-direction: column; gap: 12px; }
.hra-file-field { display: flex; flex-direction: column; gap: 6px; font-size: 13px; }
.hra-preview { border: 1px solid var(--surface-border); border-radius: 8px; padding: 12px; max-height: 300px; overflow-y: auto; font-size: 13px; }
.hra-err-list { color: var(--risk); margin: 8px 0; padding-left: 18px; }
.hra-preview-list { margin: 8px 0 0; padding-left: 18px; display: grid; gap: 6px; }
@media (max-width: 600px) {
  .hra-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hra-field, .hra-select, .hra-search { width: 100%; flex-basis: 100%; min-width: 0; }
  .hra-field { flex-direction: column; align-items: stretch; }
  .hra-field :deep(.el-date-editor) { width: 100%; }
  .hra-field :deep(.el-date-editor .el-input__wrapper) { min-height: 40px; }
  .hra-field :deep(.el-date-editor input) { border: 0; box-shadow: none; padding: 0; min-height: 0; max-width: none; background: transparent; }
}
</style>
