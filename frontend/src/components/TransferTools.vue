<script setup lang="ts">
import BusinessTable from './BusinessTable.vue'
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { download, read, write } from '../api'
import { canImportResource, manager, user } from '../session'
import { message, requestKey } from '../utils/request'
import type { Column, Row } from '../types'
import ImportFeedback from './ImportFeedback.vue'
import ImportColumns from './ImportColumns.vue'
import SimilarHints from './SimilarHints.vue'
import { exportFilename, importDestination, importResultDestination, importTitles, scopedImportProject, templateMismatch } from '../utils/import-context'

const props = withDefaults(defineProps<{ resource: string; path: string; params?: Row; exportPath?: string; tableColumns?: Column[]; allowImport?: boolean; projectId?: number }>(), { allowImport: true })
const emit = defineEmits<{ changed: [] }>()
const busy = ref(false)
const error = ref('')
const opened = ref(false)
const preview = ref<Row | null>(null)
const result = ref('')
const resultData = ref<Row | null>(null)
const allowDuplicate = ref(false)
// 逐笔查重中「疑似重复」的行默认跳过，勾选的行号随确认提交后仍导入。
const confirmRows = ref<number[]>([])
const bankAccount = ref('')
const accountRequired = ref(false)
const knownAccounts = ref<string[]>([])
// 启用 AI 后，都可以直接上传其他格式的表格；允许发送整页时还可以上传 PDF 和照片。
const ai = ref<Row>({ ready: false, documents: false, name: '' })
const accept = computed(() => {
  const base = billImport.value ? ['.csv', '.xls', '.xlsx'] : bankImport.value ? ['.xls', '.xlsx'] : ['.csv', '.xlsx']
  return [...new Set([...base, ...(ai.value.ready ? ['.xls', '.xlsx', '.csv', '.txt'] : []), ...(ai.value.documents ? ['.pdf', '.docx', '.ofd', '.jpg', '.jpeg', '.png'] : [])])].join(',')
})
const lastFile = ref<File | null>(null)
const feedbackStart = ref<HTMLElement>()
let confirmationKey = ''
const resultDestination = computed(() => resultData.value ? importResultDestination(props.resource, resultData.value) : null)
const hasResultRecord = computed(() => !!resultDestination.value && (resultDestination.value.query?.focus || (props.resource === 'projects' && /^\/projects\/\d+$/.test(resultDestination.value.path))))
const project = ref<Row | null>(null)
const mismatch = ref<ReturnType<typeof templateMismatch>>(null)
// 项目页各面板的项目筛选参数名不同，统一解析当前项目。
const scopedProject = computed(() => scopedImportProject(props.params, props.projectId))
const destination = computed(() => mismatch.value ? importDestination(mismatch.value.resource, scopedProject.value) : null)
const title = computed(() => `导入${layout.value?.title || importTitles[props.resource] || '资料'}`)
let generation = 0
onBeforeUnmount(() => { generation++ })
const layout = ref<Row | null>(null)
const mappings = computed(() => (layout.value?.columns || []).map((column: Row) => ({
  ...column,
  table: (props.tableColumns || []).filter(c => column.table_keys.includes(c.key)).map(c => c.label).join('、') || '单据明细 / 新增时填写',
})))
const generatedColumns = computed(() => (props.tableColumns || []).filter(c => !(layout.value?.columns || []).some((field: Row) => field.table_keys.includes(c.key))).map(c => c.label).join('、'))
const canImportTime = ref(false)
watch([() => props.resource, scopedProject, () => user.value?.id], async (_, __, onCleanup) => {
  let current = true
  onCleanup(() => { current = false })
  canImportTime.value = false
  if (props.resource !== 'time' || manager() || !user.value?.id) return
  try {
    // 只取项目在执行中、交付中或已验收的任务（与 can_confirm 的项目状态口径一致），不被排在前面的草稿、报价项目任务误判。
    const result = await read('/business/tasks/', { supervisor: user.value.id, project_open: 'true', ...(scopedProject.value ? { project: scopedProject.value } : {}), page_size: 1 })
    if (current) canImportTime.value = result.results?.some((task: Row) => task.can_confirm) === true
  } catch { /* 查询失败不显示代录入口；服务端确认时仍逐项重新鉴权。 */ }
}, { immediate: true })
const importable = computed(() => props.allowImport && canImportResource(props.resource) && (props.resource !== 'time' || manager() || canImportTime.value))
const bankImport = computed(() => props.resource === 'bank-records')
const billImport = computed(() => props.resource === 'acceptance-bills')
const invoiceImport = computed(() => props.resource === 'invoices')
const duplicateRows = computed<Row[]>(() => preview.value?.duplicate_rows || [])
// 全部行都会被跳过（已登记或疑似重复未勾选）时没有可导入的记录。
const nothingNew = computed(() => !!duplicateRows.value.length && duplicateRows.value.length >= Number(preview.value?.count || 0) && duplicateRows.value.every((item: Row) => item.kind === 'skip' || !confirmRows.value.includes(item.row)))
const hasStatus = computed(() => bankImport.value || (preview.value?.rows || []).some((row: Row) => row.status))
// 收付款类模板字段多，财务常误拿网银流水来套；在这些入口提示银行流水的正确入口。
const bankStatementHint = computed(() => ['payments', 'entries', 'reconciliations'].includes(props.resource))
watch([() => props.resource, scopedProject], () => { generation++; layout.value = null; preview.value = null; project.value = null; opened.value = false; busy.value = false; error.value = ''; result.value = ''; resultData.value = null; allowDuplicate.value = false; confirmRows.value = []; mismatch.value = null; bankAccount.value = ''; accountRequired.value = false; lastFile.value = null })
watch(opened, value => { if (!value) { generation++; preview.value = null; mismatch.value = null; busy.value = false; bankAccount.value = ''; accountRequired.value = false; lastFile.value = null } })
watch(importable, value => { if (!value) opened.value = false })
watch([preview, error, result], async () => {
  if (!opened.value || (!preview.value && !error.value && !result.value)) return
  await nextTick()
  feedbackStart.value?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' })
})
async function openImport() {
  if (!importable.value) return
  opened.value = true
  preview.value = null
  mismatch.value = null
  error.value = ''
  result.value = ''
  resultData.value = null
  allowDuplicate.value = false
  confirmRows.value = []
  bankAccount.value = ''
  accountRequired.value = false
  lastFile.value = null
  layout.value = null
  if (bankImport.value) {
    try {
      const data = await read(`${props.path}accounts/`)
      if (data?.ai) ai.value = data.ai
      if (Array.isArray(data?.accounts)) knownAccounts.value = data.accounts.map(String)
    } catch { /* 账号联想读取失败不影响正常导入。 */ }
    return
  }
  busy.value = true
  const id = ++generation
  try {
    const data = await read(`${props.path}import-schema/`)
    if (id !== generation) return
    layout.value = data
    if (data.ai) ai.value = data.ai
    if (scopedProject.value) {
      const context = await read(`/business/projects/${scopedProject.value}/`)
      if (id === generation) project.value = context
    }
  } catch (e) { if (id === generation) error.value = message(e) } finally { if (id === generation) busy.value = false }
}
async function file(template = false, chosen = 'xlsx') {
  busy.value = true
  error.value = ''
  try {
    await download(template ? `${props.path}import-template/` : (props.exportPath || `${props.path}export/`),
      template ? `${layout.value?.title || importTitles[props.resource] || '资料'}导入模板.${chosen}` : exportFilename(props.resource, chosen), { ...(template ? {} : props.params), file_format: chosen })
  } catch (e) { error.value = message(e) } finally { busy.value = false }
}
async function guide() {
  busy.value = true
  error.value = ''
  try {
    await download(`${props.path}import-template/`, `${layout.value?.title || props.resource}导入填写说明.html`, { file_format: 'html' })
  } catch (e) { error.value = message(e) } finally { busy.value = false }
}
function isAccountRequiredError(err: unknown): boolean {
  const raw = (err as { response?: { data?: Row } })?.response?.data?.account_required
  if (raw === true || String(raw ?? '').toLowerCase() === 'true') return true
  return Array.isArray(raw) && raw.length > 0 && String(raw[0]).toLowerCase() === 'true'
}
async function submitFile(selected: File, mapping?: Row) {
  busy.value = true
  error.value = ''
  preview.value = null
  result.value = ''
  resultData.value = null
  allowDuplicate.value = false
  confirmRows.value = []
  accountRequired.value = false
  lastFile.value = selected
  confirmationKey = requestKey()
  const id = ++generation
  mismatch.value = null
  try {
    const data = new FormData()
    data.append('file', selected)
    if (bankImport.value && bankAccount.value.trim()) data.append('account', bankAccount.value.trim())
    if (mapping) data.append('mapping', JSON.stringify(mapping))
    const response = await write(`${props.path}import-file/`, data, requestKey())
    if (id === generation) preview.value = response
  } catch (e) {
    if (id === generation) {
      accountRequired.value = bankImport.value && isAccountRequiredError(e)
      mismatch.value = templateMismatch(e)
      error.value = mismatch.value?.message || message(e)
    }
  } finally { if (id === generation) busy.value = false }
}
async function upload(event: Event) {
  const input = event.target as HTMLInputElement
  const selected = input.files?.[0]
  if (!selected) return
  try {
    await submitFile(selected)
  } finally {
    input.value = ''
  }
}
async function retryWithAccount() {
  if (!lastFile.value || !bankAccount.value.trim() || busy.value) return
  await submitFile(lastFile.value)
}
async function confirm() {
  if (busy.value || !preview.value?.can_import || nothingNew.value || !importable.value || (preview.value.duplicate_import && !allowDuplicate.value)) return
  const id = ++generation
  busy.value = true
  error.value = ''
  try {
    const data = await write(`${props.path}import-confirm/`, { token: preview.value.token, ...(allowDuplicate.value && !bankImport.value && !billImport.value ? { allow_duplicate: true } : {}), ...(confirmRows.value.length ? { confirm_rows: confirmRows.value } : {}) }, confirmationKey)
    if (id !== generation) return
    result.value = billImport.value
      ? `成功导入 ${data.count} 条承兑汇票${data.skipped ? `，跳过 ${data.skipped} 条（已登记 ${data.skipped_existing ?? 0} 条，未生效/非收付票 ${data.skipped_invalid ?? 0} 条）` : ''}`
      : `成功导入 ${data.count} 条记录${bankImport.value || data.skipped != null ? `，跳过${invoiceImport.value ? '' : '已导入'} ${data.skipped ?? 0} 条` : ''}`
    resultData.value = data
    preview.value = null
    emit('changed')
  } catch (e) {
    if (id !== generation) return
    const detail = (e as { response?: { data?: Row } })?.response?.data
    const rows = detail?.rows
    if (detail?.duplicate_import && preview.value) {
      preview.value = { ...preview.value, duplicate_import: detail.duplicate_import }
      allowDuplicate.value = false
  confirmRows.value = []
      error.value = '预览后已有相同内容导入成功。本批尚未新增，请先核对记录；确需再次新增时请勾选确认。'
      return
    }
    if (Array.isArray(rows) && rows.length && preview.value) {
      // 确认时整批重新校验失败：把失败行并入预览，旧凭据作废，必须重新上传。
      const errors = rows.map((item: Row) => ({ ...item, row: Number(item.row) || item.row, fields: Array.isArray(item.fields) ? item.fields : [] }))
      preview.value = { ...preview.value, errors, error_file: detail?.error_file, can_import: false, token: null }
      error.value = '数据已变化，请修改文件后重新上传预览；本批未导入任何记录。'
    } else {
      error.value = message(e)
      const status = (e as { response?: { status?: number } })?.response?.status
      if (preview.value && status && [400, 403, 404, 409].includes(status)) {
        preview.value = { ...preview.value, can_import: false, token: null }
        error.value += ' 请重新上传预览后再确认。'
      }
    }
  } finally { if (id === generation) busy.value = false }
}
</script>
<template>
  <div class="transfer-tools">
    <!-- Collapsed into one menu so the toolbar leads with the entries that create work. -->
    <el-dropdown trigger="click" :persistent="false" @command="(name: string) => name === 'import' ? openImport() : file(false, name)">
      <el-button :loading="busy">{{ importable ? '导入导出 ▾' : '导出 ▾' }}</el-button>
      <template #dropdown
        ><el-dropdown-menu
          ><el-dropdown-item command="xlsx">导出 Excel</el-dropdown-item
          ><el-dropdown-item command="csv">导出 CSV</el-dropdown-item
          ><el-dropdown-item v-if="importable" command="import" divided>导入</el-dropdown-item
        ></el-dropdown-menu></template
      >
    </el-dropdown>
    <span v-if="error && !opened" role="alert">{{ error }}</span>
    <el-dialog v-model="opened" class="transfer-dialog" :title="title" width="min(1100px, 94vw)" :close-on-click-modal="false" :close-on-press-escape="!busy" :show-close="!busy" destroy-on-close>
      <p v-if="scopedProject" class="import-context"><strong>当前项目：{{ project ? `${project.name}（${project.code}）` : '当前页面所选项目' }}</strong>。文件中的项目编号仍会逐行校验，请核对是否与本次用途一致。</p>
      <p v-if="bankStatementHint" class="import-bank-hint">导入网银导出的银行流水？请到「收付款 → 银行流水与认领 → 导入导出 → 导入」直接上传原始文件，无需套用本模板；本模板用于按合同款项登记收付款。</p>
      <p v-if="bankImport">上传企业网银导出的 XLSX 或 XLS 原始流水（支持工商、华夏、招商、建设、农业、宁波银行，含表头及汇总），单文件最多 3000 行、5 MB。完整保留个人往来和手续费，不自动核销或指定项目；缺失户名进入待核实，相同交易重复上传会跳过。若导出文件未包含本方账号，可在下方补充填写本方银行账号；原文件已带账号时以原文件为准。</p>
      <div v-if="bankImport" class="bank-account-box" :class="{ 'bank-account-required': accountRequired }">
        <label class="bank-account-label">
          <span>本方银行账号（仅原文件不含账号时填写）：</span>
          <input v-model.trim="bankAccount" class="bank-account-input" type="text" placeholder="选填，6 至 40 位数字，如 10873000000431255" :disabled="busy" />
        </label>
        <div v-if="knownAccounts.length" class="bank-account-chips">
          <span class="muted">已导入账号：</span>
          <el-button v-for="acc in knownAccounts" :key="acc" size="small" plain :disabled="busy" @click="bankAccount = acc">{{ acc }}</el-button>
        </div>
        <el-button v-if="lastFile && bankAccount" type="primary" size="small" :loading="busy" @click="retryWithAccount">使用该账号重新预览</el-button>
      </div>
      <p v-else-if="billImport">支持下载标准承兑汇票模板（CSV / XLSX）填写，也支持直接上传企业网银导出的原始电票明细表（CSV / XLS / XLSX，自动识别银承/商承、收票/付票，并自动跳过失败或对方拒绝签收的记录），单文件最多 3000 行、5 MB。</p>
      <p v-else-if="invoiceImport">可直接上传税务系统（电子税务局 / 数电票平台）「全量发票查询」导出的原文件，无需改表头、删工作表或合计行；也可下载本系统模板填写。支持 CSV / XLSX，一次最多 1000 张发票、5 MB。作废、红字及往来单位未建档的发票会注明原因并跳过，不影响其他发票导入。</p>
      <p v-else>下载模板后填写，支持 CSV / XLSX，最多 1000 行、5 MB。人员可填姓名或账号，重名请填姓名（用户名）；其他引用使用编号，标明 ID 的列可从对应列表导出获取。日期填写 YYYY-MM-DD。</p>
      <template v-if="layout">
        <p><strong>{{ layout.title }}导入</strong> · {{ layout.entry }}</p>
        <div v-if="layout.quick_start" class="import-quick-start">
          <p><strong>① 先准备：</strong>{{ layout.quick_start.prepare }}</p>
          <p><strong>② 最少填什么：</strong>{{ layout.quick_start.minimum }}</p>
          <p><strong>③ 保存并上传：</strong>先核对预览中的项目、行数、数量和金额；有错误按文件行号修改后重新上传，通过后再确认导入。</p>
        </div>
        <p>{{ layout.note }}</p>
        <p>Excel 模板自带“填写说明”页和表头提示，打开先看操作指引，点击“开始填写”进入数据页。固定取值可下拉选择：单击第2行起的空白格，再点右侧▼；也可从说明页点“▼点此选择”跳过去。缺少必填内容会标红，CSV 不保留下拉选项。</p>
        <details class="import-field-guide"><summary>模板字段与页面列对应说明</summary>
          <BusinessTable label="模板填写说明" :data="mappings" max-height="260"><el-table-column prop="label" label="模板字段" class-name="import-template-field" min-width="160" /><el-table-column prop="required" label="是否必填" min-width="160" /><el-table-column prop="source" label="去哪找 / 怎么选" min-width="280" /><el-table-column prop="hint" label="填写说明" min-width="320" /><el-table-column prop="example" label="格式示例（请替换）" min-width="180" /><el-table-column prop="table" label="对应页面列" min-width="150" /></BusinessTable>
          <p v-if="generatedColumns">页面中的 {{ generatedColumns }} 由系统生成或业务操作维护，无需填写到新增模板中。</p>
        </details>
      </template>
      <el-button v-else-if="!bankImport" :loading="busy" @click="openImport">加载字段说明</el-button>
      <div class="toolbar"><el-button v-if="!bankImport" :disabled="busy || !layout" @click="file(true)">下载模板</el-button><el-button v-if="!bankImport" :disabled="busy || !layout" @click="guide">下载填写说明</el-button><label class="file-button">{{ preview ? '重新选择文件并预览' : '选择文件并预览' }}<input type="file" :accept="accept" :disabled="busy || (!bankImport && !layout)" @change="upload" /></label><details v-if="!bankImport"><summary>更多格式</summary><el-button :disabled="busy || !layout" @click="file(true, 'csv')">下载 CSV 模板</el-button></details></div>
      <p v-if="ai.ready && !billImport" class="muted">也可以直接上传其他格式的文件，由 AI（{{ ai.name }}）认出每一列，核对后再导入。{{ ai.documents ? '支持表格、PDF 和照片；PDF 和照片会整页发给' + (ai.document_name || ai.name) + '。' : '目前只发送表头和前几行；PDF 和照片需要管理员另外允许。' }}</p>
      <div ref="feedbackStart" class="import-feedback-start" aria-live="polite">
      <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
      <p v-if="mismatch"><router-link v-if="destination" :to="destination" @click="opened = false">前往{{ mismatch.title }}导入入口</router-link><span v-else>请联系具备相应权限的同事，在{{ mismatch.entry }}操作。</span> 切换入口后请核对导入对象，并重新选择文件。</p>
      <el-alert v-if="result" :title="result" type="success" :closable="false" role="status" />
      </div>
      <template v-if="preview">
        <ImportColumns v-if="preview.recognized" :recognized="preview.recognized" :busy="busy" @submit="lastFile && submitFile(lastFile, $event)" />
        <div v-if="preview.duplicate_import" class="import-duplicate" role="alert">
          <p>{{ preview.duplicate_import.message }}</p>
          <label><input v-model="allowDuplicate" type="checkbox" :disabled="busy" />我已核对现有记录，确认再次导入并新增相同内容</label>
        </div>
        <div v-if="duplicateRows.length" class="import-duplicate import-duplicate-rows">
          <p v-if="invoiceImport">以下发票不会直接导入：标注「跳过」的行请按说明处理；曾登记后作废的发票默认跳过，确需重新登记请勾选。</p>
          <p v-else>以下行与已登记记录重复：「已登记」的行确认时自动跳过；「疑似重复」的行默认跳过，确认不是同一笔的请勾选，勾选后仍会导入。</p>
          <template v-for="item in duplicateRows" :key="item.row">
            <label v-if="item.kind === 'suspect'"><input v-model="confirmRows" type="checkbox" :value="item.row" :disabled="busy" />{{ item.message }}，仍要导入</label>
            <p v-else>{{ item.message }}，跳过</p>
          </template>
        </div>
        <p v-if="preview.source_notice" class="import-source-notice" role="status"><strong>{{ preview.source_notice }}</strong></p>
        <p>共 {{ preview.count }} 条，确认时再次校验；任一行失败，整批不保存。预览有效期 30 分钟。<span v-if="resource === 'purchases'">文件 {{ preview.row_count }} 行明细合并为 {{ preview.count }} 张采购草稿，下方按原文件逐行显示。</span></p>
        <p v-if="preview.summary">{{ billImport ? '收票' : '收入' }} {{ preview.summary.income_count }} 笔 / {{ preview.summary.income }} 元；{{ billImport ? '付票' : '支出' }} {{ preview.summary.expense_count }} 笔 / {{ preview.summary.expense }} 元。{{ preview.summary.check }}</p>
        <!-- 银行导入：与已删除记录为同一笔的行照常跳过，这里说明原记录去向。 -->
        <div v-if="preview.notices?.length" class="import-notices"><p v-for="notice in preview.notices" :key="notice.row">{{ notice.message }}</p></div>
        <SimilarHints :hints="preview.similar_hints || []" note="不影响导入；要用已有的，请从文件里删掉这一行后重新上传。" />
        <ImportFeedback :rows="(preview.rows || []).map((row: Row) => ({ ...row, data: { ...row.data, status: row.status } }))" :columns="hasStatus ? [{ key: 'status', label: '导入状态' }, ...(preview.columns || [])] : (preview.columns || [])" :errors="preview.errors || []" :error-file="preview.error_file" :busy="busy" />
      </template>
      <template #footer><el-button :disabled="busy" @click="opened = false">关闭</el-button><router-link v-if="result && resultDestination" class="el-button el-button--primary" :to="resultDestination" @click="opened = false">{{ hasResultRecord ? (Number(resultData?.count) > 1 ? '查看首条导入记录' : '查看导入记录') : '关闭并查看列表' }}</router-link><el-button v-else-if="result" type="primary" @click="opened = false">关闭并查看列表</el-button><el-button v-else type="primary" :disabled="busy || !preview?.can_import || (!!preview?.duplicate_import && !allowDuplicate) || nothingNew" :loading="busy" @click="confirm">确认导入</el-button></template>
    </el-dialog>
  </div>
