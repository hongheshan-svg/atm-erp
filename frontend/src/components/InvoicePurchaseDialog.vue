<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { read, write } from '../api'
import type { Row } from '../types'
import { useNarrow } from '../utils/media'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'
import BusinessTable from './BusinessTable.vue'

const props = defineProps<{ invoice: Row }>()
const emit = defineEmits<{ close: []; saved: [] }>()

const narrow = useNarrow()
const rows = ref<Row[]>([])
const search = ref('')
const showDone = ref(false)
const amounts = ref<Record<string, string>>({})
const busy = ref(true)
const loaded = ref(false)
const error = ref('')
let alive = true
let submitKey = requestKey()
let submitted = ''
onBeforeUnmount(() => { alive = false })

// 金额按分计算，避免小数误差让合计对不上票面。
function cents(value: unknown): number | null {
  const text = String(value ?? '').trim().replace(/,/g, '')
  if (!/^\d{1,14}(\.\d{1,2})?$/.test(text)) return null
  const [whole, part = ''] = text.split('.')
  return Number(whole) * 100 + Number(part.padEnd(2, '0'))
}
const plain = (value: number) => (value / 100).toFixed(2)

const total = computed(() => cents(props.invoice.amount) ?? 0)
const chosen = computed(() => rows.value.filter(row => row.id in amounts.value))
const shared = computed(() => chosen.value.reduce((sum, row) => sum + (cents(amounts.value[row.id]) ?? 0), 0))
const left = computed(() => total.value - shared.value)
const several = computed(() => chosen.value.length > 1)
const words = computed(() => search.value.trim().toLowerCase().split(/[\s,，、;；]+/).filter(Boolean))
const visible = computed(() => rows.value.filter(row => {
  if (row.id in amounts.value) return true
  if (words.value.length) return words.value.some(word => [row.code, row.original_po, row.project_code, row.project_name].some(text => String(text || '').toLowerCase().includes(word)))
  return showDone.value || Number(row.uninvoiced) > 0
}))
const over = computed(() => several.value ? chosen.value.filter(row => (cents(amounts.value[row.id]) ?? 0) > (cents(row.uninvoiced) ?? 0)) : [])
const problem = computed(() => {
  if (!chosen.value.length) return '请勾选采购单。'
  if (!several.value) return ''
  if (chosen.value.some(row => !cents(amounts.value[row.id]))) return '请填写每张采购单的金额，最多两位小数。'
  if (left.value) return left.value > 0 ? `还差 ¥ ${money(plain(left.value))} 没有分完。` : `多分了 ¥ ${money(plain(-left.value))}。`
  return ''
})

async function load() {
  try {
    const data = await read(`/business/invoices/${props.invoice.id}/purchases/`)
    if (!alive) return
    rows.value = data.results || []
    const linked = rows.value.find(row => row.linked)
    if (linked) amounts.value = { [linked.id]: plain(total.value) }
    loaded.value = true
  } catch (e) { if (alive) error.value = message(e) } finally { if (alive) busy.value = false }
}

function toggle(row: Row) {
  const next = { ...amounts.value }
  if (row.id in next) delete next[row.id]
  else {
    // 原来只选了一张时按整张票面记；再加一张，先按各自没收票的金额重新分。
    if (chosen.value.length === 1) {
      const first = chosen.value[0]!
      next[first.id] = plain(Math.min(total.value, cents(first.uninvoiced) ?? 0))
    }
    const rest = total.value - Object.values(next).reduce((sum, value) => sum + (cents(value) ?? 0), 0)
    next[row.id] = plain(Math.max(0, Math.min(rest, cents(row.uninvoiced) ?? 0)))
  }
  amounts.value = next
}

async function submit() {
  if (busy.value || problem.value) return
  busy.value = true
  error.value = ''
  const link = several.value
    ? { invoice: props.invoice.id, allocations: chosen.value.map(row => ({ purchase: row.id, amount: plain(cents(amounts.value[row.id])!) })) }
    : { invoice: props.invoice.id, purchase: chosen.value[0]!.id }
  // 内容没变的重试沿用原标识，改过就是另一次提交。
  const content = JSON.stringify(link)
  if (content !== submitted) { submitKey = requestKey(); submitted = content }
  try {
    await write('/business/invoices/match/', { links: [link] }, submitKey)
    emit('saved')
  } catch (e) { error.value = message(e) } finally { busy.value = false }
}
void load()
</script>

