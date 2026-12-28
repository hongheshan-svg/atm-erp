<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { read, write } from '../api'
import { today } from '../forms'
import type { Row } from '../types'
import { allocate, byDue, cents, firstDue, sum, yuan } from '../utils/monthly-payment'
import { money } from '../utils/money'
import { shrinkPhoto } from '../utils/photo'
import { message, requestKey } from '../utils/request'

// 财务确认月度对账后，在这里一次登记几种付款方式。只登记已经付出去的钱，不发起付款。
const props = defineProps<{ supplier: number | string; month: string; name: string; kind?: string; purchases?: number[] }>()
const emit = defineEmits<{ saved: [result: Row] }>()
const PATH = '/business/reconciliations/supplier-monthly/payment/'
const METHODS: Record<string, string> = { bank: '银行转账', bank_acceptance: '银行承兑', commercial_acceptance: '商业承兑', cash: '现金', other: '其他' }

const info = ref<Row | null>(null), error = ref(''), open = ref(false), busy = ref(false), formError = ref('')
const lines = ref<Row[]>([]), amounts = ref<Record<string, string>>({}), edited = ref(false), reason = ref('')
const canRead = ref(false), reading = ref(''), notes = ref<string[]>([])
let alive = true, serial = 0, attempt = { body: '', key: '' }
onBeforeUnmount(() => { alive = false })

async function load() {
  error.value = ''
  try {
    const result = await read(PATH, { supplier: props.supplier, month: props.month, ...(props.kind ? { kind: props.kind } : {}) })
    if (alive) info.value = result
  } catch (e) { if (alive) error.value = message(e) }
}
onMounted(load)
read(`${PATH}read/`).then(status => { canRead.value = !!status?.ready && !!status.documents }).catch(() => {})

const inScope = (row: Row) => !props.purchases?.length || props.purchases.includes(row.purchase)
const orders = computed(() => byDue((info.value?.orders || []).filter(inScope)))
const available = computed(() => props.purchases?.length ? sum(orders.value.map(order => order.available)) : cents(info.value?.available))
const total = computed(() => sum(lines.value.map(line => line.amount)))
const planned = computed(() => sum(Object.values(amounts.value)))
const isBill = (method: string) => ['bank_acceptance', 'commercial_acceptance'].includes(method)
const sources = (line: Row): Row[] => line.method === 'bank' ? info.value?.banks || [] : isBill(line.method) ? (info.value?.bills || []).filter((bill: Row) => bill.method === line.method) : []
const taken = (line: Row, source: Row) => lines.value.some(other => other !== line && other.method === line.method && String(other.source) === String(source.id))
const smaller = (a: bigint, b: bigint) => a < b ? a : b
/** 除这一行以外，还能付多少。 */
const room = (line?: Row) => {
  const left = available.value - sum(lines.value.filter(other => other !== line).map(other => other.amount))
  return left > 0n ? left : 0n
}
const capped = (line: Row) => {
  const source = sources(line).find(row => String(row.id) === String(line.source))
  return yuan(source ? smaller(cents(source.remaining), room(line)) : room(line))
}

