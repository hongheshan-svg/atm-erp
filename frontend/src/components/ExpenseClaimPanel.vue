<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { today } from '../forms'
import { remote } from '../modules/shared'
import { claimFromTickets } from '../modules/tickets'
import { pageSize } from '../pagination'
import { can, operations } from '../session'
import { useNarrow } from '../utils/media'
import { money } from '../utils/money'
import { useInboxFile } from '../utils/inbox-file'
import { shrinkPhoto } from '../utils/photo'
import { message, requestKey } from '../utils/request'
import type { Command, Field, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import AttachmentDialog from './AttachmentDialog.vue'
import BusinessTable from './BusinessTable.vue'
import ListPagination from './ListPagination.vue'

const props = withDefaults(defineProps<{ mode?: 'mine' | 'manage'; projectId?: number; revision?: number }>(), { mode: 'mine' })
const emit = defineEmits<{ changed: [] }>()

const narrow = useNarrow()
const statusFilter = ref('')
const scopeFilter = ref(props.mode === 'mine' ? 'mine' : 'pending')
const search = ref('')
const page = ref(1)
const count = ref(0)
const totalAmount = ref('0.00')
const rows = ref<Row[]>([])
const busy = ref(false)
const error = ref('')
const command = ref<Command | null>(null)
const attachmentRow = ref<Row | null>(null)
const canRead = ref(false)
const reading = ref('')
// 识别用的原件，报销单保存后自动存为票据附件。
let ticketFiles: File[] = []

const isFinance = computed(() => can(['admin', 'finance']))
const hasProjectScope = computed(() => operations() || isFinance.value)

let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const res = await read('/business/expense-claims/', {
      scope: props.mode === 'mine' ? 'mine' : scopeFilter.value,
      ...(props.projectId ? { project: props.projectId } : {}),
      ...(statusFilter.value ? { status: statusFilter.value } : {}),
      ...(search.value.trim() ? { search: search.value.trim() } : {}),
      page: page.value,
      page_size: pageSize.value,
    })
    if (current !== generation) return
    rows.value = Array.isArray(res?.results) ? res.results : []
    count.value = Number(res?.count) || 0
    totalAmount.value = String(res?.total_amount || '0.00')
    canRead.value = !!res?.ai?.ready && !!res.ai.documents
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

function submitFilter() {
  page.value = 1
  void load()
}

function claimFields(): Field[] {
  return [
      {
        key: 'category',
        label: '报销类别',
        type: 'select',
        initial: 'travel',
        options: [
          { value: 'travel', label: '差旅交通 / 住宿' },
          { value: 'site_purchase', label: '现场零星采购' },
          { value: 'freight', label: '运费 / 快递' },
          { value: 'service', label: '售后 / 质保现场费用' },
          { value: 'office', label: '办公日常费用' },
          { value: 'other', label: '其他报销' },
        ],
      },
      { key: 'expense_date', label: '费用发生日期', type: 'date', initial: today() },
      { key: 'amount', label: '报销金额（元）' },
      { key: 'title', label: '报销事由', placeholder: '如：苏州客户现场调试往返高铁与住宿' },
      ...(hasProjectScope.value
        ? [
            remote('project', '归属项目（选填；留空归入公司日常费用）', '/business/projects/', { optional: true }),
            { key: 'project_basis', label: '项目来源', displayOnly: true, readonly: true, visibleWhen: (data: Row) => Boolean(data.project_basis) },
            remote('task', '关联任务（售后费用请选择售后任务以便拆算售后成本）', '/business/tasks/', { optional: true }),
          ]
        : []),
      { key: 'detail', label: '费用明细说明（选填）', type: 'textarea', optional: true },
  ]
}

const filled = (data: Row) => Object.fromEntries(Object.entries(data).filter(([, v]) => v !== '' && v != null))

// 按费用发生日期自动带出归属项目：已批准出差 > 当天工时 > 当天在办任务，唯一时自动填，多个时只提示候选。
// 员工改选或清空后不再覆盖；改了日期且项目仍是自动带出的，按新日期重新带出。
function projectLink(): Command['onChange'] {
  let auto: unknown = null
  return {
    keys: ['expense_date', 'project'],
    async run(data, changed) {
      if (changed === 'project') {
        if (data.project && data.project === auto) return
        auto = null
        return { project_basis: data.project ? '本人选择' : '' }
      }
      if (data.project && data.project !== auto) return
      if (!data.expense_date) return
      const found = await read('/business/expense-claims/suggest-project/', { date: data.expense_date })
      if (found.project) {
        auto = found.project
        return { project: found.project, project_basis: found.basis }
      }
      auto = null
      return {
        project: '',
        project_basis: found.candidates?.length ? `可能归属：${found.candidates.map((c: Row) => c.label).join('、')}（请选择）` : '',
      }
    },
  }
}

async function readTickets(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files || [])
  input.value = ''
  if (!files.length) return
  release()
  await readFiles(files)
}
const { inboxError, release, finish } = useInboxFile('ticket', () => !props.projectId, file => readFiles([file]))
async function readFiles(files: File[]) {
  error.value = ''
  const tickets: Row[] = [], failed: string[] = [], tokens: string[] = []
  for (const [index, file] of files.entries()) {
    reading.value = files.length > 1 ? `正在识别 ${index + 1} / ${files.length}…` : '正在识别…'
    try {
      const body = new FormData()
      body.append('file', await shrinkPhoto(file))
      const result = await write('/business/expense-claims/read-ticket/', body, requestKey())
      tickets.push(...result.tickets)
      if (result.token) tokens.push(result.token)
    } catch (e) { failed.push(`${file.name}：${message(e)}`) }
  }
  reading.value = ''
  if (!tickets.length) { error.value = failed.join('；'); return }
  if (tickets.every(ticket => ticket.duplicate)) {
    error.value = ['这些票据均已有报销记录，请核对原单。', ...failed].join('；')
    return
  }
  const { initial, warnings } = claimFromTickets(tickets)
  const notes = [...warnings, ...failed]
  openCreate(initial, files, tokens)
  command.value!.notice = {
    type: notes.length ? 'warning' : 'info',
    text: `识别出 ${tickets.length} 张票据，请对照原件核对后提交，原件会自动存为附件。${notes.length ? `要特别核对：${notes.join('；')}` : ''}`,
  }
}

