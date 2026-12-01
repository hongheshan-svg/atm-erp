<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { read } from '../api'
import { today } from '../forms'
import { useNarrow } from '../utils/media'
import { money } from '../utils/money'
import { printFileName } from '../utils/print'
import { message } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'

const props = defineProps<{ revision?: number }>()
const narrow = useNarrow()

const year = ref(Number(today().slice(0, 4)))
const data = ref<Row | null>(null)
const busy = ref(false)
const error = ref('')
const detailPayslip = ref<Row | null>(null)

const yearOptions = Array.from({ length: 5 }, (_, idx) => Number(today().slice(0, 4)) - 2 + idx)

let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const result = await read('/business/hr/my-overview/', { year: year.value })
    if (current === generation) data.value = result
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

function printPayslip() {
  const slip = detailPayslip.value
  if (!slip) return
  const prevTitle = document.title
  document.title = printFileName('个人工资条', slip.employee_name, slip.month) || prevTitle
  document.body.dataset.printMode = 'payslip'
  const cleanup = () => {
    delete document.body.dataset.printMode
    document.title = prevTitle
    window.removeEventListener('afterprint', cleanup)
  }
  window.addEventListener('afterprint', cleanup)
  window.print()
  setTimeout(cleanup, 1500)
}

watch(() => props.revision, () => { void load() })
watch(year, () => { void load() })
void load()
</script>

