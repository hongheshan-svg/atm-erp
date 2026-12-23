<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { actionCommand } from '../business'
import { message, requestKey } from '../utils/request'
import { useInboxFile } from '../utils/inbox-file'
import { shrinkPhoto } from '../utils/photo'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'

// 拍送货单 → 找到对应的采购单 → 打开原来的收货表单并填好数量，仓库核对后才入库。
const emit = defineEmits<{ changed: [] }>()
const available = ref(false)
const busy = ref(false)
const error = ref('')
const note = ref<Row | null>(null)
const done = ref<number[]>([])
const command = ref<Command | null>(null)
let original: File | null = null
let opened: Row | null = null
let generation = 0
onBeforeUnmount(() => { generation++ })
read('/business/purchases/read-delivery/').then(status => { available.value = !!status?.ready && !!status.documents }).catch(() => {})

const { inboxError, release, finish } = useInboxFile('delivery', () => available.value, file => recognise(file))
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
  note.value = null
  done.value = []
  original = file
  try {
    const body = new FormData()
    body.append('file', await shrinkPhoto(file))
    const result = await write('/business/purchases/read-delivery/', body, requestKey())
    if (current === generation) note.value = result
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}

async function open(purchase: Row) {
  busy.value = true
  error.value = ''
  try {
    const next = await actionCommand('purchases', { id: purchase.id }, '收货')
    const found = new Map<string, Row>(purchase.lines.map((line: Row) => [String(line.line), line]))
    const lines = (next.initial?.lines || []).map((line: Row) => {
      const hit = found.get(String(line.line))
      return hit ? { ...line, selected: true, quantity: Number(hit.quantity) > 0 ? hit.quantity : '' } : { ...line, selected: false }
    })
    const doubts = lines.flatMap((line: Row) => {
      const text = found.get(String(line.line))?.note
      return text ? [`${String(line.material_label || '').replace('\n', ' ')}：${text}`] : []
    })
    opened = purchase
    command.value = {
      ...next,
      fields: next.fields?.map(field => field.key === 'lines' ? { ...field, initial: lines } : field),
      initial: { ...next.initial, lines, reason: note.value?.number ? `送货单号 ${note.value.number}` : '' },
      notice: {
        type: doubts.length ? 'warning' : 'info',
        text: `数量按送货单填入，请按实物清点后再保存；送货单上没有的明细没有勾选。${doubts.length ? `要特别核对：${doubts.join('；')}` : ''}`,
      },
    }
  } catch (e) { error.value = message(e) } finally { busy.value = false }
}

async function saved() {
  const purchase = opened, file = original
  emit('changed')
  if (!purchase || !file) return
  done.value.push(purchase.id)
  void finish()
  try {
    const body = new FormData()
    body.append('purchase', String(purchase.id))
    body.append('category', 'other')
    body.append('file', file)
    await write('/business/documents/', body, requestKey())
    ElMessage.success('已收货，送货单已存为采购单附件。')
  } catch (e) { error.value = `收货已保存，但送货单没有存成附件：${message(e)}` }
}
</script>

<template>
  <section v-if="available" class="delivery-note" aria-label="识别送货单">
    <label class="file-button">{{ busy && !note ? '正在识别…' : '拍照 / 上传送货单' }}<input type="file" accept="image/*,.pdf,.docx,.ofd" :disabled="busy" aria-label="选择送货单照片或 PDF" @change="choose" /></label>
    <span class="muted">系统找出对应的采购单并填好数量，核对后再入库。</span>
    <el-alert v-if="inboxError" :title="inboxError" type="warning" :closable="false" role="alert" />
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <div v-if="note" class="delivery-result" role="status">
      <p><strong>{{ note.supplier || '没有读出送货单位' }}</strong><template v-if="note.number"> · 送货单号 {{ note.number }}</template><template v-if="note.date"> · {{ note.date }}</template> · 共 {{ note.rows.length }} 行</p>
      <ul v-if="note.notices.length" class="delivery-warn"><li v-for="text in note.notices" :key="text">{{ text }}</li></ul>
      <ul class="delivery-orders">
        <li v-for="purchase in note.purchases" :key="purchase.id">
          <div>
            <strong>{{ purchase.code }}</strong> · {{ purchase.project }}
            <small>{{ purchase.supplier }} · 对上 {{ note.rows.length - purchase.unmatched.length }} / {{ note.rows.length }} 行{{ purchase.by_order ? ' · 采购单号一致' : '' }}{{ purchase.by_supplier ? '' : ' · 送货单位和供应商名称不一致，请核对' }}</small>
            <details v-if="purchase.unmatched.length"><summary>没对上的 {{ purchase.unmatched.length }} 行</summary><ul><li v-for="row in purchase.unmatched" :key="row.index">{{ row.label }} × {{ row.quantity || '?' }}：{{ row.reason }}</li></ul></details>
          </div>
          <span v-if="done.includes(purchase.id)">已收货</span>
          <el-button v-else type="primary" :disabled="busy" @click="open(purchase)">核对收货</el-button>
        </li>
      </ul>
    </div>
    <ActionDialog :command="command" @close="command = null" @saved="saved" />
  </section>
</template>

<style scoped>
.delivery-note { padding: 12px 14px; margin-bottom: 14px; border: 1px solid var(--brand-line); border-radius: 8px; background: var(--brand-wash-2); }
.delivery-note > .muted { margin-left: 10px; font-size: 13px; }
.delivery-result { margin-top: 10px; }
.delivery-result p { margin: 0 0 6px; }
.delivery-warn { margin: 0 0 8px; padding-left: 18px; color: #a85d00; }
.delivery-orders { list-style: none; margin: 0; padding: 0; display: grid; gap: 8px; }
.delivery-orders > li { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; background: #fff; }
.delivery-orders small { display: block; color: var(--ink-4); }
@media (max-width: 600px) { .delivery-note > .muted { display: block; margin: 6px 0 0; } .delivery-orders > li { flex-direction: column; align-items: stretch; } }
</style>
