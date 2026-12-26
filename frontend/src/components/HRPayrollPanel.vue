<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { ElDatePicker, ElMessage } from 'element-plus'
import { download, read, write } from '../api'
import { today } from '../forms'
import { useNarrow } from '../utils/media'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import ImportColumns from './ImportColumns.vue'
import BusinessTable from './BusinessTable.vue'

const props = defineProps<{ revision?: number }>()
const emit = defineEmits<{ changed: [] }>()
const narrow = useNarrow()

const mode = ref<'payroll' | 'profiles'>('payroll')
const runType = ref<'monthly' | 'bonus'>('monthly')
const month = ref(today().slice(0, 7))
const report = ref<Row | null>(null)
const profiles = ref<Row | null>(null)
const busy = ref(false)
const exporting = ref(false)
const error = ref('')
const command = ref<Command | null>(null)
const detailItem = ref<Row | null>(null)

// 财务批量导入当月个税弹窗
const taxOpen = ref(false)
const taxFile = ref<File | null>(null)
const taxPreview = ref<Row | null>(null)
const taxBusy = ref(false)
const taxError = ref('')

let generation = 0
onBeforeUnmount(() => { generation++ })

async function loadPayroll() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const data = await read('/business/hr-payroll/', { month: month.value, run_type: runType.value })
    if (current === generation) report.value = data
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

async function loadProfiles() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const data = await read('/business/hr-compensation/')
    if (current === generation) profiles.value = data
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

function reloadCurrent() {
  if (mode.value === 'payroll') void loadPayroll()
  else void loadProfiles()
}

async function exportPayroll(fileFormat: 'xlsx' | 'csv', exportMode: 'summary' | 'pretax' | 'bank' = 'summary') {
  if (exporting.value) return
  exporting.value = true
  error.value = ''
  try {
    const tag = runType.value === 'bonus' ? '年终专项奖金' : '月度工资'
    const name = exportMode === 'pretax'
      ? `自然人电子税务局税前申报底表-${month.value}-${tag}.${fileFormat}`
      : exportMode === 'bank'
        ? `银行代发工资明细-${month.value}-${tag}.${fileFormat}`
        : `${tag}表-${month.value}.${fileFormat}`
    await download('/business/hr-payroll/', name, { month: month.value, run_type: runType.value, file_format: fileFormat, mode: exportMode })
  } catch (e) {
    error.value = message(e)
  } finally {
    exporting.value = false
  }
}

function openGenerate() {
  const exists = report.value?.period?.status === 'draft'
  const isBonus = runType.value === 'bonus'
  command.value = {
    title: `${exists ? '重新核算' : '生成'} ${month.value} ${isBonus ? '年终 / 专项奖金表' : '月度工资表'}`,
    path: '/business/hr-payroll/generate/',
    subject: isBonus
      ? `为全体在职员工生成独立的 ${month.value} 奖金发放批次（不依赖当月考勤锁账），生成后可在明细行录入奖金金额`
      : `基于已锁定的 ${month.value} 企微考勤底表，按「月计薪基数 ÷ 当月应出勤天数」自动折算日薪与加班费`,
    fields: [
      { key: 'note', label: '核算说明（选填）', optional: true, placeholder: isBonus ? '如：年度绩效奖金 / 项目里程碑专项奖' : '如：按本月企微锁定考勤自动生成' },
    ],
    prepare: data => ({ ...data, month: month.value, run_type: runType.value, reset_adjustments: false }),
    notice: { type: 'info', text: isBonus ? '奖金批次独立审批发放并导出银行代发单，不覆盖同月常规工资表。' : '仅读取当前已锁定的考勤底表与最新薪资方案；重算默认保留已手工调整的绩效与补扣金额。' },
  }
}

