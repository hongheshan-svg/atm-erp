<script setup lang="ts">
import { ref, watch, computed } from 'vue'
import { read, write, saveBlob } from '../api'
import { message, requestKey } from '../utils/request'
import { money } from '../utils/money'
import type { Row } from '../types'

const props = defineProps<{ projectId?: number; revision: number }>()
const emit = defineEmits<{ changed: [] }>()
const modes = { open: '未结往来', suggested: '唯一候选', ambiguous: '有疑点', unreceived: '未收齐', settled: '已结清留档', all: '全部' }
const labels: Record<string, string> = { skip: '已有记录，跳过', match: '只匹配已有收付', pay: '补登记付款并匹配', receive: '补登记收款并匹配', cash: '补登记现金' }
const headers = ['款项ID', '银行流水ID', '本笔金额', '对账单ID', '现金日期', '现金凭证号']
const state = ref('open')
const search = ref('')
const cutoff = ref('')
const page = ref(1)
const result = ref<Row>({})
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const feedback = ref('')
const sheet = ref('')
const reason = ref('')
const preview = ref<Row>()
const editor = ref<HTMLDetailsElement>()
const draft = ref<Row[]>([])
const reviewError = ref('')
const pages = computed(() => Math.max(1, Math.ceil((result.value.count || 0) / 50)))
let seq = 0
let confirmKey = ''
const root = '/business/entries/history-'
async function load(target = 1) {
  const id = ++seq
  loading.value = true
  result.value = {}
  error.value = ''
  try {
    const data = await read(root + 'review/', { state: state.value, search: search.value.trim(), cutoff: cutoff.value, page: target, project: props.projectId || undefined })
    if (seq === id) { result.value = data; page.value = target }
  } catch (e) {
    if (seq === id) { error.value = message(e); result.value = {} }
  } finally { if (seq === id) loading.value = false }
}
watch(() => [props.revision, props.projectId], () => { preview.value = undefined; void load() }, { immediate: true })
watch(() => props.projectId, () => { sheet.value = ''; reason.value = ''; feedback.value = '' })
watch(sheet, () => { preview.value = undefined; reviewError.value = ''; feedback.value = '' }, { flush: 'sync' })

