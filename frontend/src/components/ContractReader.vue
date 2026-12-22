<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { actionCommand, createCommand } from '../business'
import { message, requestKey } from '../utils/request'
import { money } from '../utils/money'
import { useInboxFile } from '../utils/inbox-file'
import { shrinkPhoto } from '../utils/photo'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'

// 上传签署的合同 → 找到对应的已报价销售单 → 打开原来的签约表单并填好收款节点，销售核对后才签约。
const emit = defineEmits<{ changed: [] }>()
const available = ref(false)
const busy = ref(false)
const error = ref('')
const contract = ref<Row | null>(null)
const command = ref<Command | null>(null)
let original: File | null = null
let step: { kind: 'sign' | 'create'; id?: number } | null = null
let generation = 0
onBeforeUnmount(() => { generation++ })
read('/business/sales/read-contract/').then(status => { available.value = !!status?.ready && !!status.documents }).catch(() => {})

async function recognise(file: File) {
  const current = ++generation
  busy.value = true
  error.value = ''
  contract.value = null
  original = file
  try {
    const body = new FormData()
    body.append('file', await shrinkPhoto(file))
    const result = await write('/business/sales/read-contract/', body, requestKey())
    if (current === generation) contract.value = result
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}
function choose(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  release()
  void recognise(file)
}
const { inboxError, release, finish } = useInboxFile('contract', () => available.value, recognise)

async function run(work: () => Promise<void>) {
  busy.value = true
  error.value = ''
  try { await work() } catch (e) { error.value = message(e) } finally { busy.value = false }
}
const sign = (id: number) => run(async () => {
  const found = contract.value!
  const next = await actionCommand('sales', await read(`/business/sales/${id}/`), '签约')
  const doubts: string[] = [...found.notices, ...found.milestone_notices]
  step = { kind: 'sign', id }
  command.value = {
    ...next,
    initial: {
      ...next.initial,
      contract_number: found.contract_number || next.initial?.contract_number || '',
      ...(found.date ? { date: found.date } : {}),
      ...(found.milestones.length ? { milestones: found.milestones } : {}),
    },
    notice: {
      type: doubts.length ? 'warning' : 'info',
      text: `已按合同填写，请对照原件核对后签约。${doubts.length ? `要特别核对：${doubts.join('；')}。` : ''}${next.notice?.text || ''}`,
    },
  }
})
const create = () => run(async () => {
  const found = contract.value!
  const next = await createCommand('sales')
  step = { kind: 'create' }
  command.value = {
    ...next,
    initial: {
      ...next.initial, name: found.subject, quote_amount: found.total,
      ...(found.customer ? { customer: found.customer } : {}),
      ...(found.equipment_quantity ? { equipment_quantity: found.equipment_quantity } : {}),
      ...(found.warranty_months != null ? { warranty_months: found.warranty_months } : {}),
    },
    notice: {
      type: found.customer ? 'info' : 'warning',
      text: `已按合同填写，请核对。${found.customer ? '' : `客户档案里没有“${found.buyer || '合同买方'}”，请先选择或新建客户。`}保存后接着办理签约。`,
    },
  }
})

async function saved(result?: Row) {
  const current = step
  step = null
  emit('changed')
  if (current?.kind === 'create') {
    if (result?.id) setTimeout(() => { void sign(result.id) })
    return
  }
  const file = original
  if (!current?.id || !file) return
  contract.value = null
  void finish()
  try {
    const body = new FormData()
    body.append('sale', String(current.id))
    body.append('category', 'contract')
    body.append('file', file)
    await write('/business/documents/', body, requestKey())
    ElMessage.success('已签约，合同已存为销售单附件。')
  } catch (e) { error.value = `已签约，但合同没有存成附件，请在销售单里补传：${message(e)}` }
}
</script>

<template>
  <section v-if="available" class="contract-reader" aria-label="识别合同">
    <label class="file-button">{{ busy && !contract ? '正在识别…' : '上传签署的合同' }}<input type="file" accept="image/*,.pdf,.docx,.ofd" :disabled="busy" aria-label="选择合同 PDF 或照片" @change="choose" /></label>
    <span class="muted">系统读出金额和付款节点，找到对应的销售单，核对后签约。多页合同请合成一个 PDF，最多 10 页。</span>
    <el-alert v-if="inboxError" :title="inboxError" type="warning" :closable="false" role="alert" />
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <div v-if="contract" class="contract-result" role="status">
      <p><strong>{{ contract.buyer || '没有读出买方' }}</strong><template v-if="contract.contract_number"> · 合同 {{ contract.contract_number }}</template><template v-if="contract.total"> · {{ money(contract.total) }} 元</template><template v-if="contract.date"> · {{ contract.date }} 签订</template> · {{ contract.milestones.length }} 笔付款</p>
      <ul v-if="contract.notices.length" class="contract-warn"><li v-for="text in contract.notices" :key="text">{{ text }}</li></ul>
      <details v-if="contract.terms.length"><summary>付款条款原文</summary><ul><li v-for="(text, index) in contract.terms" :key="index">{{ text }}</li></ul></details>
      <ul class="contract-sales">
        <li v-for="sale in contract.sales" :key="sale.id">
          <div><strong>{{ sale.code }}</strong> · {{ sale.name }}<small>{{ sale.customer }} · 报价 {{ money(sale.quote_amount) }} 元</small><small v-for="text in sale.issues" :key="text" class="contract-warn">{{ text }}</small></div>
          <el-button v-if="sale.can_sign" type="primary" :disabled="busy" @click="sign(sale.id)">按合同签约</el-button>
        </li>
        <li v-if="!contract.sales.some((sale: Row) => sale.can_sign)">
          <div>{{ contract.sales.length ? '以上都不是这份合同？' : '没有找到这家客户待签约的销售单。' }}</div>
          <el-button :disabled="busy" @click="create">按合同新建销售单</el-button>
        </li>
      </ul>
    </div>
    <ActionDialog :command="command" @close="command = null" @saved="saved" />
  </section>
</template>

<style scoped>
.contract-reader { padding: 12px 14px; margin-bottom: 14px; border: 1px solid var(--brand-line); border-radius: 8px; background: var(--brand-wash-2); }
.contract-reader > .muted { margin-left: 10px; font-size: 13px; }
.contract-result { margin-top: 10px; }
.contract-result p { margin: 0 0 6px; }
.contract-warn { color: #a85d00; }
ul.contract-warn { margin: 0 0 8px; padding-left: 18px; }
.contract-sales { list-style: none; margin: 8px 0 0; padding: 0; display: grid; gap: 8px; }
.contract-sales > li { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface, #fff); }
.contract-sales small { display: block; }
.contract-sales small:not(.contract-warn) { color: var(--ink-4); }
@media (max-width: 600px) { .contract-reader > .muted { display: block; margin: 6px 0 0; } .contract-sales > li { flex-direction: column; align-items: stretch; } }
</style>