function spread() { edited.value = false; amounts.value = allocate(orders.value, total.value) }
function changed() { if (!edited.value) spread() }
function add() {
  lines.value.push({ id: ++serial, method: lines.value.length ? 'bank_acceptance' : 'bank', source: '', amount: yuan(room()), date: today(), account: '', reference: '', warnings: [], fresh: true })
  changed()
}
function remove(line: Row) { lines.value = lines.value.filter(other => other !== line); changed() }
function methodChanged(line: Row) { line.fresh = false; line.source = ''; line.account = ''; line.reference = '' }
function sourceChanged(line: Row) { line.fresh = false; if (line.source) { line.amount = capped(line); changed() } }
/** 上传回单或票据：识别结果填成几笔，财务核对后再确认，不直接入账。 */
async function choose(event: Event) {
  const input = event.target as HTMLInputElement, files = [...(input.files || [])]
  input.value = ''
  notes.value = []
  for (const [index, file] of files.entries()) {
    reading.value = files.length > 1 ? `正在识别 ${index + 1}/${files.length}…` : '正在识别…'
    try {
      const body = new FormData()
      body.append('supplier', String(props.supplier)); body.append('month', props.month)
      body.append('file', await shrinkPhoto(file))
      const result = await write(`${PATH}read/`, body, requestKey())
      if (!alive || !open.value) break
      fill(result, file.name)
    } catch (e) { if (alive) notes.value.push(`${file.name}：${message(e)}`) }
  }
  reading.value = ''
}
function fill(result: Row, name: string) {
  notes.value.push(...result.skipped.map((text: string) => `${name}：${text}`))
  for (const found of result.lines as Row[]) {
    const source = found.source ? String(found.source) : ''
    if (lines.value.some(line => source ? line.source === source && (line.method === 'bank') === (found.method === 'bank') : found.reference && line.reference === found.reference)) {
      notes.value.push(`${name}：${METHODS[found.method]} ${money(found.amount)} 已经填在下面，没有重复添加`)
      continue
    }
    if (lines.value.length >= 20) { notes.value.push(`${name}：一次最多 20 笔，其余请下次登记`); break }
    // 打开时自动带出的那一行还没动过，就用识别结果替换。
    lines.value = lines.value.filter(line => !line.fresh)
    lines.value.push({ id: ++serial, method: found.method, source, amount: found.amount, date: found.date, account: found.account, reference: found.reference, warnings: found.warnings, file: name, fresh: false })
  }
  changed()
}
function start() {
  notes.value = []
  lines.value = []; reason.value = ''; formError.value = ''; edited.value = false
  attempt = { body: '', key: '' }
  add(); open.value = true
}

function check(): string {
  for (const [index, line] of lines.value.entries()) {
    const where = `第 ${index + 1} 笔`
    if (!/^\d+(\.\d{1,2})?$/.test(String(line.amount).trim()) || cents(line.amount) <= 0n) return `${where}：请填写大于 0 的金额，最多两位小数。`
    if (line.source) continue
    if (!line.date) return `${where}：请填写付款日期。`
    if (line.method === 'bank' && !(line.account.trim() && line.reference.trim())) return `${where}：请填写付款账户和银行流水号，或选择已导入的银行流水。`
    if (isBill(line.method) && !line.reference.trim()) return `${where}：请填写票据号码，或选择已登记的票据。`
  }
  if (total.value > available.value) return `合计超过还可以付的 ${money(yuan(available.value))} 元。`
  for (const order of orders.value) {
    const value = String(amounts.value[order.reconciliation] ?? '').trim()
    if (value && !/^\d+(\.\d{1,2})?$/.test(value)) return `采购单 ${order.purchase_code}：金额格式不对。`
    if (cents(value) > cents(order.available)) return `采购单 ${order.purchase_code} 最多还能付 ${money(order.available)} 元。`
  }
  return planned.value === total.value ? '' : `分到采购单的合计 ${money(yuan(planned.value))} 元，与付款合计 ${money(yuan(total.value))} 元不一致。`
}

async function submit() {
  if (busy.value || reading.value) return
  formError.value = check()
  if (formError.value) return
  const body = {
    supplier: Number(props.supplier), month: props.month,
    payments: lines.value.map(line => ({
      method: line.method, amount: String(line.amount).trim(),
      ...(line.source ? { [line.method === 'bank' ? 'bank' : 'bill']: Number(line.source) }
        : { date: line.date, account: line.account.trim(), reference: line.reference.trim() }),
    })),
    orders: orders.value.filter(order => cents(amounts.value[order.reconciliation]) > 0n)
      .map(order => ({ reconciliation: order.reconciliation, amount: String(amounts.value[order.reconciliation]).trim() })),
    ...(reason.value.trim() ? { reason: reason.value.trim() } : {}),
  }
  // 内容没变就沿用同一个标识：网络中断后再点一次，不会记两遍。
  const text = JSON.stringify(body)
  if (attempt.body !== text) attempt = { body: text, key: requestKey() }
  busy.value = true
  try {
    const result = await write(PATH, body, attempt.key)
    if (!alive) return
    open.value = false
    emit('saved', result)
  } catch (e) { if (alive) formError.value = message(e) } finally { if (alive) busy.value = false }
}
</script>