<template>
  <section class="panel hr-my" aria-label="我的假期与工资条">
    <div class="hrm-header">
      <div>
        <h2>我的假期与工资条</h2>
        <p class="muted">
          请假、出差、外出与加班审批统一在企业微信办理；月度考勤导入 ERP 后，此处实时汇总您的年假剩余额度、调休余额与已发放个人工资条。
        </p>
      </div>
      <div class="toolbar">
        <label class="hrm-year">
          <span>年度</span>
          <select v-model.number="year" aria-label="选择查询年度">
            <option v-for="y in yearOptions" :key="y" :value="y">{{ y }} 年</option>
          </select>
        </label>
        <el-button :loading="busy" @click="load">刷新</el-button>
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="busy && !data" role="status">正在加载个人假期额度与工资条…</p>

    <template v-if="data">
      <div v-if="data.quota" class="hrm-kpis" aria-label="个人假期额度概览">
        <div class="hrm-kpi" :class="{ 'is-danger': data.quota.annual_overdrawn }">
          <span>{{ data.year }} 年剩余年假</span>
          <strong>{{ data.quota.annual_remaining_days }} 天</strong>
          <small>
            总额 {{ data.quota.annual_entitled_days }} 天（当年 {{ data.quota.annual_days }} + 结转 {{ data.quota.carryover_days }}）· 已休 {{ data.quota.annual_used_days }} 天
          </small>
        </div>
        <div class="hrm-kpi" :class="{ 'is-danger': data.quota.comp_overdrawn }">
          <span>当前可用调休</span>
          <strong>{{ data.quota.comp_available_hours }} 小时</strong>
          <small>
            折合 {{ data.quota.comp_available_days }} 天 · 期初/调账 {{ data.quota.comp_adjustment_hours }}h + 企微转入 {{ data.quota.comp_earned_hours }}h - 已休 {{ data.quota.comp_used_hours }}h
          </small>
        </div>
        <div class="hrm-kpi">
          <span>已发放工资条</span>
          <strong>{{ data.payslips?.length ?? 0 }} 期</strong>
          <small>仅展示管理员/授权总经理已批准发放的个人工资条</small>
        </div>
        <div class="hrm-kpi">
          <span>已同步企微考勤</span>
          <strong>{{ data.attendance_records?.length ?? 0 }} 期</strong>
          <small>按月汇总企微打卡、假勤与加班核对结果</small>
        </div>
      </div>

      <section class="hrm-section" aria-label="我的工资条">
        <h3>我的工资条</h3>
        <p v-if="!data.payslips?.length" class="muted">暂无已发放的月度工资条；财务复核并由管理员/总经理批准发放后将自动展示。</p>
        <BusinessTable v-else-if="!narrow" label="个人工资条列表" :data="data.payslips" stripe>
          <el-table-column prop="month" label="薪资月份" width="110" />
          <el-table-column prop="pay_date" label="发放日期" width="118" />
          <el-table-column label="税前应发" min-width="115" align="right">
            <template #default="{ row }">¥ {{ money(row.gross_pay) }}</template>
          </el-table-column>
          <el-table-column label="加班费 / 差补" min-width="145" align="right">
            <template #default="{ row }">¥ {{ money(row.overtime_pay) }} / ¥ {{ money(row.travel_allowance) }}</template>
          </el-table-column>
          <el-table-column label="考勤扣款" min-width="105" align="right">
            <template #default="{ row }">-¥ {{ money(row.attendance_deduction) }}</template>
          </el-table-column>
          <el-table-column label="五险一金 / 个税" min-width="155" align="right">
            <template #default="{ row }">
              ¥ {{ money(Number(row.social_security_personal) + Number(row.housing_fund_personal)) }} / ¥ {{ money(row.income_tax) }}
            </template>
          </el-table-column>
          <el-table-column label="实发工资" min-width="120" align="right">
            <template #default="{ row }"><strong class="hrm-net">¥ {{ money(row.net_pay) }}</strong></template>
          </el-table-column>
          <el-table-column label="操作" width="110" fixed="right">
            <template #default="{ row }">
              <el-button size="small" type="primary" plain @click="detailPayslip = row">查看明细</el-button>
            </template>
          </el-table-column>
        </BusinessTable>
        <ul v-else class="hrm-cards" aria-label="个人工资条明细">
          <li v-for="row in data.payslips" :key="row.id" class="hrm-card">
            <div class="hrm-card-top">
              <strong>{{ row.month }} 工资条</strong>
              <strong class="hrm-net">实发 ¥ {{ money(row.net_pay) }}</strong>
            </div>
            <p class="record-secondary">发放日期：{{ row.pay_date || '—' }} · 税前 ¥ {{ money(row.gross_pay) }}</p>
            <p class="record-secondary">加班费 ¥ {{ money(row.overtime_pay) }} · 差补 ¥ {{ money(row.travel_allowance) }} · 个税 ¥ {{ money(row.income_tax) }}</p>
            <el-button size="small" type="primary" plain @click="detailPayslip = row">查看明细</el-button>
          </li>
        </ul>
      </section>

      <section class="hrm-section" aria-label="我的企微考勤记录">
        <h3>我的企微考勤记录</h3>
        <p v-if="!data.attendance_records?.length" class="muted">暂无已导入的企微月度考勤记录。</p>
        <BusinessTable v-else-if="!narrow" label="个人企微考勤表" :data="data.attendance_records" stripe>
          <el-table-column prop="month" label="月份" width="100" />
          <el-table-column label="出勤（实/应）" min-width="120" align="right">
            <template #default="{ row }">{{ row.actual_days }} / {{ row.scheduled_days }} 天</template>
          </el-table-column>
          <el-table-column label="请假明细（天）" min-width="200">
            <template #default="{ row }">
              年 {{ row.annual_leave_days }} · 事 {{ row.personal_leave_days }} · 病 {{ row.sick_leave_days }} · 调 {{ row.comp_leave_days }}
            </template>
          </el-table-column>
          <el-table-column label="出差 / 外出" min-width="115" align="right">
            <template #default="{ row }">{{ row.business_trip_days }} / {{ row.outing_days }} 天</template>
          </el-table-column>
          <el-table-column label="加班费 / 转调休" min-width="150" align="right">
            <template #default="{ row }">{{ row.overtime_pay_hours }}h / {{ row.overtime_comp_hours }}h</template>
          </el-table-column>
          <el-table-column label="异常（旷/缺/迟/早）" min-width="165">
            <template #default="{ row }">
              旷 {{ row.effective_absent_days }}天 · 缺 {{ row.effective_missing_cards }} · 迟 {{ row.effective_late_count }} · 早 {{ row.effective_early_leave_count }}
            </template>
          </el-table-column>
          <el-table-column prop="review_status_label" label="核对状态" width="115" />
        </BusinessTable>
        <ul v-else class="hrm-cards" aria-label="个人企微考勤明细">
          <li v-for="row in data.attendance_records" :key="row.id" class="hrm-card">
            <div class="hrm-card-top">
              <strong>{{ row.month }}</strong>
              <span class="record-secondary">{{ row.review_status_label }}</span>
            </div>
            <p class="record-secondary">出勤 {{ row.actual_days }} / {{ row.scheduled_days }} 天 · 出差 {{ row.business_trip_days }} 天 · 外出 {{ row.outing_days }} 天</p>
            <p class="record-secondary">请假：年 {{ row.annual_leave_days }} · 事 {{ row.personal_leave_days }} · 病 {{ row.sick_leave_days }} · 调 {{ row.comp_leave_days }} 天</p>
            <p class="record-secondary">加班：算费 {{ row.overtime_pay_hours }}h · 转调休 {{ row.overtime_comp_hours }}h</p>
          </li>
        </ul>
      </section>

      <section v-if="data.comp_adjustments?.length" class="hrm-section" aria-label="本人调休调账记录">
        <h3>调休期初与调账记录</h3>
        <ul class="hrm-adj-list">
          <li v-for="item in data.comp_adjustments" :key="item.id">
            <strong>{{ item.effective_date }} · {{ item.kind_label }} {{ Number(item.hours) > 0 ? `+${item.hours}` : item.hours }} 小时</strong>
            <span class="record-secondary">{{ item.reason }}（操作人：{{ item.created_by_name || '系统' }}）</span>
          </li>
        </ul>
      </section>
    </template>

    <el-dialog
      v-if="detailPayslip"
      :model-value="true"
      class="transfer-dialog"
      :title="`${detailPayslip.month} 个人工资条 · ${detailPayslip.employee_name}`"
      width="min(680px, 94vw)"
      append-to-body
      @close="detailPayslip = null"
    >
      <dl class="hrm-slip-grid">
        <div><dt>薪资月份</dt><dd>{{ detailPayslip.month }}</dd></div>
        <div><dt>发放日期</dt><dd>{{ detailPayslip.pay_date || '—' }}</dd></div>
        <div><dt>当月应出勤 / 实出勤</dt><dd>{{ detailPayslip.scheduled_days }} / {{ detailPayslip.actual_days }} 天</dd></div>
        <div><dt>折算日薪 / 加班时薪基数</dt><dd>¥ {{ money(detailPayslip.daily_wage) }} / ¥ {{ money(detailPayslip.overtime_hourly_wage) }}</dd></div>
        <div><dt>基本工资</dt><dd>¥ {{ money(detailPayslip.base_salary) }}</dd></div>
        <div><dt>岗位津贴</dt><dd>¥ {{ money(detailPayslip.position_allowance) }}</dd></div>
        <div><dt>固定补贴</dt><dd>¥ {{ money(detailPayslip.fixed_allowance) }}</dd></div>
        <div><dt>绩效工资</dt><dd>¥ {{ money(detailPayslip.performance_pay) }}</dd></div>
        <div><dt>加班费（1.5x {{ detailPayslip.overtime_workday_hours }}h / 2x {{ detailPayslip.overtime_weekend_hours }}h / 3x {{ detailPayslip.overtime_holiday_hours }}h）</dt><dd>¥ {{ money(detailPayslip.overtime_pay) }}</dd></div>
        <div><dt>出差补贴（{{ detailPayslip.business_trip_days }} 天）</dt><dd>¥ {{ money(detailPayslip.travel_allowance) }}</dd></div>
        <div><dt>其他补发 / 奖金</dt><dd>¥ {{ money(detailPayslip.other_addition) }}</dd></div>
        <div><dt>考勤扣款合计（事假/病假/旷工/违纪/微调）</dt><dd>-¥ {{ money(detailPayslip.attendance_deduction) }}</dd></div>
        <div class="wide"><dt>税前应发合计</dt><dd><strong>¥ {{ money(detailPayslip.gross_pay) }}</strong></dd></div>
        <div><dt>个人社保扣款</dt><dd>-¥ {{ money(detailPayslip.social_security_personal) }}</dd></div>
        <div><dt>个人公积金扣款</dt><dd>-¥ {{ money(detailPayslip.housing_fund_personal) }}</dd></div>
        <div><dt>当月个人所得税</dt><dd>-¥ {{ money(detailPayslip.income_tax) }}</dd></div>
        <div><dt>其他扣款</dt><dd>-¥ {{ money(detailPayslip.other_deduction) }}</dd></div>
        <div class="wide"><dt>实发工资</dt><dd><strong class="hrm-net-lg">¥ {{ money(detailPayslip.net_pay) }}</strong></dd></div>
        <div v-if="detailPayslip.adjustment_note" class="wide"><dt>核算备注</dt><dd>{{ detailPayslip.adjustment_note }}</dd></div>
      </dl>
      <template #footer>
        <el-button @click="printPayslip">打印工资条</el-button>
        <el-button type="primary" @click="detailPayslip = null">关闭</el-button>
      </template>
    </el-dialog>

    <Teleport to="body">
      <div v-if="detailPayslip" class="payslip-print-sheet" aria-hidden="true">
        <h1>个人工资条（{{ detailPayslip.month }}）</h1>
        <p class="payslip-print-meta">
          员工：{{ detailPayslip.employee_name }} · 发放日期：{{ detailPayslip.pay_date || '—' }} · 应出勤/实出勤：{{ detailPayslip.scheduled_days }} / {{ detailPayslip.actual_days }} 天
        </p>
        <table class="payslip-print-table">
          <tbody>
            <tr><th>基本工资</th><td>¥ {{ money(detailPayslip.base_salary) }}</td><th>岗位津贴</th><td>¥ {{ money(detailPayslip.position_allowance) }}</td></tr>
            <tr><th>固定补贴</th><td>¥ {{ money(detailPayslip.fixed_allowance) }}</td><th>绩效工资</th><td>¥ {{ money(detailPayslip.performance_pay) }}</td></tr>
            <tr><th>加班费</th><td>¥ {{ money(detailPayslip.overtime_pay) }}</td><th>出差补贴</th><td>¥ {{ money(detailPayslip.travel_allowance) }}</td></tr>
            <tr><th>其他补发/奖金</th><td>¥ {{ money(detailPayslip.other_addition) }}</td><th>考勤扣款</th><td>-¥ {{ money(detailPayslip.attendance_deduction) }}</td></tr>
            <tr class="payslip-print-total"><th>税前应发合计</th><td colspan="3">¥ {{ money(detailPayslip.gross_pay) }}</td></tr>
            <tr><th>个人社保</th><td>-¥ {{ money(detailPayslip.social_security_personal) }}</td><th>个人公积金</th><td>-¥ {{ money(detailPayslip.housing_fund_personal) }}</td></tr>
            <tr><th>当月个税</th><td>-¥ {{ money(detailPayslip.income_tax) }}</td><th>其他扣款</th><td>-¥ {{ money(detailPayslip.other_deduction) }}</td></tr>
            <tr class="payslip-print-total"><th>实发工资</th><td colspan="3">¥ {{ money(detailPayslip.net_pay) }}</td></tr>
            <tr v-if="detailPayslip.adjustment_note"><th>核算备注</th><td colspan="3">{{ detailPayslip.adjustment_note }}</td></tr>
          </tbody>
        </table>
      </div>
    </Teleport>
  </section>
