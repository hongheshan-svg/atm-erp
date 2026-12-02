<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElDatePicker, ElMessage } from 'element-plus'
import { download, read, write } from '../api'
import { today } from '../forms'
import { can, operations } from '../session'
import { pageSize } from '../pagination'
import { useNarrow } from '../utils/media'
import { dateTimeText } from '../utils/datetime'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'
import { canDeleteRecords } from '../modules/deletions'
import {
  durationText,
  hrCategories,
  hrHalves,
  hrLeaveTypes,
  hrStatuses,
  hrTransports,
  previewDays,
  statusTone,
  timeRangeText,
} from '../modules/hr'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import AttachmentDialog from './AttachmentDialog.vue'
import BusinessTable from './BusinessTable.vue'
import ListPagination from './ListPagination.vue'
import RecordDeletionDialog from './RecordDeletionDialog.vue'
import RemoteSelect from './RemoteSelect.vue'

const props = defineProps<{ scope: 'mine' | 'to_approve' | 'all'; revision?: number }>()
const emit = defineEmits<{ changed: [] }>()

const route = useRoute()
const router = useRouter()
const narrow = useNarrow()
const canSelectProject = computed(() => operations())
const canDelete = computed(() => props.scope === 'all' && canDeleteRecords('hr-requests'))
const activeProjectOnly = (row: Row) => ['active', 'delivering', 'warranty'].includes(String(row.status))

const sectionTitle = computed(() =>
  props.scope === 'mine' ? '我的申请' : props.scope === 'to_approve' ? '待我审批' : '全部台账',
)
const sectionHint = computed(() => {
  if (props.scope === 'mine') {
    return '支持请假、出差、外出与加班申请；可先存草稿再提交，或直接提交审批。已批准申请支持提前返岗销假与整单取消，可上传证明与车票附件。'
  }
  if (props.scope === 'to_approve') {
    return '列出指定由您审批（及人事行政/管理员全局可审）的待处理申请；申请人不可自批，管理员例外审批须填写原因。'
  }
  return '按岗位范围查看人力行政申请记录，支持按类型、状态、月份筛选与导出；出差关联项目后，财务可在已批准记录中快捷登记差旅费用。'
})

const category = ref('')
const status = ref('')
const month = ref('')
const search = ref('')
const page = ref(1)
const count = ref(0)
const rows = ref<Row[]>([])
const busy = ref(false)
const exporting = ref(false)
const error = ref('')
const mySummary = ref<Row | null>(null)
const approvers = ref<Row[]>([])

const formOpen = ref(false)
const editingId = ref<number | null>(null)
const formBusy = ref(false)
const formError = ref('')
let formKey = requestKey()

const form = reactive({
  category: 'leave',
  leave_type: 'annual',
  start_date: today(),
  start_half: 'am',
  end_date: today(),
  end_half: 'pm',
  duration_hours: '',
  destination: '',
  transport: 'train',
  estimated_cost: '',
  project: '' as string | number,
  approver: '' as string | number,
  reason: '',
  handover_note: '',
})

const computedDays = computed(() => previewDays(form.start_date, form.start_half, form.end_date, form.end_half))
const command = ref<Command | null>(null)
const attachmentRow = ref<Row | null>(null)
const detailRow = ref<Row | null>(null)
const deletingRows = ref<Row[] | null>(null)
const deletionHistory = ref(false)

let generation = 0
onBeforeUnmount(() => { generation++ })

watch(
  () => [
    form.category,
    form.leave_type,
    form.start_date,
    form.start_half,
    form.end_date,
    form.end_half,
    form.duration_hours,
    form.destination,
    form.transport,
    form.estimated_cost,
    form.project,
    form.approver,
    form.reason,
    form.handover_note,
  ],
  () => { formKey = requestKey() },
)

function queryParams(includePage = true) {
  return {
    scope: props.scope,
    ...(category.value ? { category: category.value } : {}),
    ...(props.scope !== 'to_approve' && status.value ? { status: status.value } : {}),
    ...(month.value ? { month: month.value } : {}),
    ...(search.value.trim() ? { search: search.value.trim() } : {}),
    ...(includePage ? { page: page.value, page_size: pageSize.value } : {}),
  }
}

async function loadApprovers() {
  try {
    const list = await read('/business/hr-requests/approvers/')
    approvers.value = Array.isArray(list) ? list : []
  } catch {
    approvers.value = []
  }
}

async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const tasks: Promise<any>[] = [read('/business/hr-requests/', queryParams(true))]
    if (props.scope === 'mine') {
      tasks.push(read('/business/hr-requests/monthly-summary/', { mine: 'true', month: month.value || today().slice(0, 7) }).catch(() => null))
    }
    const [result, summary] = await Promise.all(tasks)
    if (current !== generation) return
    rows.value = Array.isArray(result?.results) ? result.results : []
    count.value = Number(result?.count) || 0
    if (props.scope === 'mine') mySummary.value = summary
    if (detailRow.value) {
      const updated = rows.value.find(item => item.id === detailRow.value?.id)
      if (updated) detailRow.value = updated
    }
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