<template>
  <el-alert v-if="error" :title="`付款情况没有读到：${error}`" type="error" :closable="false" role="alert" />
  <section v-if="info && cents(info.approved) > 0n" class="supplier-payment" aria-label="本月付款情况">
    <p><strong>整月付款情况</strong>：财务已确认 {{ money(info.approved) }} 元<template v-if="info.paid.length">，已付
      <template v-for="(row, index) in info.paid" :key="row.method">{{ index ? '、' : '' }}{{ row.label }} {{ money(row.amount) }}</template></template><template v-else>，还没有付款</template>，还可以付 <strong>{{ money(info.available) }}</strong> 元。</p>
    <p v-if="purchases?.length">已选采购单可付 <strong>{{ money(yuan(available)) }}</strong> 元，登记付款仅分配至所选单据。</p>
    <ul v-if="info.blocked.some(inScope)" class="blocked"><li v-for="row in info.blocked.filter(inScope)" :key="row.reconciliation">{{ row.purchase_code }}（{{ money(row.available) }} 元）暂时不能付：{{ row.reason }}</li></ul>
    <el-alert v-if="info.approval_notice" :title="info.approval_notice" type="warning" :closable="false" />
    <el-button v-if="orders.length" type="primary" @click="start">登记付款</el-button>
    <el-dialog v-model="open" :title="`登记付款 · ${name} · ${month}`" width="min(860px, 96vw)" :close-on-click-modal="false">
      <p class="muted">登记已经付出去的钱，系统不会发起付款。可以分几种方式付，也可以只付一部分。</p>
      <div v-if="canRead" class="voucher">
        <label class="file-button">{{ reading || '上传付款凭证自动填写' }}<input type="file" multiple accept=".pdf,.docx,.ofd,image/*" :disabled="busy || !!reading" aria-label="选择付款凭证" @change="choose"></label>
        <p class="muted">银行回单、承兑票据的截图或 PDF，可以一次选几份。整张图会发给 AI 服务商，只用来填表，凭证不会存进系统。请核对后再确认。</p>
      </div>
      <p v-else class="muted">管理员在“设置 → AI 识别”启用并允许识别 PDF 和照片后，可以上传付款凭证自动填写。</p>
      <ul v-if="notes.length" class="blocked" role="status"><li v-for="(text, index) in notes" :key="index">{{ text }}</li></ul>
      <fieldset v-for="(line, index) in lines" :key="line.id" class="pay-line" :disabled="busy">
        <legend>第 {{ index + 1 }} 笔<template v-if="line.file"> · {{ line.file }}</template></legend>
        <ul v-if="line.warnings.length" class="line-warnings"><li v-for="text in line.warnings" :key="text">{{ text }}</li></ul>
        <label>付款方式<select v-model="line.method" @change="methodChanged(line)"><option v-for="(label, value) in METHODS" :key="value" :value="value">{{ label }}</option></select></label>
        <label v-if="sources(line).length" class="wide">{{ line.method === 'bank' ? '银行流水' : '票据' }}<select v-model="line.source" @change="sourceChanged(line)">
          <option value="">系统里还没有，手工填写</option>
          <option v-for="source in sources(line)" :key="source.id" :value="String(source.id)" :disabled="taken(line, source)">剩 {{ money(source.remaining) }} · {{ source.date }} · {{ source.account ? `${source.account} · ` : '' }}{{ source.reference }}</option>
        </select></label>
        <label>金额（元）<input v-model="line.amount" inputmode="decimal" @input="line.fresh = false; changed()"></label>
        <template v-if="!line.source">
          <label>付款日期<input v-model="line.date" @input="line.fresh = false" type="date" :max="today()"></label>
          <label v-if="line.method === 'bank'">付款账户<input v-model="line.account" list="supplier-payment-accounts" maxlength="100" @input="line.fresh = false"></label>
          <label v-if="line.method === 'bank'">银行流水号<input v-model="line.reference" maxlength="100" @input="line.fresh = false"></label>
          <label v-else-if="isBill(line.method)">票据号码<input v-model="line.reference" maxlength="100"></label>
          <label v-else>收付编号（选填）<input v-model="line.reference" maxlength="100"></label>
        </template>
        <el-button v-if="lines.length > 1" link type="danger" :aria-label="`删除第 ${index + 1} 笔`" @click="remove(line)">删除</el-button>
      </fieldset>
      <datalist id="supplier-payment-accounts"><option v-for="row in info.accounts" :key="row.account" :value="row.account">{{ row.label }}</option></datalist>
      <el-button :disabled="busy || lines.length >= 20" @click="add">再加一种方式</el-button>
      <h3>分到哪些采购单</h3>
      <p class="muted">{{ edited ? '已手工修改。' : '按到期先后自动分配，可以修改。' }}<el-button v-if="edited" link type="primary" @click="spread">重新自动分配</el-button></p>
      <ul class="pay-orders">
        <li v-for="order in orders" :key="order.reconciliation">
          <span><strong>{{ order.purchase_code }}</strong> · {{ order.project_name }}<small>{{ firstDue(order) ? `最早 ${firstDue(order)} 到期 · ` : '' }}还可以付 {{ money(order.available) }}</small></span>
          <input v-model="amounts[order.reconciliation]" inputmode="decimal" :disabled="busy" :aria-label="`${order.purchase_code} 本次付款`" @input="edited = true">
        </li>
      </ul>
      <label class="reason">说明（选填）<input v-model="reason" maxlength="500" :disabled="busy" :placeholder="`不填按「${month} 月结付款」记录`"></label>
      <p class="pay-total" role="status">本次合计 <strong>{{ money(yuan(total)) }}</strong> 元，付后还欠 <strong>{{ money(yuan(available - total)) }}</strong> 元。</p>
      <el-alert v-if="formError" :title="formError" type="error" :closable="false" role="alert" />
      <template #footer><el-button :disabled="busy" @click="open = false">取消</el-button><el-button type="primary" :loading="busy" :disabled="!!reading" @click="submit">确认登记</el-button></template>
    </el-dialog>
  </section>
