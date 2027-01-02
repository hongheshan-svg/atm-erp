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
const documents = ref(false)
const busy = ref(false)
const error = ref('')
const note = ref<Row | null>(null)
const done = ref<number[]>([])
const multiDone = ref(false)
const multiLocation = ref('主仓')
const command = ref<Command | null>(null)
let original: File | null = null
let opened: Row | null = null
let generation = 0
let combinedKey = ''
onBeforeUnmount(() => { generation++ })
read('/business/purchases/read-delivery/').then(status => {
  documents.value = !!status?.ready && !!status.documents
  available.value = !!status?.tables || documents.value
}).catch(() => {})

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
  multiDone.value = false
  combinedKey = requestKey()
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
    doubts.push(...(note.value?.notices || []))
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
  const others = (note.value?.purchases || []).some((row: Row) => row.by_order && !done.value.includes(row.id))
  if (!others && !note.value?.missing_orders && !purchase.unmatched?.length) void finish()
  try {
    const body = new FormData()
    body.append('purchase', String(purchase.id))
    body.append('category', 'other')
    body.append('file', file)
    await write('/business/documents/', body, requestKey())
    ElMessage.success('已收货，送货单已存为采购单附件。')
  } catch (e) { error.value = `收货已保存，但送货单没有存成附件：${message(e)}` }
}

async function receiveCombined() {
  const combined = note.value?.combined as Row | undefined
  if (!combined?.orders?.length || busy.value || done.value.length) return
  const loc = multiLocation.value.trim() || '主仓'
  busy.value = true
  error.value = ''
  try {
    const orders = (combined.orders as Row[]).map(o => ({
      purchase: o.id,
      lines: ((o.lines || []) as Row[]).map(ln => ({ line: ln.line, quantity: ln.quantity })),
    }))
    await write(
      '/business/purchases/receive-multi/',
      {
        location: loc,
        orders,
        reason: note.value?.number ? `送货单 ${note.value.number} 跨单合并收货` : '送货单跨单合并收货',
      },
      combinedKey,
    )
    multiDone.value = true
    for (const o of combined.orders as Row[]) done.value.push(Number(o.id))
    emit('changed')
    void finish()
    if (original && combined.orders[0]?.id) {
      const body = new FormData()
      body.append('purchase', String(combined.orders[0].id))
      body.append('category', 'other')
      body.append('file', original)
      await write('/business/documents/', body, requestKey())
    }
    ElMessage.success(`已完成跨单合并收货（共 ${combined.orders.length} 张采购单）。`)
  } catch (e) {
    error.value = multiDone.value ? `收货已保存，附件保存失败。请勿再次入库。${message(e)}` : message(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section v-if="available" class="delivery-note" aria-label="识别送货单">
    <label class="file-button">{{ busy && !note ? '正在识别…' : documents ? '拍照 / 上传送货单' : '上传送货表格' }}<input type="file" :accept="documents ? 'image/*,.pdf,.docx,.ofd,.xlsx,.xls,.csv' : '.xlsx,.xls,.csv'" :disabled="busy" aria-label="选择送货单照片或 PDF、Excel、CSV" @change="choose" /></label>
    <span class="muted">支持 Excel 和 CSV，启用 AI 文档识别后还可上传照片或 PDF。请清点后入库。</span>
    <el-alert v-if="inboxError" :title="inboxError" type="warning" :closable="false" role="alert" />
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <div v-if="note" class="delivery-result" role="status">
      <p><strong>{{ note.supplier || '没有读出送货单位' }}</strong><template v-if="note.number"> · 送货单号 {{ note.number }}</template><template v-if="note.date"> · {{ note.date }}</template> · 共 {{ note.rows.length }} 行</p>
      <ul v-if="note.notices.length" class="delivery-warn"><li v-for="text in note.notices" :key="text">{{ text }}</li></ul>
      <div v-if="note.combined?.orders?.length > 1 && (!done.length || multiDone)" class="delivery-combined">
        <div>
          <strong>跨单送货智能拆分（共覆盖 {{ note.combined.orders.length }} 张采购单，按交期先后 FIFO 分配）</strong>
          <div v-for="order in note.combined.orders" :key="order.id" class="delivery-allocation">
            <strong>{{ order.code }} · {{ order.project }}</strong>
            <small v-for="line in order.lines" :key="line.line">{{ line.label || '物料' }} × {{ line.quantity }} {{ line.unit }}</small>
          </div>
        </div>
        <div class="delivery-combined-actions">
          <input v-model="multiLocation" aria-label="跨单收货库位" placeholder="收货库位" :disabled="busy || multiDone" style="width:110px" />
          <span v-if="multiDone">已合并收货</span>
          <el-button v-else type="success" :loading="busy" @click="receiveCombined">一键跨单合并收货</el-button>
        </div>
      </div>
      <ul class="delivery-orders">
        <li v-for="purchase in note.purchases" :key="purchase.id">
          <div>
            <strong>{{ purchase.code }}</strong> · {{ purchase.project }}
            <small>{{ purchase.supplier }} · 对上 {{ (purchase.line_count ?? note.rows.length) - purchase.unmatched.length }} / {{ purchase.line_count ?? note.rows.length }} 行{{ purchase.by_order ? ' · 采购单号一致' : '' }}{{ purchase.by_supplier ? '' : ' · 送货单位和供应商名称不一致，请核对' }}</small>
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
.delivery-combined { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 8px; padding: 10px 12px; border: 1px solid var(--el-color-success); border-radius: 8px; background: var(--el-color-success-light-9, #f0f9eb); }
.delivery-allocation { margin-top: 8px; overflow-wrap: anywhere; }
.delivery-combined small { display: block; color: var(--ink-3); }
.delivery-combined-actions { display: inline-flex; align-items: center; gap: 8px; }
@media (max-width: 600px) { .delivery-note > .muted { display: block; margin: 6px 0 0; } .delivery-orders > li { flex-direction: column; align-items: stretch; } }
</style>