async function openFocusedIfNeeded() {
  const focus = Number(route.query.focus)
  if (!Number.isSafeInteger(focus) || focus <= 0) return
  try {
    const target = await read(`/business/hr-requests/${focus}/`)
    detailRow.value = target
  } catch {
    // 忽略无权或不存在的 focus 参数
  }
}

function submitFilter() {
  page.value = 1
  void load()
}

function resetFilters() {
  category.value = ''
  status.value = ''
  month.value = ''
  search.value = ''
  page.value = 1
  void load()
}

async function exportList(fileFormat: 'xlsx' | 'csv') {
  if (exporting.value) return
  exporting.value = true
  error.value = ''
  try {
    await download('/business/hr-requests/', `${sectionTitle.value}.${fileFormat}`, {
      ...queryParams(false),
      file_format: fileFormat,
    })
  } catch (e) {
    error.value = message(e)
  } finally {
    exporting.value = false
  }
}

async function openCreate(defaultCategory = 'leave') {
  editingId.value = null
  formError.value = ''
  form.category = defaultCategory
  form.leave_type = 'annual'
  form.start_date = today()
  form.start_half = 'am'
  form.end_date = today()
  form.end_half = 'pm'
  form.duration_hours = defaultCategory === 'overtime' ? '2.0' : ''
  form.destination = ''
  form.transport = 'train'
  form.estimated_cost = ''
  form.project = ''
  form.approver = ''
  form.reason = ''
  form.handover_note = ''
  await loadApprovers()
  if (approvers.value.length === 1) form.approver = approvers.value[0].id
  formKey = requestKey()
  formOpen.value = true
}

async function openEdit(row: Row) {
  editingId.value = row.id
  formError.value = ''
  form.category = String(row.category || 'leave')
  form.leave_type = String(row.leave_type || 'annual')
  form.start_date = String(row.start_date || today())
  form.start_half = String(row.start_half || 'am')
  form.end_date = String(row.end_date || today())
  form.end_half = String(row.end_half || 'pm')
  form.duration_hours = row.category === 'overtime' ? String(row.duration_hours || '') : ''
  form.destination = String(row.destination || '')
  form.transport = String(row.transport || 'train')
  form.estimated_cost = row.estimated_cost != null ? String(row.estimated_cost) : ''
  form.project = row.project || ''
  form.approver = row.approver || ''
  form.reason = String(row.reason || '')
  form.handover_note = String(row.handover_note || '')
  await loadApprovers()
  formKey = requestKey()
  formOpen.value = true
}

async function saveForm(submitNow: boolean) {
  if (formBusy.value) return
  formBusy.value = true
  formError.value = ''
  try {
    const payload: Row = {
      category: form.category,
      start_date: form.start_date,
      start_half: form.category === 'overtime' ? 'am' : form.start_half,
      end_date: form.end_date,
      end_half: form.category === 'overtime' ? 'pm' : form.end_half,
      reason: form.reason,
      handover_note: form.handover_note,
      approver: form.approver || null,
      submit: submitNow,
    }
    if (form.category === 'leave') {
      payload.leave_type = form.leave_type
    } else if (form.project) {
      payload.project = Number(form.project)
    }
    if (form.category === 'business_trip' || form.category === 'outing') {
      payload.destination = form.destination
    }
    if (form.category === 'business_trip') {
      payload.transport = form.transport
      if (form.estimated_cost !== '') payload.estimated_cost = form.estimated_cost
    }
    if (form.category === 'overtime' || (form.category === 'outing' && form.duration_hours !== '')) {
      payload.duration_hours = form.duration_hours
    }
    const url = editingId.value ? `/business/hr-requests/${editingId.value}/edit/` : '/business/hr-requests/'
    await write(url, payload, `${formKey}-${submitNow ? 'submit' : 'draft'}`)
    formOpen.value = false
    ElMessage.success(submitNow ? '申请已提交审批。' : '申请草稿已保存。')
    emit('changed')
    void load()
  } catch (e) {
    formError.value = message(e)
  } finally {
    formBusy.value = false
  }
}

async function openSubmit(row: Row) {
  await loadApprovers()
  command.value = {
    title: `提交审批 · ${row.code}`,
    path: `/business/hr-requests/${row.id}/submit/`,
    subject: `${row.category_label}${row.leave_type_label ? `（${row.leave_type_label}）` : ''} · ${timeRangeText(row)}`,
    fields: [
      {
        key: 'approver',
        label: '审批人',
        type: 'select',
        options: approvers.value.map(u => ({ value: u.id, label: `${u.display_name}（${u.role_labels}）` })),
      },
    ],
    initial: { approver: row.approver || approvers.value[0]?.id || '' },
  }
}

