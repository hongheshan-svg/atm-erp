<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { download, read, write } from '../api'
import { can, user } from '../session'
import type { Row } from '../types'
import { dateTimeText } from '../utils/datetime'
import { pageSize } from '../pagination'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'
import BusinessTable from './BusinessTable.vue'
import ImportColumns from './ImportColumns.vue'
import InboxFolderDialog from './InboxFolderDialog.vue'
import InboxSorter from './InboxSorter.vue'
import ListPagination from './ListPagination.vue'

// 收件目录：把银行流水、发票和业务表格拖进对应目录，系统读取、核对、入账；这里只列要人处理的。
const props = defineProps<{ revision: number }>()
const emit = defineEmits<{ changed: [] }>()
const route = useRoute()
const router = useRouter()
const data = ref<Row | null>(null)
const files = ref<Row>({ count: 0, results: [] })
const entries = ref<Row>({ count: 0, results: [] })
const filePage = ref(1)
const entryPage = ref(1)
const showAll = ref(false)
const selected = ref<number[]>([])
const busy = ref('')
const trial = ref<Row | null>(null)
async function tryFile(target: Row, event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file || busy.value) return
  input.value = ''
  trial.value = null
  const body = new FormData()
  body.append('file', file)
  body.append('trial', '1')
  busy.value = '正在试识别 ' + file.name
  error.value = ''
  try {
    const result = await write('/business/inbox/folders/' + target.id + '/upload/', body, requestKey())
    trial.value = { ...result, name: file.name }
  } catch (e) { error.value = message(e) }
  finally { busy.value = '' }
}
const error = ref('')
const dragging = ref(0)
const editing = ref(false)
const folder = ref<Row | null>(null)
let sequence = 0
let stopped = false
onBeforeUnmount(() => { stopped = true; sequence++ })

const focus = computed(() => String(route.query.file || ''))
const focused = computed<Row | null>(() => focus.value ? files.value.results.find((row: Row) => String(row.id) === focus.value) || null : null)
const claimFiles = ref<number[]>([])
const claimPreview = ref<Row | null>(null)
const claimError = ref('')
const claimFolder = computed(() => files.value.results.find((row: Row) => claimFiles.value.includes(row.id))?.folder)
const hasTickets = computed(() => files.value.results.some((row: Row) => row.claim_ready))
const account = computed(() => [user.value?.id, user.value?.role, ...(user.value?.roles || [])].join('/'))
watch(account, () => {
  claimPreview.value = null
  files.value = { count: 0, results: [] }
  entries.value = { count: 0, results: [] }
  data.value = trial.value = null
  error.value = ''
  void load()
}, { flush: 'sync' })
watch(files, () => { claimFiles.value = []; claimPreview.value = null })
async function reviewClaim(ids: number[]) {
  if (busy.value) return
  const current = sequence
  busy.value = '正在核对票号和费用归属…'
  error.value = claimError.value = ''
  try {
    const result = await write('/business/inbox/claims/', { files: ids }, requestKey())
    if (current !== sequence) return
    claimPreview.value = { ...result, suggested: result.project, files: ids, owner: account.value, project: result.project ?? '', key: requestKey() }
  } catch (e) { if (current === sequence) error.value = message(e) }
  finally { busy.value = '' }
}
async function submitClaim() {
  const draft = claimPreview.value
  if (!draft || busy.value || draft.owner !== account.value || draft.project === '' || !draft.title.trim()) return
  busy.value = '正在提交报销并附上原件…'
  claimError.value = ''
  try {
    const { files, review_id, project, title } = draft
    const result = await write('/business/inbox/claims/', { files, review_id, project: project || null, title }, draft.key)
    if (stopped || draft.owner !== account.value) return
    claimPreview.value = null
    ElMessage.success('已提交报销 ' + result.code + '，原件已附上。')
    emit('changed')
    await load()
  } catch (e) { if (draft === claimPreview.value) claimError.value = message(e) }
  finally { busy.value = '' }
}
const samplePage = ref(1)
const sampleLimit = 100
const sampleRows = computed<Row[]>(() => focused.value?.sample?.rows || [])
const visibleRows = computed(() => sampleRows.value.slice((samplePage.value - 1) * sampleLimit, samplePage.value * sampleLimit))
watch([focus, () => focused.value?.review_id, () => sampleRows.value.length], () => { samplePage.value = 1 })
const search = ref('')
const folders = computed<Row[]>(() => (data.value?.folders || []).filter((row: Row) => row.is_active || data.value?.editable))

