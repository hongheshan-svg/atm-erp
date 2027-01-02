<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import { useInboxFile } from '../utils/inbox-file'
import { shrinkPhoto } from '../utils/photo'
import { money } from '../utils/money'
import type { Row } from '../types'

// 上传供应商发来的对账单，和系统里这个月的收货退货逐行比对。只列差异，不改任何记录。
const props = defineProps<{ supplier: number | string; month: string; kind?: string; purchases?: string; incoming?: Row | null }>()
const busy = ref(false)
const error = ref('')
const result = ref<Row | null>(props.incoming?.comparison ?? null)
const aiReady = ref(true)
let generation = 0
onBeforeUnmount(() => { generation++ })
read('/business/reconciliations/supplier-monthly/compare/').then(status => { aiReady.value = !!status?.ready && !!status.documents }).catch(() => {})
const kinds: Record<string, string> = {
  only_theirs: '对方有，我方没有', only_ours: '我方有，对方没有', quantity: '数量不同', unit_price: '单价不同',
  amount: '金额不同', specification: '规格不同', unit: '单位不同', unsure: '需要人工核对',
}
const title = (row: Row) => (row.kinds || [row.kind]).map((kind: string) => kinds[kind]).join('、')
const facts = (side: Row) => `${side.date || '无日期'} ${side.order || side.number || ''} ${side.label} · 数量 ${side.quantity ?? '?'} · 单价 ${side.unit_price ?? '?'} · 金额 ${side.amount ?? '?'}`

const { inboxId, inboxError, release, finish } = useInboxFile('statement', () => !props.incoming && props.supplier, file => recognise(file))
if (props.incoming?.pending_file) inboxId.value = String(props.incoming.pending_file)
watch(() => props.purchases, () => {
  generation++
  busy.value = false
  error.value = ''
  result.value = null
  release()
}, { flush: 'sync' })
function choose(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  release()
  void recognise(file)
}
async function recognise(file: File) {
  const current = ++generation
  busy.value = true
  error.value = ''
  result.value = null
  try {
    const body = new FormData()
    body.append('supplier', String(props.supplier))
    body.append('month', props.month)
    if (props.kind) body.append('kind', props.kind)
    if (props.purchases) body.append('purchases', props.purchases)
    const upload = await shrinkPhoto(file)
    if (current !== generation) return
    body.append('file', upload)
    const found = await write('/business/reconciliations/supplier-monthly/compare/', body, requestKey())
    if (current === generation) result.value = found
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}
</script>

<template>
  <section class="statement-compare" aria-label="比对供应商对账单">
    <label class="file-button">{{ busy ? '正在比对…' : '上传供应商对账单比对' }}<input type="file" accept=".xlsx,.xls,.csv,.pdf,.docx,.ofd,image/*" :disabled="busy" aria-label="选择供应商对账单文件" @change="choose" /></label>
    <p class="muted"><template v-if="purchases">仅比对所选 {{ purchases.split(',').length }} 单的收退货。可上传整月表，请保留采购单号列，未选单据自动跳过。</template><template v-else>和本月收货、退货逐行比。</template>只列差异，不改对账。PDF 和照片整页发给 AI 服务商；表格认不出表头时，把表头和前十几行发给 AI 认列。</p>
    <p v-if="!aiReady" class="muted">AI 识别没有启用，PDF 和照片用不了，请找管理员在“设置 → AI 识别”里打开。</p>
    <el-alert v-if="inboxError" :title="inboxError" type="warning" :closable="false" role="alert" />
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <div v-if="result" role="status">
      <p v-if="result.header_order">明细未设采购单号列，全部按抬头单号 <strong>{{ result.header_order }}</strong> 比对，请核对原件。</p>
      <el-button v-if="inboxId" size="small" @click="finish">核对完了，把收件目录里的这份标为已处理</el-button>
      <p><strong>对上 {{ result.matched }} 笔，差异 {{ result.differences.length }} 处。</strong>
        我方合计 {{ money(result.ours_total) }}<template v-if="result.theirs_total != null">，对方合计 {{ money(result.theirs_total) }}，差额（对方－我方）{{ money(result.difference) }}</template><template v-else>，对方合计没有计算</template>。</p>
      <ul v-if="result.notices.length" class="warn"><li v-for="text in result.notices" :key="text">{{ text }}</li></ul>
      <p v-if="!result.differences.length">{{ result.unresolved ? '部分行未能归属采购单，请核实后再对账。' : purchases && !result.their_rows ? '文件中没有所选采购单的可比明细。' : '没有发现差异。' }}</p>
      <ul v-else class="differences" aria-label="对账差异">
        <li v-for="(row, index) in result.differences" :key="index">
          <strong>{{ title(row) }}</strong>
          <span v-for="text in row.details" :key="text">{{ text }}</span>
          <small v-if="row.theirs">对方第 {{ row.theirs.row }} 行：{{ facts(row.theirs) }}</small>
          <small v-if="row.ours">系统{{ row.ours.kind }}：{{ facts(row.ours) }}</small>
        </li>
      </ul>
      <details v-if="result.skipped.length"><summary>没有参与比对的 {{ result.skipped.length }} 行</summary><ul><li v-for="text in result.skipped" :key="text">{{ text }}</li></ul></details>
      <p class="muted">有差异的请和供应商核实：我方记错就更正收退货，对方记错请对方改单。改完后重新上传比对。</p>
    </div>
  </section>
</template>

<style scoped>
.statement-compare { padding: 12px; margin: 12px 0; border: 1px solid var(--brand-line); border-radius: 8px; background: var(--brand-wash-2); overflow-wrap: anywhere; }
.statement-compare p { margin: 6px 0; }
.warn { margin: 6px 0; padding-left: 18px; color: #a85d00; }
.differences { list-style: none; margin: 8px 0; padding: 0; display: grid; gap: 8px; }
.differences li { display: flex; flex-direction: column; gap: 2px; padding: 8px 10px; border: 1px solid var(--surface-border); border-radius: 8px; background: #fff; }
.differences small { color: var(--ink-4); }
</style>