function openCreate(values: Row = {}, files: File[] = [], tokens: string[] = []) {
  ticketFiles = files
  command.value = {
    title: '发起费用报销',
    path: '/business/expense-claims/',
    fields: claimFields(),
    initial: { ...values, ...(props.projectId ? { project: props.projectId } : {}) },
    ...(hasProjectScope.value && !props.projectId ? { onChange: projectLink() } : {}),
    // 识别出的发票号码由服务端签名，原样交回；改明细不影响重复报销检查。
    prepare: data => ({ ...filled(data), submit: true, ...(tokens.length ? { ticket_tokens: tokens } : {}) }),
    notice: { type: 'info', text: '提交后可立即点「票据附件」上传发票 PDF 或手机拍票照片；审批通过并经财务核付后自动计入项目或公司成本。' },
  }
}

// 草稿、被驳回或财务退回修改的报销单，申请人改好后再「重新提交」审核。
function openEdit(row: Row) {
  command.value = {
    title: `修改报销 · ${row.code}`,
    path: `/business/expense-claims/${row.id}/edit/`,
    fields: claimFields(),
    initial: {
      category: row.category, expense_date: row.expense_date, amount: row.amount, title: row.title, detail: row.detail,
      project: row.project ?? '', task: row.task ?? '',
    },
    prepare: filled,
    notice: { type: 'info', text: row.approval_note ? `退回 / 驳回原因：${row.approval_note}。保存后请点「重新提交」送审。` : '保存后请点「重新提交」送审。' },
  }
}