const displayed = computed(() => {
  const query = search.value.trim().toLowerCase()
  return folders.value.filter(row => !query || [row.name, row.flow_label, ...(row.role_labels || [])].join(' ').toLowerCase().includes(query))
})
function blocked(row: Row) {
  if (row.files) return '已有收件记录，请在设置中停用'
  if (row.drop_user || row.mail_from?.length) return '请先在设置中解除共享和邮件投递'
  return ''
}
async function deleteFolder(row: Row) {
  if (!data.value?.editable || busy.value || blocked(row) || !row.revision) return
  try {
    await ElMessageBox.confirm('确认删除空目录「' + row.name + '」？删除后将无法向此目录上传，升级也不会自动重建。', '删除收件目录', {
      type: 'warning', confirmButtonText: '删除空目录', cancelButtonText: '取消', distinguishCancelAndClose: true
    })
  } catch { return }
  if (stopped) return
  if (await run('正在删除空目录…', () => write('/business/inbox/folders/' + row.id + '/', { revision: row.revision }, requestKey(), 'delete'))) {
    search.value = ''
    ElMessage.success('空目录已删除')
  }
}

async function load() {
  const current = ++sequence
  try {
    const scope = focus.value ? { file: focus.value } : {}
    const [overview, received, rows] = await Promise.all([
      read('/business/inbox/folders/'),
      read('/business/inbox/files/', { ...scope, page: filePage.value, page_size: pageSize.value }),
      read('/business/inbox/entries/', { ...scope, page: entryPage.value, page_size: pageSize.value, ...(showAll.value && focus.value ? { view: 'all' } : {}) }),
    ])
    if (current !== sequence) return
    data.value = overview
    files.value = received
    entries.value = rows
    selected.value = []
  } catch (e) { if (current === sequence) error.value = message(e) }
}
watch([() => props.revision, focus, filePage, entryPage, showAll], load, { immediate: true })
watch(pageSize, () => { filePage.value = entryPage.value = 1; void load() })
// 打开一份文件时列出它的每一行；回到全部文件时只列要人处理的。
watch(focus, value => { filePage.value = entryPage.value = 1; showAll.value = !!value }, { immediate: true, flush: 'sync' })
function open(id: number | null) {
  void router.replace({ query: { ...route.query, file: id === null ? undefined : String(id) } })
}