<template>
  <el-dialog :model-value="true" :title="`关联采购单 · ${invoice.invoice_number}`" width="min(900px, 94vw)" :close-on-click-modal="false" @update:model-value="emit('close')">
    <h3>{{ invoice.direction_label }} · {{ invoice.partner_name }} · ¥ {{ money(invoice.amount) }}</h3>
    <p class="muted">供应商把几张采购单合开一张票时，可以勾选几张，写明各占多少，合计要等于票面。关联后分别计入各采购单的已收票金额。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="busy && !loaded" role="status">正在加载采购单…</p>
    <p v-else-if="loaded && !rows.length" role="status">这家供应商没有已批准的采购单。</p>
    <template v-if="rows.length">
      <div class="toolbar link-tools">
        <input v-model="search" type="search" aria-label="搜索采购单" placeholder="单号或项目，可一次粘贴几个单号" />
        <label><input v-model="showDone" type="checkbox" />显示已收完票的</label>
      </div>
      <ul v-if="narrow" class="link-cards" aria-label="可关联的采购单">
        <li v-for="row in visible" :key="row.id">
          <label><input type="checkbox" :checked="row.id in amounts" :disabled="busy" :aria-label="`选择 ${row.code}`" @change="toggle(row)" /><strong>{{ row.code }}</strong></label>
          <small class="record-secondary">{{ row.project_code }} · {{ row.project_name }} · {{ row.order_date }}</small>
          <small class="record-secondary">采购 ¥ {{ money(row.amount) }} · 未收票 ¥ {{ money(row.uninvoiced) }}</small>
          <label v-if="row.id in amounts && several" class="card-share">这张票占<input v-model="amounts[row.id]" class="share" inputmode="decimal" :disabled="busy" :aria-label="`${row.code} 金额`" /></label>
        </li>
      </ul>
      <BusinessTable v-else label="可关联的采购单" :data="visible" max-height="380">
        <el-table-column label="选" width="46">
          <template #default="{ row }"><input type="checkbox" :checked="row.id in amounts" :disabled="busy" :aria-label="`选择 ${row.code}`" @change="toggle(row)" /></template>
        </el-table-column>
        <el-table-column label="采购单" min-width="150">
          <template #default="{ row }">{{ row.code }}<small class="record-secondary">{{ row.order_date }}<template v-if="row.original_po !== row.code"> · 原 PO {{ row.original_po }}</template></small></template>
        </el-table-column>
        <el-table-column label="项目" min-width="150"><template #default="{ row }">{{ row.project_code }}<small class="record-secondary">{{ row.project_name }}</small></template></el-table-column>
        <el-table-column label="采购金额" width="115" align="right"><template #default="{ row }">{{ money(row.amount) }}</template></el-table-column>
        <el-table-column label="未收票" width="115" align="right"><template #default="{ row }">{{ money(row.uninvoiced) }}</template></el-table-column>
        <el-table-column label="这张票占" width="140">
          <template #default="{ row }">
            <input v-if="row.id in amounts && several" v-model="amounts[row.id]" class="share" inputmode="decimal" :disabled="busy" :aria-label="`${row.code} 金额`" />
            <span v-else-if="row.id in amounts">{{ money(invoice.amount) }}</span>
          </template>
        </el-table-column>
      </BusinessTable>
      <p v-if="!visible.length" class="muted" role="status">没有符合条件的采购单。</p>
      <p class="link-sum" role="status">
        已选 {{ chosen.length }} 张<template v-if="several">，合计 ¥ {{ money(plain(shared)) }} / 票面 ¥ {{ money(invoice.amount) }}</template><strong v-if="problem && chosen.length">，{{ problem }}</strong>
      </p>
      <p v-if="over.length" class="link-warn" role="status">{{ over.map(row => row.code).join('、') }} 超过未收票金额，请核对。</p>
      <p v-if="several" class="muted">分到几张采购单以后不能直接更换，分错了要作废这张发票再重新登记，请核对后保存。</p>
    </template>
    <template #footer>
      <el-button :disabled="busy" @click="emit('close')">取消</el-button>
      <el-button type="primary" :loading="busy && loaded" :disabled="!!problem || !loaded" @click="submit">确认关联{{ several ? ` ${chosen.length} 张采购单` : '' }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
h3 { margin: 0 0 8px; }
.link-tools { margin: 8px 0; }
.link-tools label { display: inline-flex; align-items: center; gap: 6px; }
.link-tools input[type='search'] { flex: 1 1 260px; width: auto; max-width: 420px; }
.link-cards { max-height: 50vh; margin: 0; padding: 0; overflow-y: auto; list-style: none; }
.link-cards li { padding: 10px 0; border-bottom: 1px solid var(--el-border-color-lighter); }
.link-cards label { display: flex; align-items: center; gap: 8px; }
.card-share { margin-top: 6px; white-space: nowrap; }
.share { width: 100%; text-align: right; }
.link-sum { margin: 10px 0 4px; }
.link-sum strong, .link-warn { color: var(--el-color-danger); }
</style>
