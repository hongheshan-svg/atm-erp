<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import { useInboxFile } from '../utils/inbox-file'
import { shrinkPhoto } from '../utils/photo'
import type { Row } from '../types'
import RemoteSelect from './RemoteSelect.vue'

// 上传供应商报价单 → 对应到询价明细 → 填进原来的报价表，由采购核对后保存。
const props = defineProps<{ inquiryId: number }>()
const emit = defineEmits<{ fill: [supplier: Row, notice: string] }>()
const route = useRoute()
// 从收件目录过来时带着认出的供应商。
const supplier = ref<string | number | undefined>(route?.query.inbox && Number(route.query.supplier) ? Number(route.query.supplier) : undefined)
const busy = ref(false)
const error = ref('')
const result = ref<Row | null>(null)
const aiReady = ref(true)
const useConverted = ref(false)
const useAssumed = ref(false)
let generation = 0
onBeforeUnmount(() => { generation++ })
watch(supplier, () => { generation++; result.value = null; error.value = ''; busy.value = false })
read(`/business/inquiries/${props.inquiryId}/read-quote/`).then(status => { aiReady.value = !!status?.ready && !!status.documents }).catch(() => {})
const notCustomer = (partner: Row) => partner.kind !== 'customer'
const priceOf = (line: Row) => line.price || (useConverted.value && line.converted) || (useAssumed.value && line.assume) || ''

const { inboxError, release, finish } = useInboxFile('quote', () => supplier.value, file => recognise(file))
defineExpose({ finish })
function choose(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file || !supplier.value) return
  release()
  void recognise(file)
}
async function recognise(file: File) {
  const current = ++generation
  busy.value = true
  error.value = ''
  result.value = null
  useConverted.value = useAssumed.value = false
  try {
    const body = new FormData()
    body.append('supplier', String(supplier.value))
    body.append('file', await shrinkPhoto(file))
    const found = await write(`/business/inquiries/${props.inquiryId}/read-quote/`, body, requestKey())
    if (current === generation) result.value = found
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

function fill() {
  const found = result.value
  if (!found) return
  const lines = found.lines as Row[]
  const converted = useConverted.value && lines.some(line => line.converted)
  const open = [
    ...lines.filter(line => line.warnings.length).map(line => `${line.label}：${line.warnings.join('，')}`),
    ...(found.unmatched as Row[]).map(row => `报价单第 ${row.row} 行 ${row.label}：${row.reason}`),
  ]
  emit('fill', {
    supplier: found.supplier,
    name: found.supplier_name,
    lead_days: found.lead_days ?? '',
    note: [found.note, converted ? '单价由未税价换算' : ''].filter(Boolean).join('；').slice(0, 500),
    prices: Object.fromEntries(lines.map(line => [String(line.line), priceOf(line)])),
    originals: Object.fromEntries(lines.map(line => [String(line.line), line.original])),
  }, [...found.notices, ...open, '请对照报价单核对后保存；空着的行按“未报价”处理。'].join(' '))
}
</script>

<template>
  <section class="quote-reader" aria-label="识别供应商报价单">
    <div class="pick">
      <label class="supplier"><span>报价供应商</span><RemoteSelect v-model="supplier" path="/business/partners/" label="报价供应商" :accept="notCustomer" commit-on-select /></label>
      <label class="file-button">{{ busy ? '正在识别…' : '上传报价单' }}<input type="file" accept=".xlsx,.xls,.csv,.pdf,.docx,.ofd,image/*" :disabled="busy || !supplier" aria-label="选择报价单文件" @change="choose" /></label>
    </div>
    <p class="muted">先选供应商，再传 Excel、CSV、PDF 或照片。PDF 和照片整页发给 AI 服务商；表格认不出表头时，把表头和前十几行发给 AI 认列。</p>
    <p v-if="!aiReady" class="muted">AI 识别没有启用，PDF 和照片用不了，请找管理员在“设置 → AI 识别”里打开。</p>
    <el-alert v-if="inboxError" :title="inboxError" type="warning" :closable="false" role="alert" />
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <div v-if="result" class="result" role="status">
      <ul v-if="result.notices.length" class="warn"><li v-for="text in result.notices" :key="text">{{ text }}</li></ul>
      <ul class="lines" aria-label="识别结果">
        <li v-for="line in result.lines" :key="line.line">
          <strong>{{ line.label }}</strong>
          <span>报价单：{{ line.offered }} · 单价 {{ line.original || '没有' }} → {{ priceOf(line) ? `填 ${priceOf(line)}` : '留空' }}</span>
          <small v-if="line.formula">{{ line.formula }}</small>
          <small v-for="text in line.warnings" :key="text" class="warn-text">{{ text }}</small>
        </li>
      </ul>
      <div v-if="result.unmatched.length">
        <p>没对上的 {{ result.unmatched.length }} 行</p>
        <ul class="warn"><li v-for="row in result.unmatched" :key="row.row">{{ row.label }}（{{ row.original || '没有单价' }}）：{{ row.reason }}</li></ul>
      </div>
      <p v-if="result.missing.length" class="warn-text">报价单里没有：{{ result.missing.join('、') }}</p>
      <label v-if="result.lines.some((line: Row) => line.converted)" class="check"><input v-model="useConverted" type="checkbox">未税价按上面的算法换算成含税价填入</label>
      <label v-if="result.lines.some((line: Row) => line.assume)" class="check"><input v-model="useAssumed" type="checkbox">我已确认没写明的单价是含税价，按原值填入</label>
      <el-button type="primary" @click="fill">核对并填入报价表</el-button>
    </div>
  </section>
</template>

<style scoped>
.quote-reader { padding: 12px; margin-bottom: 12px; border: 1px solid var(--brand-line); border-radius: 8px; background: var(--brand-wash-2); }
.pick { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
.supplier { display: flex; align-items: center; gap: 8px; min-width: 0; }
.supplier > span { white-space: nowrap; }
.supplier :deep(.remote-select) { width: min(300px, 60vw); }
.quote-reader p { margin: 6px 0; font-size: 13px; overflow-wrap: anywhere; }
.warn { margin: 6px 0; padding-left: 18px; color: #a85d00; overflow-wrap: anywhere; }
.warn-text { color: #a85d00; }
.lines { list-style: none; margin: 8px 0; padding: 0; display: grid; gap: 8px; }
.lines li { display: flex; flex-direction: column; gap: 2px; padding: 8px 10px; border: 1px solid var(--surface-border); border-radius: 8px; background: #fff; overflow-wrap: anywhere; }
.check { display: flex; align-items: flex-start; gap: 6px; min-height: 32px; margin: 4px 0; }
@media (max-width: 600px) { .supplier { width: 100%; flex-direction: column; align-items: stretch; } .supplier :deep(.remote-select) { width: 100%; } }
</style>