function openWithdraw(row: Row) {
  command.value = {
    title: `撤回申请 · ${row.code}`,
    path: `/business/hr-requests/${row.id}/withdraw/`,
    subject: `${row.category_label} · ${timeRangeText(row)}`,
    fields: [{ key: 'reason', label: '撤回说明', optional: true, placeholder: '选填；撤回后回到草稿可修改重提' }],
  }
}

function openApprove(row: Row) {
  const selfReq = Boolean(row.self_requested)
  command.value = {
    title: `批准申请 · ${row.code}`,
    path: `/business/hr-requests/${row.id}/approve/`,
    subject: `${row.applicant_name} · ${row.category_label}${row.leave_type_label ? `（${row.leave_type_label}）` : ''} · ${durationText(row)}`,
    fields: [
      {
        key: 'reason',
        label: selfReq ? '管理员自批例外原因' : '审批意见',
        type: 'textarea',
        optional: !selfReq,
        placeholder: selfReq ? '请填写管理员本人例外审批原因（必填）' : '选填；不填默认记录「同意」',
      },
    ],
    notice: selfReq
      ? { type: 'warning', text: '这是您本人提交的申请，仅管理员可按例外批准，必须填写原因并记入审计日志。' }
      : undefined,
  }
}

function openReject(row: Row) {
  command.value = {
    title: `驳回申请 · ${row.code}`,
    path: `/business/hr-requests/${row.id}/reject/`,
    subject: `${row.applicant_name} · ${row.category_label} · ${durationText(row)}`,
    fields: [
      { key: 'reason', label: '驳回原因', type: 'textarea', placeholder: '请说明驳回理由，申请人修改后可重新提交' },
    ],
  }
}

function openReturnEarly(row: Row) {
  const isOvertime = row.category === 'overtime'
  command.value = {
    title: `办理销假 / 调整实际时长 · ${row.code}`,
    path: `/business/hr-requests/${row.id}/return-early/`,
    subject: `${row.applicant_name} · ${row.category_label}（原计划 ${timeRangeText(row)}，${durationText(row)}）`,
    fields: isOvertime
      ? [
          { key: 'actual_hours', label: '核销后实际加班小时数', hint: `须大于 0 且小于原申请 ${row.duration_hours} 小时` },
          { key: 'reason', label: '销假说明', type: 'textarea', placeholder: '说明提前结束原因' },
        ]
      : [
          { key: 'actual_end_date', label: '实际结束日期', type: 'date', initial: String(row.start_date) },
          {
            key: 'actual_end_half',
            label: '实际结束时段',
            type: 'select',
            options: [{ value: 'am', label: '上午' }, { value: 'pm', label: '下午' }],
            initial: String(row.start_half || 'am'),
          },
          { key: 'reason', label: '销假说明', type: 'textarea', placeholder: '如：提前返岗复工 / 提前结束出差' },
        ],
    notice: {
      type: 'info',
      text: '销假将保留原计划起止时间与时长，月度考勤汇总按核销后的实际有效天数/小时数统计。若全程未休或行程完全取消，请使用「整单取消」。',
    },
  }
}

function openCancel(row: Row) {
  const isApproved = row.status === 'approved'
  command.value = {
    title: `${isApproved ? '整单销假取消' : '取消申请'} · ${row.code}`,
    path: `/business/hr-requests/${row.id}/cancel/`,
    subject: `${row.applicant_name} · ${row.category_label} · ${timeRangeText(row)}`,
    fields: [
      {
        key: 'reason',
        label: '取消原因',
        type: 'textarea',
        optional: !isApproved,
        placeholder: isApproved ? '必填；整单取消后月度考勤计为 0，原审批与取消记录均永久保留' : '选填；取消后不可再提交',
      },
    ],
    notice: isApproved
      ? { type: 'warning', text: '整单取消已批准申请后，该单在月度考勤汇总中不再计入天数/小时，并永久记录审计日志。' }
      : undefined,
  }
}

// 已批准申请填错时，人事行政或管理员退回申请人修改；改完重新提交审批。考勤或薪资已锁定的月份由服务端拦截并说明。
function openSendBack(row: Row) {
  command.value = {
    title: `退回修改 · ${row.code}`,
    path: `/business/hr-requests/${row.id}/send-back/`,
    subject: `${row.applicant_name} · ${row.category_label} · ${timeRangeText(row)}`,
    fields: [{ key: 'reason', label: '退回原因', type: 'textarea', placeholder: '必填；如：请假日期填错，请改为 7 月 3 日' }],
    notice: { type: 'info', text: '退回后申请回到草稿，原审批和销假结果清除并保留审计；申请人修改后需重新提交审批，期间不计入考勤。' },
  }
}