function openEditPayrollItem(row: Row) {
  const stage = report.value?.period?.status
  if (stage === 'draft') {
    command.value = {
      title: `调整绩效与考勤补扣 · ${row.employee_name}（${row.month}）`,
      path: `/business/hr-payroll/items/${row.id}/edit/`,
      subject: `基本 ¥${money(row.base_salary)} · 加班费 ¥${money(row.overtime_pay)} · 差补 ¥${money(row.travel_allowance)} · 当前税前 ¥${money(row.gross_pay)}`,
      fields: [
        { key: 'performance_pay', label: '当月绩效工资（元）', initial: String(row.performance_pay) },
        { key: 'other_addition', label: '其他补发 / 项目奖金（元）', initial: String(row.other_addition) },
        { key: 'attendance_adjustment', label: '考勤扣款微调（元，正数加扣/负数豁免）', initial: String(row.attendance_adjustment) },
        { key: 'adjustment_note', label: '调整说明', type: 'textarea', optional: true, initial: String(row.adjustment_note || '') },
      ],
    }
  } else if (stage === 'finance_review') {
    command.value = {
      title: `财务核对个税与五险一金 · ${row.employee_name}（${row.month}）`,
      path: `/business/hr-payroll/items/${row.id}/edit/`,
      subject: `税前应发 ¥${money(row.gross_pay)} · 当前实发 ¥${money(row.net_pay)}`,
      fields: [
        { key: 'income_tax', label: '当月个人所得税（元）', initial: String(row.income_tax) },
        { key: 'social_security_personal', label: '个人社保扣款（元）', initial: String(row.social_security_personal) },
        { key: 'housing_fund_personal', label: '个人公积金扣款（元）', initial: String(row.housing_fund_personal) },
        { key: 'social_security_company', label: '企业承担社保（元）', initial: String(row.social_security_company || '0.00') },
        { key: 'housing_fund_company', label: '企业承担公积金（元）', initial: String(row.housing_fund_company || '0.00') },
        { key: 'other_deduction', label: '其他扣款（元）', initial: String(row.other_deduction) },
        { key: 'adjustment_note', label: '复核备注', type: 'textarea', optional: true, initial: String(row.adjustment_note || '') },
      ],
    }
  }
}

function openSubmitToFinance() {
  command.value = {
    title: `提交 ${month.value} 工资表至财务复核`,
    path: '/business/hr-payroll/submit/',
    subject: `共 ${report.value?.totals?.employee_count || 0} 人 · 税前应发合计 ¥ ${money(report.value?.totals?.gross_pay_total || 0)}`,
    fields: [{ key: 'note', label: '提交说明（选填）', optional: true, type: 'textarea' }],
    prepare: data => ({ ...data, month: month.value, run_type: runType.value }),
  }
}

function openFinanceConfirm() {
  const needsReason = Boolean(report.value?.permissions?.needs_self_confirm_reason)
  command.value = {
    title: `财务复核确认 · ${month.value} 工资表`,
    path: '/business/hr-payroll/finance-confirm/',
    subject: `税前 ¥ ${money(report.value?.totals?.gross_pay_total || 0)} · 个税 ¥ ${money(report.value?.totals?.income_tax_total || 0)} · 实发 ¥ ${money(report.value?.totals?.net_pay_total || 0)}`,
    fields: [
      {
        key: needsReason ? 'reason' : 'note',
        label: needsReason ? '管理员例外复核原因' : '财务复核备注（选填）',
        type: 'textarea',
        optional: !needsReason,
        placeholder: needsReason ? '必填；该工资表由本人提交，管理员复核须记录例外原因' : '确认个税与五险一金核对无误',
      },
    ],
    prepare: data => ({ ...data, month: month.value, run_type: runType.value }),
    notice: needsReason ? { type: 'warning', text: '该工资表由您提交，非管理员不可自审；管理员例外复核须填写原因并写入审计日志。' } : undefined,
  }
}

function openApprovePay() {
  const needsReason = Boolean(report.value?.permissions?.needs_self_approve_reason)
  command.value = {
    title: `批准并发放 ${month.value} 月度工资`,
    path: '/business/hr-payroll/approve-pay/',
    subject: `共 ${report.value?.totals?.employee_count || 0} 人 · 最终实发总额 ¥ ${money(report.value?.totals?.net_pay_total || 0)}`,
    fields: [
      { key: 'pay_date', label: '实际发放日期', type: 'date', initial: today() },
      {
        key: needsReason ? 'reason' : 'note',
        label: needsReason ? '管理员例外审批原因' : '批准备注（选填）',
        type: 'textarea',
        optional: !needsReason,
        placeholder: needsReason ? '必填；管理员审批本人参与核算/复核的工资表须填原因' : '确认发放后工资表锁定，员工可查看个人工资条',
      },
    ],
    prepare: data => ({ ...data, month: month.value, run_type: runType.value }),
    notice: { type: 'warning', text: '批准发放后该月工资表锁定，算错了须由总经理或管理员撤回更正，所有员工将立即在「我的假期与工资条」看到本人明细。' },
  }
}

function openReject() {
  const paid = report.value?.status === 'paid'
  command.value = {
    title: `${paid ? '撤回更正' : '退回'} ${month.value} 工资表至人事草稿`,
    ...(paid ? { notice: { type: 'warning' as const, text: '员工暂时看不到这期工资条，更正后要重新复核和批准。系统只改记录：钱已经打出去的，多发少发请另行收回或补发；已与银行流水核销的请财务先取消匹配。' } } : {}),
    path: '/business/hr-payroll/reject/',
    subject: '退回后可由人事修改绩效/补扣，必要时也可解锁考勤重核',
    fields: [{ key: 'reason', label: '退回原因', type: 'textarea', placeholder: '必填；说明退回修改项' }],
    prepare: data => ({ ...data, month: month.value, run_type: runType.value }),
  }
}