</template>

<style scoped>
.hr-my { display: flex; flex-direction: column; gap: 18px; }
.hrm-header { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.hrm-header h2 { margin: 0 0 4px; }
.hrm-header p { margin: 0; font-size: 13px; line-height: 1.5; }
.hrm-year { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--ink-3); }
.hrm-year select { width: auto; min-width: 100px; }
.hrm-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; }
.hrm-kpi { display: flex; flex-direction: column; gap: 4px; padding: 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); }
.hrm-kpi.is-danger { border-color: var(--risk); background: var(--risk-wash); }
.hrm-kpi span { font-size: 12px; color: var(--ink-4); }
.hrm-kpi strong { font-size: 22px; font-variant-numeric: tabular-nums; color: var(--brand-ink); }
.hrm-kpi.is-danger strong { color: var(--risk); }
.hrm-kpi small { font-size: 12px; color: var(--ink-4); line-height: 1.45; }
.hrm-section { display: flex; flex-direction: column; gap: 10px; }
.hrm-section h3 { margin: 0; font-size: 16px; }
.hrm-net { color: var(--ok); font-variant-numeric: tabular-nums; }
.hrm-net-lg { color: var(--ok); font-size: 20px; font-variant-numeric: tabular-nums; }
.hrm-cards { list-style: none; padding: 0; margin: 0; display: grid; gap: 10px; }
.hrm-card { padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
.hrm-card-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.hrm-adj-list { list-style: none; padding: 0; margin: 0; display: grid; gap: 8px; }
.hrm-adj-list li { display: flex; flex-direction: column; gap: 2px; padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; }
.hrm-slip-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 16px; margin: 0; }
.hrm-slip-grid .wide { grid-column: 1 / -1; padding-top: 8px; border-top: 1px solid var(--line-2); }
.hrm-slip-grid dt { font-size: 12px; color: var(--ink-4); margin-bottom: 3px; }
.hrm-slip-grid dd { margin: 0; font-size: 14px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
@media (max-width: 600px) {
  .hrm-kpis { grid-template-columns: 1fr; }
  .hrm-slip-grid { grid-template-columns: 1fr; }
}
</style>

<style>
.payslip-print-sheet { display: none; }
@media print {
  body[data-print-mode='payslip'] > :not(.payslip-print-sheet) { display: none !important; }
  body[data-print-mode='payslip'] .payslip-print-sheet {
    display: block !important;
    padding: 16mm 14mm;
    color: #0f172a;
    background: #fff;
    font-size: 13px;
  }
  .payslip-print-sheet h1 { margin: 0 0 8px; font-size: 18px; text-align: center; }
  .payslip-print-meta { margin: 0 0 12px; text-align: center; font-size: 12px; color: #475569; }
  .payslip-print-table { width: 100%; border-collapse: collapse; }
  .payslip-print-table th, .payslip-print-table td {
    border: 1px solid #cbd5e1;
    padding: 6px 10px;
    text-align: left;
  }
  .payslip-print-table th { background: #f8fafc; width: 22%; font-weight: 600; }
  .payslip-print-table td { font-variant-numeric: tabular-nums; }
  .payslip-print-total th, .payslip-print-total td { font-weight: 700; background: #f1f5f9; }
}
</style>