function openSubmit(row: Row) {
  command.value = {
    title: `重新提交报销 · ${row.code}`,
    path: `/business/expense-claims/${row.id}/submit/`,
    subject: `${row.title} · ¥ ${money(row.amount)}`,
    fields: [{ key: 'note', label: '补充说明（选填）', optional: true, type: 'textarea' }],
  }
}

// 审批时看归属项目是自动带出、本人选择还是未关联，漏选的项目费用一眼可见。
function projectSource(row: Row) {
  if (!row.project) return '未关联项目'
  return String(row.project_basis || '本人选择')
}

const duplicateText = (row: Row) => `发票可能重复报销：${row.duplicate_tickets.map((item: Row) => `${item.number} 已在报销单 ${item.code} 里出现`).join('；')}。请核对原票。`

function openFlow(row: Row) {
  command.value = {
    title: `报销单详情 · ${row.code}`,
    path: '',
    readonly: true,
    subject: `${row.applicant_name} · ${row.title} · ¥ ${money(row.amount)}`,
    approvalResource: `expenseclaim:${row.id}`,
    initial: {
      code: row.code,
      applicant_name: row.applicant_name,
      category_label: row.category_label,
      expense_date: row.expense_date,
      project: row.project_code ? `${row.project_code} · ${row.project_name}` : '公司日常费用',
      amount: `${money(row.amount)} 元`,
      status_label: row.status_label,
      title: row.title,
      detail: row.detail || '—',
    },
    fields: [
      { key: 'code', label: '单号' },
      { key: 'applicant_name', label: '报销人' },
      { key: 'category_label', label: '类别' },
      { key: 'expense_date', label: '发生日期' },
      { key: 'project', label: '归属项目' },
      { key: 'amount', label: '金额' },
      { key: 'status_label', label: '当前状态' },
      { key: 'title', label: '事由', wide: true },
      { key: 'detail', label: '说明', type: 'textarea', wide: true },
    ],
  }
}

function openApprove(row: Row) {
  command.value = {
    title: `审核通过报销 · ${row.code}`,
    path: `/business/expense-claims/${row.id}/approve/`,
    subject: `${row.applicant_name} · ${row.project_name}（${projectSource(row)}） · ${row.title} · ¥ ${money(row.amount)}`,
    approvalResource: `expenseclaim:${row.id}`,
    fields: [
      {
        key: 'reason',
        label: '审核意见（选填）',
        type: 'textarea',
        optional: true,
        placeholder: '核对票据与事由无误',
      },
    ],
    notice: row.duplicate_tickets?.length
      ? { type: 'warning', text: duplicateText(row) }
      : { type: 'info', text: '审核通过后流转至财务办理核付与成本入账。' },
  }
}

function openReject(row: Row) {
  // 已审核待核付的报销由财务退回：申请人修改后重新提交审核。
  const back = row.status === 'approved'
  command.value = {
    title: `${back ? '退回修改' : '驳回报销'} · ${row.code}`,
    path: `/business/expense-claims/${row.id}/reject/`,
    subject: `${row.applicant_name} · ${row.title} · ¥ ${money(row.amount)}`,
    approvalResource: `expenseclaim:${row.id}`,
    fields: [{ key: 'reason', label: back ? '退回原因（必填）' : '驳回原因（必填）', type: 'textarea', placeholder: '如：缺发票附件或归属项目有误' }],
    ...(back ? { notice: { type: 'info' as const, text: '退回后报销单回到申请人，可修改金额、事由等后重新提交审核。' } } : {}),
  }
}

function openUnpay(row: Row) {
  command.value = {
    title: `撤销核付 · ${row.code}`,
    path: `/business/expense-claims/${row.id}/unpay/`,
    subject: `${row.applicant_name} · ${row.title} · ¥ ${money(row.amount)}`,
    fields: [{ key: 'reason', label: '撤销原因（必填）', type: 'textarea', placeholder: '如：付款日期写错、金额有误' }],
    notice: { type: 'info', text: '冲销这笔付款并取消当时生成的费用，报销回到待核付：可以重新核付，或退回申请人修改。系统只改记账，已经打出去的钱请另行处理。' },
  }
}