function openEditProfile(row: Row) {
  command.value = {
    title: `配置员工薪资方案 · ${row.employee_name}`,
    path: '/business/hr-compensation/',
    subject: `${row.employee_name}（${row.username}）· ${row.role_labels}`,
    fields: [
      { key: 'base_salary', label: '基本工资（元/月）', initial: String(row.base_salary || '0.00') },
      { key: 'position_allowance', label: '岗位/技能津贴（元/月）', initial: String(row.position_allowance || '0.00') },
      { key: 'fixed_allowance', label: '固定补贴（餐/交/通讯，元/月）', initial: String(row.fixed_allowance || '0.00') },
      { key: 'performance_base', label: '月度绩效基数（元/月）', initial: String(row.performance_base || '0.00') },
      { key: 'overtime_base', label: '加班计薪基数（选填，留空取基本工资）', optional: true, initial: String(row.overtime_base || '') },
      { key: 'travel_allowance_per_day', label: '出差日补贴（元/天）', initial: String(row.travel_allowance_per_day || '0.00') },
      { key: 'sick_leave_deduction_rate', label: '病假扣款比例（%，如 40 表示扣 40%）', initial: String(row.sick_leave_deduction_rate || '40.00') },
      { key: 'late_deduction_per_time', label: '迟到单次扣款（元/次）', initial: String(row.late_deduction_per_time || '0.00') },
      { key: 'early_leave_deduction_per_time', label: '早退单次扣款（元/次）', initial: String(row.early_leave_deduction_per_time || '0.00') },
      { key: 'missing_card_deduction_per_time', label: '缺卡单次扣款（元/次）', initial: String(row.missing_card_deduction_per_time || '0.00') },
      { key: 'social_security_personal', label: '个人社保月扣款（元）', initial: String(row.social_security_personal || '0.00') },
      { key: 'housing_fund_personal', label: '个人公积金月扣款（元）', initial: String(row.housing_fund_personal || '0.00') },
      { key: 'social_security_company', label: '企业承担社保（元/月）', initial: String(row.social_security_company || '0.00') },
      { key: 'housing_fund_company', label: '企业承担公积金（元/月）', initial: String(row.housing_fund_company || '0.00') },
      { key: 'other_fixed_deduction', label: '其他固定扣款（元）', initial: String(row.other_fixed_deduction || '0.00') },
      { key: 'effective_date', label: '生效日期', type: 'date', initial: row.effective_date || today() },
      { key: 'note', label: '调薪/配置说明（选填）', type: 'textarea', optional: true, initial: String(row.note || '') },
    ],
    prepare: data => ({ ...data, employee: row.employee }),
  }
}

function openTaxImport() {
  taxFile.value = null
  taxPreview.value = null
  taxBusy.value = false
  taxError.value = ''
  taxOpen.value = true
}

function onTaxFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  taxFile.value = input.files?.[0] || null
  taxPreview.value = null
  taxError.value = ''
  if (taxFile.value) previewTax()
}

async function previewTax(mapping?: Row) {
  if (!taxFile.value) return
  const file = taxFile.value
  taxBusy.value = true
  taxError.value = ''
  taxPreview.value = null
  try {
    const fd = new FormData()
    fd.append('month', month.value)
    fd.append('run_type', runType.value)
    fd.append('file', file)
    if (mapping) fd.append('mapping', JSON.stringify(mapping))
    const result = await write('/business/hr-payroll/import-tax/preview/', fd, requestKey())
    if (file === taxFile.value) taxPreview.value = result
  } catch (e) {
    if (file === taxFile.value) taxError.value = message(e)
  } finally {
    if (file === taxFile.value) taxBusy.value = false
  }
}

async function submitTaxImport() {
  if (!taxPreview.value) return
  taxBusy.value = true
  taxError.value = ''
  try {
    report.value = await write('/business/hr-payroll/import-tax/', { month: month.value, run_type: runType.value, token: taxPreview.value.token }, requestKey())
    taxOpen.value = false
    ElMessage.success(`${month.value} 当月个税已批量导入并重算实发。`)
    emit('changed')
  } catch (e) {
    taxError.value = message(e)
  } finally {
    taxBusy.value = false
  }
}

function onSaved() {
  emit('changed')
  reloadCurrent()
}