function openLogExpense(row: Row) {
  command.value = {
    title: `登记差旅费用 · ${row.code}`,
    path: '/business/entries/expense/',
    subject: `关联项目 ${row.project_code} · ${row.project_name}`,
    fields: [
      { key: 'title', label: '费用名称' },
      { key: 'amount', label: '金额（元）' },
      { key: 'due_date', label: '付款到期日', type: 'date' },
    ],
    initial: {
      title: `${row.applicant_name}${row.category === 'business_trip' ? '出差费' : '外出费'}（${row.code}${row.destination ? ` ${row.destination}` : ''}）`,
      amount: row.estimated_cost != null ? String(row.estimated_cost) : '',
      due_date: today(),
    },
    prepare: data => ({ ...data, project: row.project }),
    notice: {
      type: 'info',
      text: '直接复用收付款模块的「登记费用」接口写入关联项目费用账，不另建第二套报销台账；后续对账与实际报销打款在收付款页办理。',
    },
  }
}

function onActionSaved() {
  ElMessage.success('操作已完成。')
  if (detailRow.value) {
    const id = detailRow.value.id
    void read(`/business/hr-requests/${id}/`).then(fresh => { detailRow.value = fresh }).catch(() => { detailRow.value = null })
  }
  emit('changed')
  void load()
}

function closeDetail() {
  detailRow.value = null
  if (route.query.focus) {
    const next = { ...route.query }
    delete next.focus
    void router.replace({ query: next })
  }
}

watch(pageSize, () => { page.value = 1; void load() })
watch(() => [props.scope, props.revision], () => { page.value = 1; void load() })
watch(() => route.query.focus, () => { void openFocusedIfNeeded() }, { immediate: true })
void load()
</script>