function openCancel(row: Row) {
  command.value = {
    title: `撤销报销 · ${row.code}`,
    path: `/business/expense-claims/${row.id}/cancel/`,
    subject: `${row.title} · ¥ ${money(row.amount)}`,
    fields: [{ key: 'reason', label: '撤销原因（选填）', optional: true, type: 'textarea' }],
  }
}

function openPay(row: Row) {
  command.value = {
    title: `财务核付入账 · ${row.code}`,
    path: `/business/expense-claims/${row.id}/pay/`,
    subject: `${row.applicant_name} · ${row.project_name} · ${row.title} · ¥ ${money(row.amount)}`,
    approvalResource: `expenseclaim:${row.id}`,
    fields: [
      { key: 'pay_date', label: '付款日期', type: 'date', initial: today() },
      {
        key: 'method',
        label: '打款方式',
        type: 'select',
        initial: 'bank',
        options: [
          { value: 'bank', label: '银行转账' },
          { value: 'bank_acceptance', label: '银行承兑' },
          { value: 'commercial_acceptance', label: '商业承兑' },
          { value: 'cash', label: '现金' },
          { value: 'other', label: '其他' },
        ],
      },
      { key: 'account', label: '付款账户标识（选填）', optional: true },
      { key: 'reference', label: '银行流水号（选填）', optional: true },
      { key: 'note', label: '财务备注（选填）', type: 'textarea', optional: true },
    ],
    notice: row.duplicate_tickets?.length ? { type: 'warning', text: duplicateText(row) } : {
      type: 'info',
      text: row.project
        ? `核付后将原子生成项目「${row.project_code}」的实际费用与付款流水，直接落入项目成本${row.task ? '（已关联任务，售后任务自动归入质保/售后成本）' : ''}。`
        : '核付后将原子生成公司级日常运营费用，可在「银行流水与认领」核销出账流水。',
    },
  }
}

function statusTone(st: string) {
  if (st === 'paid') return 'tone-ok'
  if (st === 'approved') return 'tone-primary'
  if (st === 'submitted') return 'tone-warning'
  if (st === 'rejected') return 'tone-danger'
  return 'tone-muted'
}

// 关掉没提交的报销单时丢弃识别用的原件，免得挂到后面办理的另一张单子上。
function closeCommand() {
  command.value = null
  ticketFiles = []
}

async function onSaved(result?: Row) {
  const files = ticketFiles
  ticketFiles = []
  ElMessage.success('报销单状态已更新。')
  emit('changed')
  const failed: string[] = []
  if (result?.id) for (const file of files) {
    try {
      const body = new FormData()
      body.append('expense_claim', String(result.id))
      body.append('category', 'receipt')
      body.append('file', file)
      await write('/business/documents/', body, requestKey())
    } catch (e) { failed.push(`${file.name}：${message(e)}`) }
  }
  if (result?.id && files.length && !failed.length) await finish()
  await load()
  if (failed.length) error.value = `报销单已提交，但有附件没有存上，请点“附件”补传：${failed.join('；')}`
}

watch([() => props.projectId, () => props.revision], () => { page.value = 1; void load() })
watch(pageSize, () => { page.value = 1; void load() })
void load()
</script>