function statusTone(status: string) {
  if (status === 'paid') return 'tone-ok'
  if (status === 'finance_review' || status === 'pending_approval') return 'tone-warning'
  return 'tone-muted'
}

watch(() => props.revision, () => { reloadCurrent() })
watch(mode, () => { reloadCurrent() })
void loadPayroll()
</script>

<template>
  <section class="panel hr-pay" aria-label="薪资核算">
    <div class="hrp-header">
      <div>
        <h2>月度薪资核算与方案档案</h2>
        <p class="muted">
          按「月计薪基数 ÷ 当月应出勤天数」自动折算日薪、考勤扣款与 1.5/2/3 倍加班费；严格执行「人事核算 → 财务复核回填个税 → 管理员/授权总经理批准发放」三段流程。
        </p>
      </div>
      <div class="toolbar">
        <el-button :type="mode === 'payroll' ? 'primary' : 'default'" @click="mode = 'payroll'">月度工资表</el-button>
        <el-button :type="mode === 'profiles' ? 'primary' : 'default'" @click="mode = 'profiles'">员工薪资方案</el-button>
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />

    <template v-if="mode === 'payroll'">
      <div class="toolbar hrp-filters">
        <label class="hrp-field">
          <span>薪资月份</span>
          <input v-if="!narrow" v-model="month" type="month" required class="hrp-month-input" aria-label="薪资月份" @change="loadPayroll" />
          <ElDatePicker v-else v-model="month" type="month" value-format="YYYY-MM" format="YYYY年MM月" :clearable="false" aria-label="薪资月份" placeholder="选择月份" @change="loadPayroll" />
        </label>
        <label class="hrp-field">
          <span>发薪类型</span>
          <select v-model="runType" aria-label="发薪类型" class="hrp-month-input" @change="loadPayroll">
            <option value="monthly">月度工资</option>
            <option value="bonus">年终 / 专项奖金</option>
          </select>
        </label>
        <el-button :loading="busy" @click="loadPayroll">刷新</el-button>
        <el-button v-if="report?.permissions?.can_generate" type="primary" @click="openGenerate">
          {{ report.period.status === 'draft' ? '重新核算草稿' : runType === 'bonus' ? '生成奖金发放表' : '生成月度工资表' }}
        </el-button>
        <el-button v-if="report?.permissions?.can_submit" type="success" @click="openSubmitToFinance">提交财务复核</el-button>
        <el-button v-if="report?.permissions?.can_edit_finance" plain @click="exportPayroll('xlsx', 'pretax')">导出税前申报表</el-button>
        <el-button v-if="report?.permissions?.can_edit_finance" type="primary" plain @click="openTaxImport">批量导入个税</el-button>
        <el-button v-if="report?.permissions?.can_finance_confirm" type="success" @click="openFinanceConfirm">财务复核确认</el-button>
        <el-button v-if="report?.permissions?.can_approve_pay" type="success" @click="openApprovePay">批准并发放</el-button>
        <el-button v-if="report?.permissions?.can_reject" type="danger" plain @click="openReject">{{ report?.status === 'paid' ? '撤回更正' : '退回草稿' }}</el-button>
        <el-button :loading="exporting" :disabled="!report?.rows?.length" plain @click="exportPayroll('xlsx', 'bank')">导出银行代发单</el-button>
        <el-button :loading="exporting" :disabled="!report?.rows?.length" @click="exportPayroll('xlsx')">导出工资表 Excel</el-button>
        <el-button :loading="exporting" :disabled="!report?.rows?.length" @click="exportPayroll('csv')">导出 CSV</el-button>
      </div>

      <template v-if="report">
        <div class="hrp-status-bar">
          <span class="hrp-badge" :class="statusTone(report.period.status)">{{ report.period.status_label }}</span>
          <span v-if="!report.attendance_locked" class="record-secondary">
            提示：{{ report.month }} 企微考勤尚未锁定，请先在「企微考勤核对」完成核销并锁定考勤底表。
          </span>
          <span v-if="report.period.submitted_by_name" class="record-secondary">提交人：{{ report.period.submitted_by_name }}</span>
          <span v-if="report.period.finance_confirmed_by_name" class="record-secondary">财务复核：{{ report.period.finance_confirmed_by_name }}</span>
          <span v-if="report.period.approved_by_name" class="record-secondary">批准发放：{{ report.period.approved_by_name }}（发放日 {{ report.period.pay_date }}）</span>
          <span v-if="report.period.reject_reason" class="hrp-risk">上次退回原因：{{ report.period.reject_reason }}</span>
        </div>

        <div class="hrp-kpis" aria-label="月度薪资汇总指标">
          <div class="hrp-kpi"><span>发薪人数</span><strong>{{ report.totals.employee_count }} 人</strong><small>基于已锁定考勤底表</small></div>
          <div class="hrp-kpi"><span>税前应发合计</span><strong>¥ {{ money(report.totals.gross_pay_total) }}</strong><small>加班费 ¥{{ money(report.totals.overtime_pay_total) }} · 差补 ¥{{ money(report.totals.travel_allowance_total) }}</small></div>
          <div class="hrp-kpi"><span>考勤扣款合计</span><strong>-¥ {{ money(report.totals.attendance_deduction_total) }}</strong><small>事假/病假/旷工/违纪与微调</small></div>
          <div class="hrp-kpi"><span>个人五险一金（另列个税）</span><strong>¥ {{ money(Number(report.totals.social_security_total) + Number(report.totals.housing_fund_total)) }}</strong><small>当月个税 ¥ {{ money(report.totals.income_tax_total) }}</small></div>
          <div class="hrp-kpi is-net"><span>最终实发总额</span><strong>¥ {{ money(report.totals.net_pay_total) }}</strong><small>批准发放后向员工开放本人只读工资条</small></div>
          <div v-if="report.totals.employer_cost_total != null" class="hrp-kpi"><span>企业全口径人工成本</span><strong>¥ {{ money(report.totals.employer_cost_total) }}</strong><small>含企业社保 ¥{{ money(report.totals.social_security_company_total) }} · 企业公积金 ¥{{ money(report.totals.housing_fund_company_total) }}</small></div>
        </div>

        <p v-if="!report.rows.length" class="muted" role="status">
          {{ report.month }} 尚未生成月度工资表。请先确认已在「员工薪资方案」维护员工基数，并在「企微考勤核对」锁定本月考勤。
        </p>

        <BusinessTable v-else-if="!narrow" label="月度工资明细表" :data="report.rows" :numbered="true" stripe>
          <el-table-column label="员工" min-width="150">
            <template #default="{ row }">
              <strong>{{ row.employee_name }}</strong>
              <small class="record-secondary">{{ row.username }} · 应出勤 {{ row.scheduled_days }} 天</small>
              <small v-for="flag in row.review_flags || []" :key="flag" class="hrp-flag" role="note">⚠ {{ flag }}</small>
            </template>
          </el-table-column>
          <el-table-column label="基本+津贴+补贴" min-width="130" align="right">
            <template #default="{ row }">¥ {{ money(Number(row.base_salary) + Number(row.position_allowance) + Number(row.fixed_allowance)) }}</template>
          </el-table-column>
          <el-table-column label="绩效 / 补发" min-width="125" align="right">
            <template #default="{ row }">¥ {{ money(Number(row.performance_pay) + Number(row.other_addition)) }}</template>
          </el-table-column>
          <el-table-column label="加班费 / 差补" min-width="135" align="right">
            <template #default="{ row }">¥ {{ money(row.overtime_pay) }} / ¥ {{ money(row.travel_allowance) }}</template>
          </el-table-column>
          <el-table-column label="考勤扣款" width="105" align="right">
            <template #default="{ row }">-¥ {{ money(row.attendance_deduction) }}</template>
          </el-table-column>
          <el-table-column label="税前应发" width="115" align="right">
            <template #default="{ row }"><strong>¥ {{ money(row.gross_pay) }}</strong></template>
          </el-table-column>
          <el-table-column label="社保+公积金" width="112" align="right">
            <template #default="{ row }">-¥ {{ money(Number(row.social_security_personal) + Number(row.housing_fund_personal)) }}</template>
          </el-table-column>
          <el-table-column label="个税 / 其他扣" width="120" align="right">
            <template #default="{ row }">-¥ {{ money(Number(row.income_tax) + Number(row.other_deduction)) }}</template>
          </el-table-column>
          <el-table-column label="实发工资" width="120" align="right">
            <template #default="{ row }"><strong class="hrp-net">¥ {{ money(row.net_pay) }}</strong></template>
          </el-table-column>
          <el-table-column label="企业全口径" width="120" align="right">
            <template #default="{ row }">¥ {{ money(row.employer_cost) }}</template>
          </el-table-column>
          <el-table-column label="操作" width="160" fixed="right">
            <template #default="{ row }">
              <div class="hrp-actions">
                <el-button size="small" text type="primary" @click="detailItem = row">明细</el-button>
                <el-button v-if="report.permissions.can_edit_hr" size="small" plain @click="openEditPayrollItem(row)">调整绩效</el-button>
                <el-button v-if="report.permissions.can_edit_finance" size="small" type="primary" plain @click="openEditPayrollItem(row)">填个税</el-button>
              </div>
            </template>
          </el-table-column>
        </BusinessTable>

        <ul v-else class="hrp-cards" aria-label="月度工资明细">
          <li v-for="row in report.rows" :key="row.id" class="hrp-card">
            <div class="hrp-card-top">
              <strong>{{ row.employee_name }}（{{ row.username }}）</strong>
              <strong class="hrp-net">实发 ¥ {{ money(row.net_pay) }}</strong>
            </div>
            <p class="record-secondary">应出勤 {{ row.scheduled_days }} 天（日薪 ¥{{ money(row.daily_wage) }}）· 税前 ¥{{ money(row.gross_pay) }}</p>
            <p v-for="flag in row.review_flags || []" :key="flag" class="hrp-flag" role="note">⚠ {{ flag }}</p>
            <p class="record-secondary">加班费 ¥{{ money(row.overtime_pay) }} · 差补 ¥{{ money(row.travel_allowance) }} · 考勤扣 -¥{{ money(row.attendance_deduction) }} · 个税 -¥{{ money(row.income_tax) }}</p>
            <div class="hrp-actions">
              <el-button size="small" @click="detailItem = row">明细</el-button>
              <el-button v-if="report.permissions.can_edit_hr" size="small" plain @click="openEditPayrollItem(row)">调整绩效</el-button>
              <el-button v-if="report.permissions.can_edit_finance" size="small" type="primary" plain @click="openEditPayrollItem(row)">填个税</el-button>
            </div>
          </li>
        </ul>
      </template>
    </template>

    <template v-else>
      <div class="toolbar">
        <span class="record-secondary">
          已配置薪资方案：<strong>{{ profiles?.configured_count || 0 }} / {{ profiles?.total_count || 0 }}</strong> 人（每次调薪永久留存审计记录，不影响历史已发放工资条）
        </span>
        <el-button :loading="busy" @click="loadProfiles">刷新</el-button>
      </div>
      <BusinessTable v-if="profiles?.rows?.length && !narrow" label="员工薪资方案表" :data="profiles.rows" :numbered="true" stripe>
        <el-table-column label="员工" min-width="145">
          <template #default="{ row }">
            <strong>{{ row.employee_name }}</strong>
            <small class="record-secondary">{{ row.username }} · {{ row.role_labels }}</small>
          </template>
        </el-table-column>
        <el-table-column label="基本 / 岗位 / 固定补贴" min-width="195" align="right">
          <template #default="{ row }">¥{{ money(row.base_salary) }} / ¥{{ money(row.position_allowance) }} / ¥{{ money(row.fixed_allowance) }}</template>
        </el-table-column>
        <el-table-column label="绩效基数" width="110" align="right">
          <template #default="{ row }">¥ {{ money(row.performance_base) }}</template>
        </el-table-column>
        <el-table-column label="出差日补 / 病假扣%" width="145" align="right">
          <template #default="{ row }">¥{{ money(row.travel_allowance_per_day) }} / {{ row.sick_leave_deduction_rate }}%</template>
        </el-table-column>
        <el-table-column label="个人 / 企业社保公积金" min-width="180" align="right">
          <template #default="{ row }">
            <span>个人 ¥{{ money(row.social_security_personal) }} / ¥{{ money(row.housing_fund_personal) }}</span>
            <small class="record-secondary">企业 ¥{{ money(row.social_security_company) }} / ¥{{ money(row.housing_fund_company) }}</small>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <span class="hrp-badge" :class="row.configured ? 'tone-ok' : 'tone-warning'">{{ row.configured ? '已配置' : '未配置' }}</span>
          </template>
        </el-table-column>
        <el-table-column v-if="profiles.can_edit" label="操作" width="110" fixed="right">
          <template #default="{ row }">
            <el-button size="small" type="primary" plain @click="openEditProfile(row)">{{ row.configured ? '调薪配置' : '配置薪资' }}</el-button>
          </template>
        </el-table-column>
      </BusinessTable>
      <ul v-else-if="profiles?.rows?.length" class="hrp-cards" aria-label="员工薪资方案明细">
        <li v-for="row in profiles.rows" :key="row.employee" class="hrp-card">
          <div class="hrp-card-top">
            <strong>{{ row.employee_name }}（{{ row.username }}）</strong>
            <span class="hrp-badge" :class="row.configured ? 'tone-ok' : 'tone-warning'">{{ row.configured ? '已配置' : '未配置' }}</span>
          </div>
          <p class="record-secondary">基本 ¥{{ money(row.base_salary) }} · 岗位 ¥{{ money(row.position_allowance) }} · 补贴 ¥{{ money(row.fixed_allowance) }} · 绩效 ¥{{ money(row.performance_base) }}</p>
          <p class="record-secondary">出差日补 ¥{{ money(row.travel_allowance_per_day) }} · 社保 ¥{{ money(row.social_security_personal) }} · 公积金 ¥{{ money(row.housing_fund_personal) }}</p>
          <el-button v-if="profiles.can_edit" size="small" type="primary" plain @click="openEditProfile(row)">{{ row.configured ? '调薪配置' : '配置薪资' }}</el-button>
        </li>
      </ul>
    </template>

    <el-dialog v-if="detailItem" :model-value="true" class="transfer-dialog" :title="`${detailItem.month} 薪资核算明细 · ${detailItem.employee_name}`" width="min(680px, 94vw)" append-to-body @close="detailItem = null">
      <dl class="hrp-detail-grid">
        <div><dt>当月应出勤 / 实出勤</dt><dd>{{ detailItem.scheduled_days }} / {{ detailItem.actual_days }} 天</dd></div>
        <div><dt>折算日薪 / 加班时薪基数</dt><dd>¥ {{ money(detailItem.daily_wage) }} / ¥ {{ money(detailItem.overtime_hourly_wage) }}</dd></div>
        <div><dt>基本工资 + 岗位津贴 + 固定补贴</dt><dd>¥ {{ money(detailItem.base_salary) }} + ¥ {{ money(detailItem.position_allowance) }} + ¥ {{ money(detailItem.fixed_allowance) }}</dd></div>
        <div><dt>绩效 + 其他补发</dt><dd>¥ {{ money(detailItem.performance_pay) }} + ¥ {{ money(detailItem.other_addition) }}</dd></div>
        <div><dt>加班费（1.5x {{ detailItem.overtime_workday_hours }}h / 2x {{ detailItem.overtime_weekend_hours }}h / 3x {{ detailItem.overtime_holiday_hours }}h）</dt><dd>¥ {{ money(detailItem.overtime_pay) }}</dd></div>
        <div><dt>出差补贴（{{ detailItem.business_trip_days }} 天）</dt><dd>¥ {{ money(detailItem.travel_allowance) }}</dd></div>
        <div><dt>事假扣款（{{ detailItem.personal_leave_days }} 天）</dt><dd>-¥ {{ money(detailItem.personal_leave_deduction) }}</dd></div>
        <div><dt>病假扣款（{{ detailItem.sick_leave_days }} 天）</dt><dd>-¥ {{ money(detailItem.sick_leave_deduction) }}</dd></div>
        <div><dt>旷工扣款（{{ detailItem.effective_absent_days }} 天）</dt><dd>-¥ {{ money(detailItem.absent_deduction) }}</dd></div>
        <div><dt>迟到/早退/缺卡违纪扣款</dt><dd>-¥ {{ money(detailItem.violation_deduction) }}</dd></div>
        <div><dt>考勤手工微调</dt><dd>¥ {{ money(detailItem.attendance_adjustment) }}</dd></div>
        <div><dt>税前应发合计</dt><dd><strong>¥ {{ money(detailItem.gross_pay) }}</strong></dd></div>
        <div><dt>个人社保 / 公积金</dt><dd>-¥ {{ money(detailItem.social_security_personal) }} / -¥ {{ money(detailItem.housing_fund_personal) }}</dd></div>
        <div><dt>个人所得税 / 其他扣款</dt><dd>-¥ {{ money(detailItem.income_tax) }} / -¥ {{ money(detailItem.other_deduction) }}</dd></div>
        <div class="wide"><dt>实发工资</dt><dd><strong class="hrp-net-lg">¥ {{ money(detailItem.net_pay) }}</strong></dd></div>
        <div v-if="detailItem.adjustment_note" class="wide"><dt>备注说明</dt><dd>{{ detailItem.adjustment_note }}</dd></div>
      </dl>
      <template #footer><el-button @click="detailItem = null">关闭</el-button></template>
    </el-dialog>

    <el-dialog v-model="taxOpen" class="action-dialog" :title="`批量导入 ${month} 当月个人所得税`" width="min(720px, 95vw)" append-to-body>
      <div class="hrp-tax-body">
        <el-alert type="info" :closable="false" show-icon title="请先点击「导出税前申报表」交给自然人电子税务局算税，将算出的当月个税填回「当月个税」列后在此上传（支持 XLSX/CSV）；管理员启用 AI 识别后，也可以直接上传税务系统导出的明细。" />
        <label class="hrp-file-field">
          <span>选择个税文件</span>
          <input type="file" accept=".xlsx,.xls,.csv,.txt,.pdf,.docx,.jpg,.jpeg,.png" :disabled="taxBusy" aria-label="选择个税文件" @change="onTaxFileChange" />
        </label>
        <el-alert v-if="taxError" :title="taxError" type="error" :closable="false" show-icon role="alert" />
        <p v-if="taxBusy && !taxPreview" role="status">正在读取文件…</p>
        <template v-if="taxPreview">
          <ImportColumns v-if="taxPreview.recognized" :recognized="taxPreview.recognized" :busy="taxBusy" @submit="previewTax" />
          <div class="hrp-tax-preview" aria-label="个税导入预览">
            <p><strong>共 {{ taxPreview.count }} 人，个税合计 ¥ {{ money(taxPreview.total) }}</strong>。确认前请核对这是当月应扣的个税，不是累计数。</p>
            <ul><li v-for="row in taxPreview.rows" :key="row.line">{{ row.employee }}：¥ {{ money(row.income_tax) }}</li></ul>
          </div>
        </template>
      </div>
      <template #footer>
        <el-button :disabled="taxBusy" @click="taxOpen = false">取消</el-button>
        <el-button type="primary" :loading="taxBusy" :disabled="!taxPreview" @click="submitTaxImport">确认导入并重算实发</el-button>
      </template>
    </el-dialog>

    <ActionDialog :command="command" @close="command = null" @saved="onSaved" />
  </section>