async function run(label: string, work: () => Promise<unknown>) {
  if (busy.value) return false
  busy.value = label
  error.value = ''
  try { await work(); return true } catch (e) { error.value = message(e); return false } finally { busy.value = ''; if (!stopped) { emit('changed'); await load() } }
}
// 大文件一次做不完，服务端返回 more 和 since，接着做到完为止。
async function act(id: number, name: string, body: Row = {}) {
  let row = await write(`/business/inbox/files/${id}/${name}/`, body, requestKey())
  while (row.more && !stopped) {
    busy.value = `正在处理 ${row.name}：已入账 ${row.posted} 行，请不要关闭页面…`
    const { mapping: _mapping, ...rest } = body
    row = await write(`/business/inbox/files/${id}/${name}/`, { ...rest, since: row.since }, requestKey())
  }
  return row
}
async function uploadOne(target: Row, file: File, key: string) {
  const body = new FormData()
  body.append('file', file)
  if (target.revision) body.append('revision', target.revision)
  const row = await write(`/business/inbox/folders/${target.id}/upload/`, body, key)
  if (row.more && !stopped) return act(row.id, 'process', { since: row.since })
  return row
}
async function put(target: Row, list: FileList | null | undefined) {
  const chosen = [...(list || [])]
  if (!chosen.length || !target.is_active) return
  const failed: string[] = []
  await run('正在上传…', async () => {
    const owner = user.value?.id
    for (const [index, file] of chosen.entries()) {
      if (stopped || owner !== user.value?.id) break
      busy.value = `正在处理 ${file.name}（${index + 1}/${chosen.length}）…`
      try {
        await uploadOne(target, file, requestKey())
      } catch (e) { failed.push(`${file.name}：${message(e)}`) }
    }
    if (failed.length) throw new Error(failed.join('；'))
  })
}
function pick(target: Row, event: Event) {
  const input = event.target as HTMLInputElement
  void put(target, input.files).finally(() => { input.value = '' })
}
function drop(target: Row, event: DragEvent) {
  dragging.value = 0
  void put(target, event.dataTransfer?.files)
}
async function ask(title: string, text: string, label = '确定') {
  try {
    return (await ElMessageBox.prompt(text, title, { confirmButtonText: label, cancelButtonText: '取消', inputValidator: value => !!String(value || '').trim() || '请填写。' })).value.trim() as string
  } catch { return '' }
}
async function fill(row: Row) {
  const account = await ask('补填本方账号', '这份文件里没有本公司的银行账号，请填写它属于哪个账号。')
  if (account) await run('正在处理…', () => act(row.id, 'process', { account }))
}
async function passGap(row: Row) {
  const reason = await ask('余额接不上，仍要导入', '请先核对是否漏了前面的流水，或文件被改过。确认无误后写明依据：', '仍要导入')
  if (reason) await run('正在处理…', () => act(row.id, 'process', { gap_reason: reason }))
}
const again = (row: Row, body: Row = {}) => run('正在处理…', () => act(row.id, 'process', body))
async function post(row: Row) {
  const word = row.table ? '导入' : '入账'
  const effect = row.flow === 'bills' ? '这会登记已收付的承兑汇票。已启用财务自动办理时，确定项可在巡检时核销。' : ''
  try { await ElMessageBox.confirm(`将${word} ${row.ready} 行。${effect}${row.review ? '这份文件有看不清或核对不上的地方，请确认已和原件比对。' : ''}${row.table ? '导入后要更正，请到对应模块里逐条修改。' : '入账后仍可整份撤销。'}`, `确认${word}`, { confirmButtonText: word, cancelButtonText: '再看看' }) } catch { return }
  await run(`正在${word}…`, () => act(row.id, 'process', { post: true, ...(row.flow === 'bills' ? { review_id: row.review_id } : {}) }))
}
async function finish(row: Row) {
  try { await ElMessageBox.confirm(`“${row.name}”不再提醒。系统里不会因此登记任何内容，请确认已经另外办好或不用办。`, '标为已处理', { confirmButtonText: '标为已处理', cancelButtonText: '取消' }) } catch { return }
  await run('正在保存…', () => act(row.id, 'process', { post: true }))
}
const undoing = ref<Row | null>(null)
const undo = ref({ reason: '', void_records: false })
async function revert() {
  const row = undoing.value
  if (!row || !undo.value.reason.trim()) return
  if (await run('正在撤销…', () => act(row.id, 'revert', { reason: undo.value.reason.trim(), void_records: undo.value.void_records }))) { undoing.value = null; ElMessage.success('已撤销这份文件的入账。') }
}
async function remove(row: Row) {
  try { await ElMessageBox.confirm(`移除“${row.name}”？这份文件没有登记过任何业务记录。`, '移除文件', { confirmButtonText: '移除', cancelButtonText: '取消' }) } catch { return }
  if (await run('正在移除…', () => write(`/business/inbox/files/${row.id}/remove/`, {}, requestKey())) && focus.value) open(null)
}
async function dismiss() {
  const reason = await ask('标为不用处理', `已选 ${selected.value.length} 行。流水和发票本身不变，只是不再提醒。请写明原因：`)
  if (reason) await run('正在保存…', () => write('/business/inbox/entries/dismiss/', { ids: selected.value, reason }, requestKey()))
}
const restore = (row: Row) => run('正在保存…', () => write('/business/inbox/entries/dismiss/', { ids: [row.id], undo: true }, requestKey()))
const original = (row: Row) => run('正在下载…', () => download(`/business/inbox/files/${row.id}/download/`, row.name))
function record(row: Row) {
  if (row.bank) return { path: '/finance', query: { section: 'bank', project: 'all', resource: 'bank-records', focus: String(row.bank) } }
  if (row.invoice || row.flow === 'invoice') return { path: '/finance', query: { section: 'invoices' } }
  return null
}
const summary = (row: Row) => [`共 ${row.rows} 行`, row.known ? `${row.known} 行以前已导入` : '', row.invalid ? `${row.invalid} 行未生效或无需登记` : '', `${row.table ? '已导入' : '已入账'} ${row.posted}`, row.ready ? `等确认 ${row.ready}` : '', row.waiting ? `要人处理 ${row.waiting}` : ''].filter(Boolean).join(' · ')
const initialFlow = ref('')
const missing = computed<Row[]>(() => (data.value?.flows || []).filter((flow: Row) =>
  ['bank', 'invoice', 'bills', 'statement', 'quote', 'delivery', 'contract'].includes(flow.value)
  && !folders.value.some(item => item.is_active && item.flow === flow.value)))