function template() {
  saveBlob(new Blob(['\ufeff' + headers.join('\t') + '\r\n'], { type: 'text/tab-separated-values;charset=utf-8' }), '历史接续.tsv')
}
function statement(row: Row) {
  if (row.kind !== 'payable' || row.bank?.payment) return null
  const confirmed = row.statements.filter((s: Row) => s.status === 'confirmed' && Number(s.left) >= Number(row.balance))
  return confirmed.length === 1 ? confirmed[0].id : undefined
}
function add(row: Row) {
  const rec = statement(row)
  if (rec === undefined || busy.value || loading.value) return
  const line = [row.entry, row.bank?.id || '', row.bank?.amount || row.balance, rec ?? '', '', ''].join('\t')
  if (!sheet.value.split('\n').includes(line)) sheet.value += (sheet.value ? '\n' : '') + line
  if (editor.value) editor.value.open = true
}
async function check() {
  if (busy.value) return
  busy.value = true
  reviewError.value = feedback.value = ''
  preview.value = undefined
  try {
    const lines = sheet.value.replace(/^\uFEFF/, '').split(/\r?\n/).filter(s => s.trim())
    if (lines[0]?.split('\t')[0] === headers[0]) lines.shift()
    const items = lines.map((line, i) => {
      const cols = line.split('\t').map(s => s.trim())
      const [entry, bank, amount, reconciliation, date, reference] = cols
      if (!entry || !amount || cols.length > 6 || (!bank && (!date || !reference))) throw new Error(`第 ${i + 1} 行请按模板填写，缺银行流水 ID 时须提供现金日期和凭证号。`)
      return { entry, bank, amount, reconciliation, date, reference }
    })
    if (!items.length || items.length > 100) throw new Error('每批请粘贴 1 至 100 行。')
    const source = sheet.value
    const project = props.projectId
    const data = await write(root + 'preview/', { items, project }, requestKey())
    if (source !== sheet.value || project !== props.projectId) return
    preview.value = data
    draft.value = items
    confirmKey = requestKey()
  } catch (e) { reviewError.value = message(e) }
  finally { busy.value = false }
}
async function confirm() {
  if (busy.value || !preview.value || !reason.value.trim()) return
  busy.value = true
  reviewError.value = ''
  try {
    const r = await write(root + 'confirm/', { items: draft.value, project: props.projectId, token: preview.value.token, reason: reason.value.trim() }, confirmKey)
    sheet.value = reason.value = ''
    preview.value = undefined
    emit('changed')
    feedback.value = `已补登记 ${r.created} 笔，仅匹配 ${r.matched} 笔，跳过 ${r.skipped} 笔。`
  } catch (e) { reviewError.value = message(e) }
  finally { busy.value = false }
}
</script>
<template>
  <section class="panel history">
    <h2>历史接续与银行核对</h2>
    <p>直接读取原单，日期仅筛选采购下单日或合同签约日（无合同取到期日）。收付、收货、开票及对账均显示当前进度。结清后自动留档，冲销后恢复未结。</p>
    <p class="muted">库存按原采购单补录实际收货。保修补买沿用原项目，凭售后任务领料。此处不增减库存、不生成采购或销售单。</p>
    <form class="tools" @submit.prevent="load()">
      <select v-model="state" aria-label="接续范围" @change="load()"><option v-for="(name, key) in modes" :key="key" :value="key">{{ name }}</option></select>
      <label>单据日期至 <input v-model="cutoff" type="date" /></label>
      <input v-model="search" aria-label="搜索历史单据" placeholder="项目、原 PO、合同号、户名或款项 ID" />
      <el-button native-type="submit" :loading="loading">查询</el-button>
      <router-link to="/finance?section=bank">银行流水与认领</router-link>
      <router-link to="/finance?section=reconciliations">付款对账</router-link>
      <router-link to="/purchases?section=monthly">月结对账</router-link>
    </form>
    <p v-if="error" role="alert">{{ error }}</p>
    <details ref="editor">
      <summary>批量接续 · 粘贴 Excel 或加入候选，先预览再确认</summary>
      <p>按下列六列粘贴，每批最多 100 行。银行流水 ID 指 ERP 内部编号。合并付款按款项拆行，分笔收付按流水拆行。采购付款必须先完成对账。仅真实现金业务可留空银行 ID，并填写日期和原凭证号。</p>
      <div class="tools"><b>{{ headers.join(' / ') }}</b><el-button @click="template">下载表头</el-button></div>
      <textarea v-model="sheet" :disabled="busy" rows="4" aria-label="历史接续明细" placeholder="从表格复制行，列间用制表符分隔。现金日期使用 YYYY-MM-DD。" />
      <div class="tools"><el-button :loading="busy" @click="check">预览核对</el-button><el-button :disabled="busy" @click="sheet = ''">清空明细</el-button></div>
      <p v-if="reviewError" role="alert">{{ reviewError }}</p>
      <template v-if="preview">
        <ol><li v-for="(r, i) in preview.rows" :key="i">
          <b>{{ labels[r.action] }}</b> · {{ r.project }} · {{ r.code }} · {{ r.title }} · {{ r.partner }} · {{ r.date }} · {{ r.reference }}
          · {{ r.kind === 'payable' ? '付' : '收' }} {{ money(r.amount) }} · 处理后剩余 {{ money(r.left) }}
        </li></ol>
        <p>请逐笔核对原始凭证。预览 15 分钟有效。确认会写入正式账，已登记的同笔流水只做匹配。任一行失败整批撤回。</p>
        <div class="tools">
          <input v-model="reason" :disabled="busy" maxlength="450" placeholder="核对依据（必填）" aria-label="核对依据" />
          <el-button type="primary" :disabled="!reason.trim()" :loading="busy" @click="confirm">已核对凭证，确认接续</el-button>
        </div>
      </template>
    </details>
    <p v-if="feedback" role="status">{{ feedback }}</p>
    <div class="tools">
      <span v-if="loading" role="status">正在核对原单和流水…</span>
      <span v-else>共 {{ result.count || 0 }} 条 · {{ page }} / {{ pages }} 页</span>
      <el-button :disabled="loading || page <= 1" @click="load(page - 1)">上一页</el-button>
      <el-button :disabled="loading || page >= pages" @click="load(page + 1)">下一页</el-button>
    </div>
    <div class="scroll">
      <table>
        <thead><tr><th>原单 / 款项 ID</th><th>项目 / 往来单位</th><th>收付进度</th><th>收货 / 票据 / 对账</th><th>银行核对建议</th></tr></thead>
        <tbody>
          <tr v-for="r in result.results" :key="r.entry">
            <td><router-link v-if="r.purchase" :to="'/purchases/' + r.purchase">{{ r.code }}</router-link><b v-else>{{ r.code }}</b>
              <div v-if="r.original_po && r.original_po !== r.code">原 PO {{ r.original_po }}</div>
              <div>{{ r.title }} · ID {{ r.entry }}</div>{{ r.date }}</td>
            <td>{{ r.project }}<div>{{ r.partner }}</div></td>
            <td>{{ r.kind === 'payable' ? '应付' : '应收' }} {{ money(r.net) }} · {{ r.payment_status }}
              <div>已登记 {{ money(r.paid) }}</div><b>剩余 {{ money(r.balance) }}</b></td>
            <td>{{ r.receipt }}<div>关联发票 {{ money(r.invoiced) }}</div>
              <div v-for="s in r.statements" :key="s.id">{{ s.status === 'confirmed' ? '已确认' : '待确认' }} {{ s.code }} · ID {{ s.id }} · 余 {{ money(s.left) }}</div>
              <small v-if="r.purchase && !r.settled && !r.statements.length">无可用对账单，请先核对</small></td>
            <td>{{ r.hint || (r.settled ? '已结清' : '无唯一候选，可人工核对') }}
              <div v-if="r.bank">ID {{ r.bank.id }} · {{ r.bank.date }} · {{ r.bank.reference }} · {{ money(r.bank.amount || r.balance) }}</div>
              <small v-if="r.bank && statement(r) === undefined">需先确认足额对账单，多张请按凭证手工分配。</small>
              <el-button v-else-if="r.bank" size="small" :disabled="busy || loading" @click="add(r)">加入核对</el-button></td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
<style scoped>
.history { min-width: 0; line-height: 1.65; overflow-wrap: anywhere; }
.tools { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin: 12px 0; }
.tools select { width: auto; min-width: 130px; }
.tools label { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; white-space: nowrap; }
.tools input[type='date'] { width: 152px; }
.tools input:not([type=date]) { width: min(100%, 300px); }
details { padding: 12px; border: 1px solid var(--el-border-color); border-radius: 8px; }
summary { color: var(--el-color-primary); cursor: pointer; }
textarea { width: 100%; margin-bottom: 10px; }
.scroll { overflow: auto; }
table { border-collapse: collapse; width: 100%; min-width: 960px; font-variant-numeric: tabular-nums; }
td, th { padding: 10px; text-align: left; vertical-align: top; border-bottom: 1px solid var(--el-border-color); }
td { min-width: 155px; max-width: 245px; }
[role=alert] { color: var(--el-color-danger); }
</style>