</template>
<style scoped>
.import-quick-start { padding: 4px 16px; border: 1px solid var(--brand-line); border-radius: 8px; background: var(--brand-wash-2); }
.import-duplicate { padding: 12px; margin-bottom: 12px; border: 1px solid #e6a23c; border-radius: 8px; background: #fdf6ec; }
.import-duplicate input { margin-right: 8px; }
.import-notices { max-height: 160px; overflow: auto; padding: 4px 12px; margin-bottom: 12px; border: 1px solid var(--brand-line); border-radius: 8px; background: var(--brand-wash-2); }
.import-notices p { margin: 4px 0; }
.bank-account-box { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; padding: 10px 12px; margin-bottom: 12px; border: 1px solid #d9e2ec; border-radius: 8px; background: #f8fafc; }
.bank-account-box.bank-account-required { border-color: #e6a23c; background: #fdf6ec; }
.bank-account-label { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 13px; }
.bank-account-input { width: min(320px, 100%); min-width: 220px; padding: 6px 10px; border: 1px solid var(--field-line); border-radius: var(--r-ctl); font-size: 13px; }
.bank-account-chips { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12px; }
/* 手机端：导入、批量删除等对话框内的操作按钮达到 40px 触控区。 */
@media (max-width: 600px) {
  .transfer-dialog .el-button { min-height: 40px; }
  .transfer-dialog .el-dialog__footer .el-button { min-width: 72px; }
}
</style>