</template>

<style scoped>
.supplier-payment { padding: 12px; margin: 12px 0; border: 1px solid var(--surface-border); border-radius: 8px; overflow-wrap: anywhere; }
.supplier-payment p { margin: 6px 0; }
.blocked { margin: 6px 0; padding-left: 18px; color: var(--warn); }
.pay-line { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; align-items: end; margin: 0 0 10px; padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; min-width: 0; }
.pay-line label, .reason { display: flex; flex-direction: column; gap: 4px; font-size: 13px; min-width: 0; }
.pay-line .wide { grid-column: span 2; }
.pay-line input, .pay-line select, .reason input { width: 100%; box-sizing: border-box; min-height: 36px; }
.voucher { margin: 8px 0 12px; }
.line-warnings { grid-column: 1 / -1; margin: 0; padding-left: 18px; color: var(--warn); font-size: 13px; overflow-wrap: anywhere; }
.pay-line > .el-button { justify-self: start; }
.pay-orders { list-style: none; margin: 8px 0; padding: 0; display: grid; gap: 8px; max-height: 320px; overflow: auto; }
.pay-orders li { display: flex; justify-content: space-between; align-items: center; gap: 12px; }
.pay-orders small { display: block; color: var(--ink-4); }
.pay-orders input { width: 130px; min-height: 36px; text-align: right; flex: none; }
.pay-total { font-variant-numeric: tabular-nums; }
@media (max-width: 600px) { .pay-line { grid-template-columns: 1fr; } .pay-line .wide { grid-column: auto; } }
</style>