<template>
  <section class="panel hr-list" :aria-label="sectionTitle">
    <div class="hr-header">
      <div>
        <h2>{{ sectionTitle }}</h2>
        <p class="muted">{{ sectionHint }}</p>
      </div>
      <div class="toolbar">
        <el-button v-if="scope !== 'to_approve'" type="primary" @click="openCreate('leave')">新建申请</el-button>
        <el-button :loading="exporting" @click="exportList('xlsx')">导出 Excel</el-button>
        <el-button :loading="exporting" @click="exportList('csv')">导出 CSV</el-button>
        <el-button v-if="canDelete" @click="deletionHistory = true">已删除记录</el-button>
        <el-button :loading="busy" @click="load">刷新</el-button>
      </div>
    </div>

    <div v-if="scope === 'mine' && mySummary" class="hr-kpis" aria-label="个人本月考勤概览">
      <div class="hr-kpi"><span>待审批</span><strong>{{ mySummary.pending_count ?? 0 }}</strong><small>当前审批中单据</small></div>
      <div class="hr-kpi"><span>{{ mySummary.month }} 请假</span><strong>{{ mySummary.totals?.leave_days ?? '0.0' }} 天</strong><small>已批准且按月分摊</small></div>
      <div class="hr-kpi"><span>{{ mySummary.month }} 出差</span><strong>{{ mySummary.totals?.business_trip_days ?? '0.0' }} 天</strong><small>已批准出差合计</small></div>
      <div class="hr-kpi"><span>{{ mySummary.month }} 外出</span><strong>{{ mySummary.totals?.outing_days ?? '0.0' }} 天</strong><small>已批准外出合计</small></div>
      <div class="hr-kpi"><span>{{ mySummary.month }} 加班</span><strong>{{ mySummary.totals?.overtime_hours ?? '0.0' }} 小时</strong><small>已批准加班合计</small></div>
    </div>

    <form class="toolbar hr-filters" @submit.prevent="submitFilter">
      <select v-model="category" class="hr-select" aria-label="筛选申请类型" @change="submitFilter">
        <option value="">全部类型</option>
        <option v-for="(label, key) in hrCategories" :key="key" :value="key">{{ label }}</option>
      </select>
      <select v-if="scope !== 'to_approve'" v-model="status" class="hr-select" aria-label="筛选申请状态" @change="submitFilter">
        <option value="">全部状态</option>
        <option v-for="(label, key) in hrStatuses" :key="key" :value="key">{{ label }}</option>
      </select>
      <label class="hr-month-filter">
        <span>月份</span>
        <input v-if="!narrow" v-model="month" type="month" class="hr-month-input" aria-label="筛选月份" @change="submitFilter" />
        <ElDatePicker v-else v-model="month" type="month" value-format="YYYY-MM" format="YYYY年MM月" aria-label="筛选月份" placeholder="选择月份" @change="submitFilter" />
      </label>
      <input v-model="search" type="search" class="hr-search" aria-label="搜索人力行政申请" placeholder="搜索编号、申请人、目的地、项目或事由" />
      <el-button native-type="submit" type="primary" :loading="busy">查询</el-button>
      <el-button :disabled="busy" @click="resetFilters">重置</el-button>
    </form>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="busy && !rows.length" role="status">正在加载人力行政记录…</p>
    <p v-else-if="!rows.length && !error" class="muted" role="status">{{ scope === 'to_approve' ? '当前没有待您审批的人力行政申请。' : '当前筛选条件下暂无人力行政申请。' }}</p>

    <BusinessTable v-if="rows.length && !narrow" :label="sectionTitle" :data="rows" :numbered="true" stripe>
      <el-table-column label="申请编号 / 类型" min-width="165">
        <template #default="{ row }">
          <strong>{{ row.code }}</strong>
          <small class="record-secondary">{{ row.category_label }}<template v-if="row.leave_type_label"> · {{ row.leave_type_label }}</template></small>
        </template>
      </el-table-column>
      <el-table-column v-if="scope !== 'mine'" label="申请人" min-width="115">
        <template #default="{ row }">{{ row.applicant_name }}</template>
      </el-table-column>
      <el-table-column label="时间与时长" min-width="210">
        <template #default="{ row }">
          <span>{{ timeRangeText(row) }}</span>
          <small class="record-secondary">{{ durationText(row) }}<template v-if="row.returned_early"> · 已销假</template></small>
        </template>
      </el-table-column>
      <el-table-column label="事由 / 行程与项目" min-width="230">
        <template #default="{ row }">
          <span class="hr-reason">{{ row.reason }}</span>
          <small v-if="row.destination || row.project_code" class="record-secondary">
            <template v-if="row.destination">{{ row.destination }}</template>
            <template v-if="row.destination && row.project_code"> · </template>
            <router-link v-if="row.project && canSelectProject" :to="`/projects/${row.project}`">{{ row.project_code }} {{ row.project_name }}</router-link>
            <span v-else-if="row.project_code">{{ row.project_code }} {{ row.project_name }}</span>
          </small>
        </template>
      </el-table-column>
      <el-table-column label="审批人 / 状态" min-width="130">
        <template #default="{ row }">
          <span class="hr-status" :class="statusTone(row.status)">{{ row.status_label }}</span>
          <small class="record-secondary">{{ row.approver_name || '未指定审批人' }}</small>
        </template>
      </el-table-column>
      <el-table-column label="操作" min-width="245" fixed="right">
        <template #default="{ row }">
          <div class="hr-row-actions">
            <el-button size="small" text type="primary" @click="detailRow = row">详情</el-button>
            <el-button v-if="row.can_approve" size="small" type="primary" @click="openApprove(row)">批准</el-button>
            <el-button v-if="row.can_reject" size="small" type="danger" plain @click="openReject(row)">驳回</el-button>
            <el-button v-if="row.can_edit" size="small" plain @click="openEdit(row)">编辑</el-button>
            <el-button v-if="row.can_submit" size="small" type="primary" plain @click="openSubmit(row)">提交</el-button>
            <el-button v-if="row.can_withdraw" size="small" plain @click="openWithdraw(row)">撤回</el-button>
            <el-button v-if="row.can_return_early" size="small" plain @click="openReturnEarly(row)">销假</el-button>
            <el-button v-if="row.can_log_expense" size="small" type="success" plain @click="openLogExpense(row)">登记差旅费</el-button>
            <el-button size="small" plain @click="attachmentRow = row">附件{{ row.document_count ? `（${row.document_count}）` : '' }}</el-button>
            <el-button v-if="row.can_send_back" size="small" plain @click="openSendBack(row)">退回修改</el-button>
            <el-button v-if="row.can_cancel" size="small" text type="danger" @click="openCancel(row)">{{ row.status === 'approved' ? '整单取消' : '取消' }}</el-button>
            <el-button v-if="canDelete && ['draft', 'rejected', 'cancelled'].includes(row.status)" size="small" text type="danger" @click="deletingRows = [row]">删除</el-button>
          </div>
        </template>
      </el-table-column>
    </BusinessTable>

    <ul v-else-if="rows.length" class="hr-cards" :aria-label="`${sectionTitle}明细`">
      <li v-for="row in rows" :key="row.id" class="hr-card">
        <div class="hr-card-top">
          <strong>{{ row.code }} · {{ row.category_label }}<template v-if="row.leave_type_label">（{{ row.leave_type_label }}）</template></strong>
          <span class="hr-status" :class="statusTone(row.status)">{{ row.status_label }}</span>
        </div>
        <p class="record-secondary">{{ row.applicant_name }} · 审批人：{{ row.approver_name || '未指定' }}</p>
        <p class="record-secondary">{{ timeRangeText(row) }} · <strong>{{ durationText(row) }}</strong></p>
        <p class="hr-card-reason">{{ row.reason }}</p>
        <p v-if="row.destination || row.project_code" class="record-secondary">
          <template v-if="row.destination">目的地：{{ row.destination }}</template>
          <template v-if="row.destination && row.project_code"> · </template>
          <template v-if="row.project_code">项目：{{ row.project_code }} {{ row.project_name }}</template>
        </p>
        <div class="hr-row-actions">
          <el-button size="small" @click="detailRow = row">详情</el-button>
          <el-button v-if="row.can_approve" size="small" type="primary" @click="openApprove(row)">批准</el-button>
          <el-button v-if="row.can_reject" size="small" type="danger" plain @click="openReject(row)">驳回</el-button>
          <el-button v-if="row.can_edit" size="small" plain @click="openEdit(row)">编辑</el-button>
          <el-button v-if="row.can_submit" size="small" type="primary" plain @click="openSubmit(row)">提交</el-button>
          <el-button v-if="row.can_withdraw" size="small" plain @click="openWithdraw(row)">撤回</el-button>
          <el-button v-if="row.can_return_early" size="small" plain @click="openReturnEarly(row)">销假</el-button>
          <el-button v-if="row.can_log_expense" size="small" type="success" plain @click="openLogExpense(row)">登记差旅费</el-button>
          <el-button size="small" plain @click="attachmentRow = row">附件{{ row.document_count ? `（${row.document_count}）` : '' }}</el-button>
          <el-button v-if="row.can_send_back" size="small" plain @click="openSendBack(row)">退回修改</el-button>
          <el-button v-if="row.can_cancel" size="small" text type="danger" @click="openCancel(row)">{{ row.status === 'approved' ? '整单取消' : '取消' }}</el-button>
        </div>
      </li>
    </ul>

    <ListPagination v-if="count > 0" :page="page" :total="count" @change="page = $event; load()" />

    <el-dialog
      v-model="formOpen"
      class="action-dialog"
      :title="editingId ? '编辑人力行政申请' : '新建人力行政申请'"
      width="min(680px, 94vw)"
      append-to-body
    >
      <form class="action-form" @submit.prevent="saveForm(true)">
        <div class="action-fields">
          <el-alert v-if="formError" :title="formError" type="error" :closable="false" show-icon role="alert" />
          <div class="fields">
            <label class="field">
              <span>申请类型</span>
              <select v-model="form.category" aria-label="申请类型" :disabled="formBusy">
                <option v-for="(label, key) in hrCategories" :key="key" :value="key">{{ label }}</option>
              </select>
            </label>
            <label v-if="form.category === 'leave'" class="field">
              <span>假期类型</span>
              <select v-model="form.leave_type" aria-label="假期类型" :disabled="formBusy">
                <option v-for="(label, key) in hrLeaveTypes" :key="key" :value="key">{{ label }}</option>
              </select>
            </label>
            <label class="field">
              <span>审批人</span>
              <select v-model="form.approver" aria-label="审批人" :disabled="formBusy">
                <option value="">存草稿可暂不选；提交审批必选</option>
                <option v-for="person in approvers" :key="person.id" :value="person.id">{{ person.display_name }}（{{ person.role_labels }}）</option>
              </select>
            </label>
            <label class="field">
              <span>开始日期</span>
              <input v-model="form.start_date" type="date" aria-label="开始日期" required :disabled="formBusy" />
            </label>
            <label v-if="form.category !== 'overtime'" class="field">
              <span>开始时段</span>
              <select v-model="form.start_half" aria-label="开始时段" :disabled="formBusy">
                <option v-for="(label, key) in hrHalves" :key="key" :value="key">{{ label }}</option>
              </select>
            </label>
            <label class="field">
              <span>结束日期</span>
              <input v-model="form.end_date" type="date" aria-label="结束日期" required :disabled="formBusy" />
            </label>
            <label v-if="form.category !== 'overtime'" class="field">
              <span>结束时段</span>
              <select v-model="form.end_half" aria-label="结束时段" :disabled="formBusy">
                <option v-for="(label, key) in hrHalves" :key="key" :value="key">{{ label }}</option>
              </select>
              <small v-if="computedDays">预计时长：共 {{ computedDays }} 天（提交时由服务端校验重算）</small>
            </label>
            <label v-if="form.category === 'overtime' || form.category === 'outing'" class="field">
              <span>{{ form.category === 'overtime' ? '加班小时数' : '实际小时数（选填）' }}</span>
              <input
                v-model="form.duration_hours"
                type="text"
                inputmode="decimal"
                :aria-label="form.category === 'overtime' ? '加班小时数' : '外出小时数'"
                :required="form.category === 'overtime'"
                :placeholder="form.category === 'overtime' ? '如 3.0' : '留空按半天（4小时）自动折算'"
                :disabled="formBusy"
              />
            </label>
            <label v-if="form.category === 'business_trip' || form.category === 'outing'" class="field">
              <span>目的地 / 拜访单位</span>
              <input v-model="form.destination" type="text" aria-label="目的地" required maxlength="150" placeholder="如：苏州客户现场 / 昆山供应商厂区" :disabled="formBusy" />
            </label>
            <label v-if="form.category === 'business_trip'" class="field">
              <span>交通方式</span>
              <select v-model="form.transport" aria-label="交通方式" :disabled="formBusy">
                <option v-for="(label, key) in hrTransports" :key="key" :value="key">{{ label }}</option>
              </select>
            </label>
            <label v-if="form.category === 'business_trip'" class="field">
              <span>预估差旅费（元，选填）</span>
              <input v-model="form.estimated_cost" type="text" inputmode="decimal" aria-label="预估差旅费" placeholder="如 1200.00" :disabled="formBusy" />
              <small>仅作申请参考，实际报销由财务在收付款登记费用。</small>
            </label>
            <label v-if="form.category !== 'leave' && canSelectProject" class="field field-wide">
              <span>关联项目（选填）</span>
              <RemoteSelect v-model="form.project" path="/business/projects/" label="关联项目" :accept="activeProjectOnly" commit-on-select :disabled="formBusy" />
              <small>关联执行中/交付中/质保期项目后，出差批准后财务可一键登记项目差旅费用。</small>
            </label>
            <label class="field field-wide">
              <span>申请事由</span>
              <textarea v-model="form.reason" aria-label="申请事由" required maxlength="500" rows="3" placeholder="说明请假、出差、外出或加班具体事由" :disabled="formBusy" />
            </label>
            <label class="field field-wide">
              <span>工作交接 / 同行人员说明（选填）</span>
              <input v-model="form.handover_note" type="text" aria-label="工作交接说明" maxlength="300" placeholder="如：现场调试由张工配合，或请假期间交接人" :disabled="formBusy" />
            </label>
          </div>
        </div>
        <div class="dialog-footer">
          <el-button :disabled="formBusy" @click="formOpen = false">取消</el-button>
          <el-button :loading="formBusy" @click="saveForm(false)">保存草稿</el-button>
          <el-button type="primary" native-type="submit" :loading="formBusy">提交审批</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog
      v-if="detailRow"
      :model-value="true"
      class="transfer-dialog"
      :title="`申请详情 · ${detailRow.code}`"
      width="min(680px, 94vw)"
      append-to-body
      @close="closeDetail"
    >
      <dl class="hr-detail-grid">
        <div><dt>申请编号</dt><dd>{{ detailRow.code }}</dd></div>
        <div><dt>状态</dt><dd><span class="hr-status" :class="statusTone(detailRow.status)">{{ detailRow.status_label }}</span></dd></div>
        <div><dt>申请人</dt><dd>{{ detailRow.applicant_name }}</dd></div>
        <div><dt>类型</dt><dd>{{ detailRow.category_label }}<template v-if="detailRow.leave_type_label"> · {{ detailRow.leave_type_label }}</template></dd></div>
        <div><dt>原计划时间</dt><dd>{{ detailRow.start_date }} {{ hrHalves[detailRow.start_half] }} ～ {{ detailRow.end_date }} {{ hrHalves[detailRow.end_half] }}</dd></div>
        <div><dt>有效时长</dt><dd>{{ durationText(detailRow) }}</dd></div>
        <div v-if="detailRow.destination"><dt>目的地</dt><dd>{{ detailRow.destination }}<template v-if="detailRow.transport_label">（{{ detailRow.transport_label }}）</template></dd></div>
        <div v-if="detailRow.estimated_cost != null"><dt>预估差旅费</dt><dd>¥ {{ money(detailRow.estimated_cost) }}（仅作参考）</dd></div>
        <div v-if="detailRow.project_code"><dt>关联项目</dt><dd><router-link v-if="canSelectProject" :to="`/projects/${detailRow.project}`">{{ detailRow.project_code }} · {{ detailRow.project_name }}</router-link><span v-else>{{ detailRow.project_code }} · {{ detailRow.project_name }}</span></dd></div>
        <div><dt>审批人</dt><dd>{{ detailRow.approver_name || '未指定' }}</dd></div>
        <div class="wide"><dt>事由</dt><dd>{{ detailRow.reason }}</dd></div>
        <div v-if="detailRow.handover_note" class="wide"><dt>工作交接 / 同行</dt><dd>{{ detailRow.handover_note }}</dd></div>
        <div v-if="detailRow.decided_by_name" class="wide"><dt>审批记录</dt><dd>{{ detailRow.decided_by_name }} 于 {{ dateTimeText(detailRow.decided_at) }}：{{ detailRow.decision_note || '—' }}</dd></div>
        <div v-if="detailRow.returned_early" class="wide"><dt>销假记录</dt><dd>{{ detailRow.returned_by_name }} 于 {{ dateTimeText(detailRow.returned_at) }} 调整至 {{ detailRow.actual_end_date }} {{ hrHalves[detailRow.actual_end_half] }}（实际 {{ detailRow.category === 'overtime' ? `${detailRow.actual_hours} 小时` : `${detailRow.actual_days} 天` }}）：{{ detailRow.return_note }}</dd></div>
        <div v-if="detailRow.status === 'cancelled'" class="wide"><dt>取消记录</dt><dd>{{ detailRow.cancelled_by_name }} 于 {{ dateTimeText(detailRow.cancelled_at) }}：{{ detailRow.cancel_reason || '—' }}</dd></div>
      </dl>
      <div class="hr-detail-actions">
        <el-button v-if="detailRow.can_approve" type="primary" @click="openApprove(detailRow)">批准</el-button>
        <el-button v-if="detailRow.can_reject" type="danger" plain @click="openReject(detailRow)">驳回</el-button>
        <el-button v-if="detailRow.can_return_early" plain @click="openReturnEarly(detailRow)">销假（提前返岗）</el-button>
        <el-button v-if="detailRow.can_log_expense" type="success" plain @click="openLogExpense(detailRow)">登记差旅费</el-button>
        <el-button plain @click="attachmentRow = detailRow">查看 / 上传附件（{{ detailRow.document_count ?? 0 }}）</el-button>
        <router-link v-if="detailRow.project && can(['admin', 'finance'])" :to="{ path: '/finance', query: { section: 'entries', project: String(detailRow.project) } }" class="el-button">前往收付款</router-link>
      </div>
      <template #footer><el-button @click="closeDetail">关闭</el-button></template>
    </el-dialog>

    <ActionDialog :command="command" @close="command = null" @saved="onActionSaved" />
    <AttachmentDialog v-if="attachmentRow" owner="hr_request" :record="attachmentRow" @close="attachmentRow = null; load()" />
    <RecordDeletionDialog
      v-if="canDelete && (deletingRows || deletionHistory)"
      resource="hr-requests"
      title="人力行政申请"
      :rows="deletingRows || undefined"
      :show-original="false"
      @close="deletingRows = null; deletionHistory = false"
      @saved="deletingRows = null; deletionHistory = false; load(); emit('changed')"
    />
  </section>