<template>
  <section class="panel claim-panel" :aria-label="mode === 'mine' ? '我的费用报销' : '员工费用报销审批与核付'">
    <div class="claim-head">
      <div>
        <h2>{{ mode === 'mine' ? '我的费用报销' : '员工报销审核与核付' }} <span class="record-count">{{ count }}</span></h2>
        <p class="muted">
          <template v-if="mode === 'mine'">现场出差、零星采购或日常报销随手提交并上传发票/票据照片；项目报销由项目经理、公司报销由人事或财务审核通过后，由财务打款入账。</template>
          <template v-else>项目报销由本项目经理审核、公司报销由财务/人事审核；财务点击「核付入账」自动落入项目成本或公司费用（合计 ¥ {{ money(totalAmount) }}）。</template>
        </p>
      </div>
      <div class="toolbar">
        <label v-if="canRead" class="file-button">{{ reading || '拍票识别' }}<input type="file" multiple accept="image/*,.pdf,.docx,.ofd" :disabled="!!reading" aria-label="选择票据照片或 PDF" @change="readTickets" /></label>
        <el-button type="primary" @click="openCreate()">发起报销</el-button>
        <el-button :loading="busy" @click="load">刷新</el-button>
      </div>
    </div>

    <form class="toolbar claim-filters" @submit.prevent="submitFilter">
      <select v-if="mode === 'manage'" v-model="scopeFilter" aria-label="查看范围" @change="submitFilter">
        <option value="pending">待我审批 / 待核付</option>
        <option value="">全部可见报销单</option>
        <option value="mine">仅看我发起的</option>
      </select>
      <select v-model="statusFilter" aria-label="报销状态" @change="submitFilter">
        <option value="">全部状态</option>
        <option value="submitted">待审批</option>
        <option value="approved">待财务核付</option>
        <option value="paid">已报销入账</option>
        <option value="rejected">已驳回</option>
        <option value="cancelled">已取消</option>
      </select>
      <input v-model="search" type="search" class="claim-search" aria-label="搜索报销单" placeholder="单号、事由、报销人或项目" />
      <el-button native-type="submit" :loading="busy">查询</el-button>
    </form>

    <el-alert v-if="inboxError" :title="inboxError" type="warning" :closable="false" role="alert" />
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="busy && !rows.length" role="status">正在加载报销单…</p>
    <p v-else-if="!rows.length && !error" class="muted" role="status">当前暂无报销单记录。</p>

    <BusinessTable v-if="rows.length && !narrow" :label="mode === 'mine' ? '我的报销明细' : '员工报销明细'" :data="rows" :numbered="true" stripe>
      <el-table-column label="单号 / 报销人" min-width="155">
        <template #default="{ row }">
          <strong>{{ row.code }}</strong>
          <small class="record-secondary">{{ row.applicant_name }} · {{ row.expense_date }}</small>
        </template>
      </el-table-column>
      <el-table-column label="类别 / 事由" min-width="200">
        <template #default="{ row }">
          <span>[{{ row.category_label }}] {{ row.title }}</span>
          <small v-if="row.approval_note || row.finance_note" class="record-secondary">{{ row.finance_note || row.approval_note }}</small>
        </template>
      </el-table-column>
      <el-table-column label="归属项目 / 任务" min-width="175">
        <template #default="{ row }">
          <span>{{ row.project_code ? `${row.project_code} · ${row.project_name}` : '公司日常费用' }}</span>
          <small v-if="row.task_title" class="record-secondary">任务：{{ row.task_title }}</small>
          <small class="record-secondary">{{ projectSource(row) }}</small>
        </template>
      </el-table-column>
      <el-table-column label="金额（元）" width="110" align="right"><template #default="{ row }"><strong>{{ money(row.amount) }}</strong></template></el-table-column>
      <el-table-column label="票据" width="90">
        <template #default="{ row }">
          <el-button size="small" text type="primary" @click="attachmentRow = row">附件 ({{ row.document_count || 0 }})</el-button>
        </template>
      </el-table-column>
      <el-table-column label="状态" width="110">
        <template #default="{ row }">
          <span class="claim-badge" :class="statusTone(row.status)">{{ row.status_label }}</span>
          <small v-if="row.boss_approval" class="record-secondary">{{ row.boss_approval }}</small>
          <small v-if="row.pay_date" class="record-secondary">{{ row.pay_date }}</small>
        </template>
      </el-table-column>
      <el-table-column label="操作" min-width="195" fixed="right">
        <template #default="{ row }">
          <div class="claim-actions">
            <el-button size="small" link type="primary" @click="openFlow(row)">详情</el-button>
            <el-button v-if="row.can_approve" size="small" type="primary" @click="openApprove(row)">审批通过</el-button>
            <el-button v-if="row.can_pay" size="small" type="success" @click="openPay(row)">核付入账</el-button>
            <el-button v-if="row.can_approve || row.can_pay" size="small" type="danger" text @click="openReject(row)">{{ row.status === 'approved' ? '退回修改' : '驳回' }}</el-button>
            <el-button v-if="row.can_unpay" size="small" plain @click="openUnpay(row)">撤销核付</el-button>
            <el-button v-if="row.can_edit" size="small" plain @click="openEdit(row)">修改</el-button>
            <el-button v-if="row.can_submit" size="small" type="primary" plain @click="openSubmit(row)">提交</el-button>
            <el-button v-if="row.can_cancel" size="small" text @click="openCancel(row)">撤销</el-button>
          </div>
        </template>
      </el-table-column>
    </BusinessTable>

    <ul v-else-if="rows.length" class="claim-cards" aria-label="报销单列表">
      <li v-for="row in rows" :key="row.id" class="claim-card">
        <div class="claim-card-top">
          <strong>[{{ row.category_label }}] {{ row.title }}</strong>
          <span class="claim-badge" :class="statusTone(row.status)">{{ row.status_label }}</span>
        </div>
        <p v-if="row.boss_approval" class="record-secondary">{{ row.boss_approval }}</p>
        <p class="record-secondary">{{ row.code }} · {{ row.applicant_name }} · {{ row.expense_date }} · <strong>¥ {{ money(row.amount) }}</strong></p>
        <p class="record-secondary">{{ row.project_code ? `${row.project_code} ${row.project_name}` : '公司日常费用' }}<template v-if="row.task_title"> · {{ row.task_title }}</template> · {{ projectSource(row) }}</p>
        <div class="claim-actions">
          <el-button size="small" plain @click="openFlow(row)">详情</el-button>
          <el-button size="small" plain @click="attachmentRow = row">票据附件 ({{ row.document_count || 0 }})</el-button>
          <el-button v-if="row.can_approve" size="small" type="primary" @click="openApprove(row)">审批通过</el-button>
          <el-button v-if="row.can_pay" size="small" type="success" @click="openPay(row)">核付入账</el-button>
          <el-button v-if="row.can_approve || row.can_pay" size="small" type="danger" plain @click="openReject(row)">{{ row.status === 'approved' ? '退回修改' : '驳回' }}</el-button>
          <el-button v-if="row.can_unpay" size="small" plain @click="openUnpay(row)">撤销核付</el-button>
          <el-button v-if="row.can_edit" size="small" plain @click="openEdit(row)">修改</el-button>
          <el-button v-if="row.can_submit" size="small" type="primary" plain @click="openSubmit(row)">重新提交</el-button>
          <el-button v-if="row.can_cancel" size="small" plain @click="openCancel(row)">撤销</el-button>
        </div>
      </li>
    </ul>

    <ListPagination v-if="count > 0" :page="page" :total="count" @change="page = $event; load()" />
    <ActionDialog :command="command" @close="closeCommand" @saved="onSaved" />
    <AttachmentDialog v-if="attachmentRow" owner="expense_claim" :record="attachmentRow" @close="attachmentRow = null; load()" />
  </section>
</template>

<style scoped>
.claim-panel { display: flex; flex-direction: column; gap: 14px; }
.claim-head { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.claim-head h2 { margin: 0 0 4px; }
.claim-head p { margin: 0; font-size: 13px; }
.claim-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.claim-search { flex: 1 1 220px; min-width: 180px; max-width: 360px; }
.claim-badge { display: inline-flex; padding: 2px 8px; border-radius: 5px; font-size: 12px; font-weight: 500; white-space: nowrap; }
.tone-ok { background: var(--ok-wash); color: var(--ok); }
.tone-primary { background: var(--brand-wash); color: var(--brand); }
.tone-warning { background: var(--warn-wash); color: var(--warn); }
.tone-danger { background: var(--risk-wash); color: var(--risk); }
.tone-muted { background: var(--line-2); color: var(--ink-4); }
.claim-actions { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.claim-cards { list-style: none; margin: 0; padding: 0; display: grid; gap: 10px; }
.claim-card { padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
.claim-card-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
</style>