</template>

<style scoped>
.hr-pay { display: flex; flex-direction: column; gap: 14px; }
.hrp-header { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.hrp-header h2 { margin: 0 0 4px; }
.hrp-header p { margin: 0; font-size: 13px; line-height: 1.5; }
.hrp-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.hrp-field { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--ink-3); }
.hrp-field > span { white-space: nowrap; }
.hrp-month-input { width: 155px; max-width: none; }
.hrp-status-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.hrp-tax-preview { max-height: 260px; overflow-y: auto; font-size: 13px; }
.hrp-tax-preview ul { margin: 6px 0 0; padding-left: 18px; }
.hrp-badge { display: inline-flex; padding: 2px 8px; border-radius: 5px; font-size: 12px; font-weight: 500; white-space: nowrap; }
.hrp-badge.tone-ok { background: var(--ok-wash); color: var(--ok); }
.hrp-badge.tone-warning { background: var(--warn-wash); color: var(--warn); }
.hrp-badge.tone-muted { background: var(--line-2); color: var(--ink-4); }
.hrp-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 10px; }
.hrp-kpi { display: flex; flex-direction: column; gap: 4px; padding: 12px 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); }
.hrp-kpi.is-net { border-color: var(--ok); background: var(--ok-wash); }
.hrp-kpi span { font-size: 12px; color: var(--ink-4); }
.hrp-kpi strong { font-size: 19px; font-variant-numeric: tabular-nums; color: var(--brand-ink); }
.hrp-kpi.is-net strong { color: var(--ok); }
.hrp-kpi small { font-size: 12px; color: var(--ink-4); }
.hrp-net { color: var(--ok); font-variant-numeric: tabular-nums; }
.hrp-net-lg { color: var(--ok); font-size: 20px; font-variant-numeric: tabular-nums; }
.hrp-risk { color: var(--risk); font-size: 12px; }
.hrp-actions { display: inline-flex; gap: 6px; flex-wrap: wrap; }
.hrp-cards { list-style: none; padding: 0; margin: 0; display: grid; gap: 10px; }
.hrp-card { padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
.hrp-card-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.hrp-detail-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 16px; margin: 0; }
.hrp-detail-grid .wide { grid-column: 1 / -1; padding-top: 8px; border-top: 1px solid var(--line-2); }
.hrp-detail-grid dt { font-size: 12px; color: var(--ink-4); margin-bottom: 3px; }
.hrp-detail-grid dd { margin: 0; font-size: 14px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.hrp-tax-body { display: flex; flex-direction: column; gap: 12px; }
.hrp-file-field { display: flex; flex-direction: column; gap: 6px; font-size: 13px; }
@media (max-width: 600px) {
  .hrp-kpis { grid-template-columns: 1fr; }
  .hrp-field { flex-direction: column; align-items: stretch; width: 100%; }
  .hrp-field :deep(.el-date-editor) { width: 100%; }
  .hrp-field :deep(.el-date-editor .el-input__wrapper) { min-height: 40px; }
  .hrp-field :deep(.el-date-editor input) { border: 0; box-shadow: none; padding: 0; min-height: 0; max-width: none; background: transparent; }
  .hrp-detail-grid { grid-template-columns: 1fr; }
}
.hrp-flag { display: block; margin-top: 4px; color: var(--el-color-warning-dark-2, #b45309); font-size: 12px; line-height: 1.5; }
</style>