</template>

<style scoped>
.hr-list { display: flex; flex-direction: column; gap: 14px; }
.hr-header { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.hr-header h2 { margin: 0 0 4px; }
.hr-header p { margin: 0; font-size: 13px; line-height: 1.5; }
.hr-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; }
.hr-kpi { display: flex; flex-direction: column; gap: 4px; padding: 12px 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); }
.hr-kpi span { font-size: 12px; color: var(--ink-4); }
.hr-kpi strong { font-size: 20px; font-variant-numeric: tabular-nums; color: var(--brand-ink); }
.hr-kpi small { font-size: 12px; color: var(--ink-4); }
.hr-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.hr-select { width: auto; min-width: 118px; }
.hr-month-filter { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--ink-3); }
.hr-month-filter > span { white-space: nowrap; }
.hr-month-input { width: 155px; max-width: none; }
.hr-search { min-width: 210px; max-width: none; flex: 1 1 210px; height: 38px; padding: 0 12px; }
.hr-reason { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.hr-status { display: inline-flex; padding: 2px 8px; border-radius: 5px; font-size: 12px; font-weight: 500; white-space: nowrap; }
.hr-status.tone-ok { background: var(--ok-wash); color: var(--ok); }
.hr-status.tone-warning { background: var(--warn-wash); color: var(--warn); }
.hr-status.tone-danger { background: var(--risk-wash); color: var(--risk); }
.hr-status.tone-muted { background: var(--line-2); color: var(--ink-4); }
.hr-row-actions { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.hr-cards { list-style: none; padding: 0; margin: 0; display: grid; gap: 10px; }
.hr-card { padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
.hr-card-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.hr-card-reason { margin: 2px 0; font-size: 14px; line-height: 1.5; overflow-wrap: anywhere; }
.hr-detail-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 16px; margin: 0 0 16px; }
.hr-detail-grid .wide { grid-column: 1 / -1; }
.hr-detail-grid dt { font-size: 12px; color: var(--ink-4); margin-bottom: 3px; }
.hr-detail-grid dd { margin: 0; font-size: 14px; overflow-wrap: anywhere; }
.hr-detail-actions { display: flex; flex-wrap: wrap; gap: 8px; padding-top: 8px; border-top: 1px solid var(--line-2); }
@media (max-width: 600px) {
  .hr-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hr-select, .hr-month-filter, .hr-search { width: 100%; flex-basis: 100%; min-width: 0; }
  .hr-month-filter { flex-direction: column; align-items: stretch; }
  .hr-month-filter :deep(.el-date-editor) { width: 100%; }
  .hr-month-filter :deep(.el-date-editor .el-input__wrapper) { min-height: 40px; }
  .hr-month-filter :deep(.el-date-editor input) { border: 0; box-shadow: none; padding: 0; min-height: 0; max-width: none; background: transparent; }
  .hr-detail-grid { grid-template-columns: 1fr; }
  .hr-row-actions .el-button { min-height: 36px; }
}
</style>