function edit(row: Row | null, flow = '') { initialFlow.value = flow; folder.value = row; editing.value = true }
</script>

<template>
  <section class="inbox" aria-label="收件目录">
    <header class="inbox-head"><p class="muted">按当前岗位显示目录。点击“选择文件”或拖入文件，按目录提示核对后办理。合同、报价单和送货单读出后点“去处理”。已核对的本人票据可合并报销。</p><el-button v-if="data?.editable" @click="edit(null)">新建目录</el-button></header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <p v-if="busy" class="inbox-busy" role="status">{{ busy }}</p>
    <p v-if="data && !data.ai.ready" class="muted">AI 识别没有启用：目前只认已支持的网银原表、税务系统清单和确认过的格式。<router-link v-if="can(['admin'])" to="/settings?section=ai">去启用</router-link><span v-else>需要识别其他格式时，请联系管理员在设置里启用。</span></p>
    <p v-if="data && !folders.length">暂无可用的收件目录。{{ data.editable ? '先新建一个，例如“工行基本户流水”。' : '请联系管理员核对目录和岗位权限。' }}</p>
    <InboxSorter v-if="data && folders.some(row => row.is_active)" :key="user?.id" :folders="folders" :ai="data.ai"
      :busy="!!busy" :upload="uploadOne" @working="busy = $event" @changed="emit('changed'); load()" @open="open" />
    <div v-if="trial" class="panel" role="status">
      <strong>试识别 · {{ trial.name }} · {{ trial.source }}</strong>
      <p>未创建收件文件，未入账。<template v-if="trial.rows != null">共 {{ trial.rows }} 行，重复或待核 {{ trial.known }} 行。以下最多展示 10 行。</template></p>
      <p v-for="(note, i) in trial.notes" :key="i">{{ note }}</p>
      <ol><li v-for="(line, i) in trial.sample" :key="i">{{ line }}</li></ol>
      <el-button @click="trial = null">关闭试识别结果</el-button>
    </div>
    <div v-if="data?.editable && missing.length" class="panel">
      <strong>自动收件检查</strong>
      <p>以下流程还没有启用的目录。请选择要接收的单据，再设置岗位和来源。邮件中的发票、承兑汇票和银行流水须由财务确认。</p>
      <div class="toolbar"><el-button v-for="flow in missing" :key="flow.value" size="small" @click="edit(null, flow.value)">新建{{ flow.label }}目录</el-button></div>
    </div>
    <div v-if="folders.length > 4 || search" class="toolbar">
      <el-input v-model="search" clearable aria-label="搜索收件目录" placeholder="搜索目录、流程或岗位" style="max-width: 340px" />
      <span class="muted">显示 {{ displayed.length }} / {{ folders.length }} 个目录</span>
    </div>
    <p v-if="folders.length && !displayed.length">没有匹配的目录。<el-button link @click="search = ''">清除搜索</el-button></p>
    <div class="inbox-folders">
      <article v-for="item in displayed" :key="item.id" class="panel inbox-folder" :class="{ dragging: dragging === item.id, off: !item.is_active }" @dragover.prevent="dragging = item.id" @dragleave="dragging = 0" @drop.prevent="drop(item, $event)">
        <h3>{{ item.name }}<small>{{ item.flow_label }}{{ item.is_active ? '' : ' · 已停用' }}</small></h3>
        <p class="muted">{{ item.hint }}</p>
        <p>{{ item.flow === 'bills' ? (item.auto_post ? '已签收的网银原表自动登记，邮件和聊天文件先核对' : '财务核对后导入台账') : item.flow === 'statement' ? '按 PO 分批比对，自动登记取决于办理规则' : item.paper ? '读出后由人核对保存' : item.table ? (item.auto_post ? '核对无误的自动导入' : '读出后由人点“导入”') : item.auto_post ? '能确定的自动入账' : '只给建议，由财务点入账' }} · 可放文件：{{ ['管理员', ...item.role_labels].join('、') }}</p>
        <p v-if="data?.editable && item.intake" class="muted">{{ item.intake }}</p>
        <p v-if="item.drop_user && data?.drop && !data.drop.problem" class="muted">服务器文件夹：{{ item.drop_place }}</p>
        <div v-if="item.is_active && ['bank', 'invoice', 'bills', 'statement'].includes(item.flow)">
          <label class="file-button">试识别<input type="file" :accept="item.suffixes.join(',')" :disabled="!!busy" :aria-label="'试识别' + item.name" @change="tryFile(item, $event)" /></label>
          <small class="muted"> 不入账。需要时调用已配置的 AI 服务。</small>
        </div>
        <p v-if="item.waiting"><strong>{{ item.waiting }} 项要处理</strong></p>
        <div class="toolbar"><label v-if="item.is_active" class="file-button">选择文件或拖到这里<input type="file" multiple :accept="item.suffixes.join(',')" :disabled="!!busy" :aria-label="`放入${item.name}`" @change="pick(item, $event)" /></label><el-button v-if="data?.editable" text :disabled="!!busy" @click="edit(item)">设置</el-button>
          <el-button v-if="data?.editable && item.revision" text type="danger" :aria-label="'删除目录' + item.name" :disabled="!!busy || !!blocked(item)" @click="deleteFolder(item)">删除</el-button>
        </div>
        <small v-if="data?.editable && blocked(item)" class="muted">{{ blocked(item) }}</small>
      </article>
    </div>

    <div v-if="focus" class="toolbar"><el-button @click="open(null)">返回全部文件</el-button></div>
    <section v-if="focused" class="panel inbox-file" aria-label="文件处理结果">
      <h3>{{ focused.name }}</h3>
      <p><strong>{{ focused.status_label }}</strong><template v-if="focused.message">：{{ focused.message }}</template></p>
      <ImportColumns v-if="focused.recognized && focused.status === 'rejected'" :recognized="focused.recognized" always submit-label="对应关系正确，开始处理" :busy="!!busy" @submit="again(focused!, { mapping: $event })" />
      <div v-if="focused.sample" :key="samplePage" class="inbox-sample" tabindex="0" role="region" aria-label="读出的内容">
        <table><thead><tr><th>行</th><th v-for="name in focused.sample.columns" :key="name">{{ name }}</th></tr></thead>
          <tbody><tr v-for="line in visibleRows" :key="line.row"><td>{{ line.row }}<small v-if="line.status" class="inbox-sub">{{ line.status }}</small></td><td v-for="(value, index) in line.values" :key="index">{{ value || '—' }}</td></tr></tbody></table>
      </div>
      <el-pagination v-if="sampleRows.length > sampleLimit" v-model:current-page="samplePage" :page-size="sampleLimit" :total="sampleRows.length" layout="prev, pager, next, total" :pager-count="5" small aria-label="核对明细翻页" />
      <p v-if="focused.sample && focused.rows > focused.sample.rows.length" class="muted">只列出前 {{ focused.sample.rows.length }} 行，共 {{ focused.rows }} 行。</p>
      <p v-if="focused.flow === 'bills' && focused.review" class="inbox-warn">请核实原件、交易对手、签收状态和子票区间。只登记已生效的票据。</p>
      <p v-else-if="focused.review" class="inbox-warn">这份文件里有看不清或核对不上的地方，不会自动入账。请和原件比对后再确认。</p>
    </section>

    <h3>{{ focus ? '文件' : '收到的文件' }}</h3>
    <div v-if="hasTickets" class="inbox-head">
      <span>勾选同一目录的本人票据，一次最多 20 份原件。</span>
      <el-button type="primary" :disabled="!!busy || !claimFiles.length" @click="reviewClaim(claimFiles)">合并报销（{{ claimFiles.length }}）</el-button>
    </div>
    <BusinessTable label="收到的文件" :data="files.results" empty-text="还没有收到文件">
      <el-table-column v-if="hasTickets" label="选票" width="60"><template #default="{ row }">
        <input v-if="row.claim_ready" v-model="claimFiles" type="checkbox" :value="row.id" :aria-label="'选择报销 ' + row.name"
          :disabled="!!busy || (claimFolder && claimFolder !== row.folder) || (claimFiles.length >= 20 && !claimFiles.includes(row.id))" />
      </template></el-table-column>
      <el-table-column label="文件" min-width="220"><template #default="{ row }"><router-link class="inbox-name" :to="{ query: { ...route.query, file: String(row.id) } }">{{ row.name }}</router-link><small class="inbox-sub">{{ row.folder_name }} · <template v-if="row.recognition">{{ row.recognition }} · </template> {{ row.mailed_from ? `邮件 ${row.mailed_from}` : row.uploaded_by }} · {{ dateTimeText(row.uploaded_at) }}</small></template></el-table-column>
      <el-table-column label="结果" min-width="280"><template #default="{ row }"><strong :class="{ 'inbox-warn': row.status === 'rejected' }">{{ row.finished || row.status !== 'done' ? row.status_label : '没有处理完' }}</strong><small v-if="row.status !== 'rejected' && !row.paper" class="inbox-sub">{{ summary(row) }}</small><small v-if="row.message" class="inbox-sub">{{ row.message }}</small></template></el-table-column>
      <el-table-column label="操作" min-width="230"><template #default="{ row }"><div class="inbox-actions">
        <el-button v-if="row.ready && row.table && !focus" type="primary" size="small" @click="open(row.id)">查看并导入</el-button>
        <el-button v-else-if="row.ready" type="primary" size="small" :disabled="!!busy" @click="post(row)">{{ row.table ? '导入' : '入账' }} {{ row.ready }} 行</el-button>
        <router-link v-if="row.flow === 'bills'" class="el-button el-button--small" to="/finance?section=bills">承兑汇票台账</router-link>
        <el-button v-if="row.claim_ready" type="primary" size="small" :disabled="!!busy" @click="reviewClaim([row.id])">发起报销</el-button>
        <router-link v-if="row.statement_review" class="el-button el-button--small" :to="row.statement_review">复查本批对账</router-link>
        <router-link v-if="row.link" class="el-button el-button--small" :class="{ 'el-button--primary': !row.claim_ready }" :to="row.link">去处理</router-link>
        <el-button v-if="row.link" size="small" :disabled="!!busy" @click="finish(row)">标为已处理</el-button>
        <el-button v-if="row.account_required" type="primary" size="small" :disabled="!!busy" @click="fill(row)">补填账号</el-button>
        <el-button v-else-if="row.gap" size="small" :disabled="!!busy" @click="passGap(row)">核对后仍要导入</el-button>
        <el-button v-else-if="row.recognized && row.status === 'rejected'" type="primary" size="small" @click="open(row.id)">核对列</el-button>
        <span v-if="row.ticket_readonly" class="inbox-sub">仅上传人可办理报销</span>
        <el-button v-else-if="(['ticket', 'statement'].includes(row.flow) && row.status === 'pending') || !row.finished || row.status === 'rejected' || row.status === 'reverted' || (row.flow === 'bills' && row.status === 'pending') || row.waiting" size="small" :disabled="!!busy" @click="again(row)">重新处理</el-button>
        <el-button size="small" text :disabled="!!busy" @click="original(row)">下载原件</el-button>
        <el-button v-if="row.status === 'done' && row.posted && !row.table" size="small" text type="danger" :disabled="!!busy" @click="undoing = row; undo = { reason: '', void_records: false }">整份撤销</el-button>
        <el-button v-if="!row.ticket_readonly && ['pending', 'rejected'].includes(row.status)" size="small" text type="danger" :disabled="!!busy" @click="remove(row)">移除</el-button>
      </div></template></el-table-column>
    </BusinessTable>
    <ListPagination :page="filePage" :total="files.count" @change="filePage = $event" />

    <template v-if="!focused?.table && !focused?.paper">
    <div class="inbox-head"><h3>{{ showAll && focus ? '每一行的去向' : '要人处理的' }}（{{ entries.count }}）</h3><label v-if="focus" class="inbox-check"><input v-model="showAll" type="checkbox" />显示全部行</label><el-button v-if="selected.length" :disabled="!!busy" @click="dismiss">把选中的 {{ selected.length }} 行标为不用处理</el-button></div>
    <BusinessTable label="文件明细" :data="entries.results" empty-text="没有要处理的行">
      <el-table-column label="" width="46"><template #default="{ row }"><input v-if="row.waiting" v-model="selected" type="checkbox" :value="row.id" :aria-label="`选择第 ${row.row} 行`" /></template></el-table-column>
      <el-table-column label="日期" min-width="110" prop="date" />
      <el-table-column label="对方 / 摘要" min-width="200"><template #default="{ row }">{{ row.name || '—' }}<small class="inbox-sub">{{ row.memo || row.number }}</small></template></el-table-column>
      <el-table-column label="金额" min-width="120" align="right"><template #default="{ row }">{{ row.amount == null ? '—' : money(row.amount) }}</template></el-table-column>
      <el-table-column label="情况" min-width="280"><template #default="{ row }"><strong>{{ row.status_label }}</strong><small class="inbox-sub">{{ row.note }}</small><small v-if="!focus" class="inbox-sub">{{ row.file_name }} 第 {{ row.row }} 行</small></template></el-table-column>
      <el-table-column label="操作" min-width="110"><template #default="{ row }"><router-link v-if="record(row)" :to="record(row)!">{{ row.waiting ? '去处理' : '查看' }}</router-link><el-button v-if="row.dismissed" link type="primary" :disabled="!!busy" @click="restore(row)">恢复提醒</el-button></template></el-table-column>
    </BusinessTable>
    <ListPagination :page="entryPage" :total="entries.count" @change="entryPage = $event" />
    </template>

    <InboxFolderDialog v-if="data" v-model="editing" :folder="folder" :initial-flow="initialFlow" :flows="data.flows" :trial="data.trial" :drop="data.drop" @saved="load" />
    <el-dialog :model-value="!!claimPreview" title="核对报销" width="min(640px, 94vw)" :close-on-click-modal="false"
      :show-close="!busy" :close-on-press-escape="!busy" @update:model-value="claimPreview = null">
      <template v-if="claimPreview">
        <strong>{{ claimPreview.files.length }} 份原件 · {{ claimPreview.items.length }} 张票据 · 合计 ¥{{ money(claimPreview.amount) }}</strong>
        <p>{{ claimPreview.category_label }} · 费用日期 {{ claimPreview.expense_date }}，按最晚票据日期填写。</p>
        <div style="max-height: 30vh; overflow: auto; overflow-wrap: anywhere">
          <p v-for="item in claimPreview.items" :key="item.number">
            <b>¥{{ money(item.amount) }}</b> · {{ item.date }} · {{ item.seller || item.file }}
            <small class="inbox-sub">{{ item.number }} · {{ item.file }}</small>
          </p>
        </div>
        <label class="claim-field">报销事由<el-input v-model="claimPreview.title" :disabled="!!busy" maxlength="150" /></label>
        <label class="claim-field">费用归属
            <el-select v-model="claimPreview.project" :disabled="!!busy" placeholder="请选择项目或公司日常费用" filterable>
              <el-option label="公司日常费用" :value="0" />
              <el-option v-for="p in claimPreview.projects" :key="p.id" :value="p.id" :label="p.label" />
            </el-select>
            <small class="inbox-sub">{{ claimPreview.basis && claimPreview.suggested === claimPreview.project ? claimPreview.basis : '请核对归属，不同项目请分开报销。' }}</small>
        </label>
        <el-alert v-if="claimError" type="error" :title="claimError" :closable="false" />
      </template>
      <template #footer v-if="claimPreview">
        <el-button :disabled="!!busy" @click="claimPreview = null">取消</el-button>
        <el-button type="primary" :loading="!!busy" :disabled="claimPreview.project === '' || !claimPreview.title.trim()" @click="submitClaim">提交报销并附原件</el-button>
      </template>
    </el-dialog>
    <el-dialog :model-value="!!undoing" title="整份撤销入账" width="min(520px, 94vw)" @update:model-value="undoing = null">
      <p>撤销“{{ undoing?.name }}”入账产生的匹配、收付款和发票登记；人工另外做的不受影响。</p>
      <label class="field">原因<input v-model="undo.reason" maxlength="300" aria-label="撤销原因" /></label>
      <label v-if="undoing?.flow === 'bank'" class="inbox-check"><input v-model="undo.void_records" type="checkbox" />银行流水也一起作废（只在传错文件时勾选；作废后同一笔不能再次导入）</label>
      <template #footer><el-button @click="undoing = null">取消</el-button><el-button type="danger" :loading="!!busy" :disabled="!undo.reason.trim()" @click="revert">撤销入账</el-button></template>
    </el-dialog>
  </section>
</template>

<style scoped>
.inbox { display: grid; gap: 12px; }
.inbox > * { min-width: 0; margin-block: 0; }
.claim-field { display: grid; gap: 4px; margin: 12px 0; }
.inbox-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 16px; }
.inbox-head p, .inbox-head h3 { margin: 0; }
.inbox-busy { padding: 8px 12px; border-radius: 8px; background: var(--brand-wash-2); }
.inbox-folders { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 12px; }
.inbox-folder { margin: 0; border: 1px dashed var(--brand-line); }
.inbox-folder.dragging { border-color: var(--el-color-primary); background: var(--brand-wash-2); }
.inbox-folder.off { opacity: 0.65; }
.inbox-folder h3 { margin: 0 0 6px; }
.inbox-folder h3 small { margin-left: 8px; color: #64748b; font-weight: 400; }
.inbox-folder p { margin: 6px 0; font-size: 13px; }
.inbox-file { margin: 0; }
.inbox-sample { max-height: 50vh; overflow: auto; border: 1px solid var(--surface-border); border-radius: 8px; }
.inbox-sample table { width: 100%; border-collapse: collapse; font-size: 13px; }
.inbox-sample th, .inbox-sample td { padding: 8px 10px; border-bottom: 1px solid var(--surface-border); text-align: left; white-space: nowrap; }
.inbox-sample th { position: sticky; top: 0; background: var(--brand-wash-2); }
.inbox-sub { display: block; color: #64748b; overflow-wrap: anywhere; }
.inbox-name { font-weight: 600; overflow-wrap: anywhere; }
.inbox-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.inbox-actions .el-button { margin: 0; }
.inbox-warn { color: #a85d00; }
.inbox-check { display: flex; align-items: center; gap: 8px; margin-top: 8px; }
.inbox-check input { width: auto; min-height: 0; flex: none; }
.field { display: grid; gap: 4px; font-size: 13px; }
@media (max-width: 600px) { .inbox .el-button { min-height: 40px; } }
</style>
