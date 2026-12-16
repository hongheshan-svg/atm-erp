<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Document, Download } from '@element-plus/icons-vue'
import { read, download } from '../api'
import { display } from '../business'
import { auditDetail, auditOperation } from '../modules/settings'
import { dateTimeText } from '../utils/datetime'
import { message } from '../utils/request'
import { money } from '../utils/money'
import { quantityText } from '../utils/quantity'
import type { Row } from '../types'
import { openDocumentPreview } from '../document-preview'
const props = defineProps<{ resource: string; record: Row }>()
const emit = defineEmits<{ attachments: [] }>()
const rows = ref<Row[]>([]), error = ref(''), loading = ref(false)
const MODEL_MAP: Record<string, string> = { sales: 'salesorder', purchases: 'purchaseorder', stocks: 'stock', entries: 'entry' }
const timelineResource = computed(() => {
  const model = MODEL_MAP[props.resource]
  return model && props.record?.id ? `${model}:${props.record.id}` : ''
})
const timelineOpen = ref(false)
const timelineRows = ref<Row[]>([])
const timelineLoading = ref(false)
const timelineError = ref('')
let generation = 0
let timelineGen = 0
async function loadTimeline() {
  if (!timelineResource.value) return
  const current = ++timelineGen
  timelineLoading.value = true
  timelineError.value = ''
  try {
    const res = await read('/core/audit/timeline/', { resource: timelineResource.value })
    if (current === timelineGen) timelineRows.value = res?.results || []
  } catch (e) {
    if (current === timelineGen) timelineError.value = message(e)
  } finally {
    if (current === timelineGen) timelineLoading.value = false
  }
}
function toggleTimeline() {
  timelineOpen.value = !timelineOpen.value
  if (timelineOpen.value && !timelineRows.value.length && !timelineLoading.value) void loadTimeline()
}
async function load() {
  const current = ++generation
  rows.value = []; error.value = ''; loading.value = true
  timelineOpen.value = false; timelineRows.value = []; timelineError.value = ''
  try {
    const result = await read(props.resource === 'stocks' ? '/business/moves/' : props.resource === 'entries' ? '/business/reconciliations/' : '/business/documents/', {
      ...(props.resource === 'stocks' ? { stock: props.record.id } : props.resource === 'entries' ? { entry: props.record.id, status: 'confirmed' } : { [props.resource === 'sales' ? 'sale' : 'purchase']: props.record.id }),
      page_size: 3,
    })
    if (generation === current) rows.value = result.results
  } catch (e) { if (generation === current) error.value = message(e) }
  finally { if (generation === current) loading.value = false }
}
async function downloadFile(row: Row) {
  try { await download(row.download_url, row.original_name) }
  catch (e) { error.value = message(e) }
}
watch(() => [props.resource, props.record.id], load, { immediate: true })
onBeforeUnmount(() => { generation++; timelineGen++ })
</script>
<template>
  <section class="record-context" :aria-label="resource === 'stocks' ? '最近库存流水' : resource === 'entries' ? '对账信息' : '合同与技术附件'" :aria-busy="loading">
    <header><h3>{{ resource === 'stocks' ? '最近库存流水' : resource === 'entries' ? '对账信息' : '合同与技术附件' }}</h3><el-button v-if="['sales', 'purchases'].includes(resource)" link type="primary" @click="emit('attachments')">查看全部附件</el-button><el-button v-else link @click="load">刷新</el-button></header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" /><el-button v-if="error" @click="load">重试</el-button>
    <p v-if="loading" class="muted">正在加载…</p><p v-else-if="!rows.length && !error" class="muted">{{ resource === 'stocks' ? '暂无库存流水' : resource === 'entries' ? '暂无已确认对账。采购付款及退款需先核对；客户到账可直接登记。' : '暂无附件，可从附件入口上传合同及技术资料。' }}</p>
    <template v-for="row in rows" :key="row.id">
      <div v-if="resource === 'stocks'" class="stock-history-row"><span>{{ display(row.kind) }}<small>{{ row.business_date || row.created_at?.slice(0, 10) }}</small></span><strong>{{ quantityText(row.quantity) }}</strong></div>
      <div v-else-if="resource === 'entries'" class="stock-history-row"><span><router-link :to="{ path: '/finance', query: { section: 'reconciliations', resource: 'reconciliations', focus: row.id } }">{{ row.code }}</router-link><small>{{ row.valid ? `剩余核准额度 ${money(row.remaining_amount, { currency: true })}` : '原业务已变化，请重新核对' }}</small></span></div>
      <div v-else class="file-summary"><el-icon><Document /></el-icon><span><button class="preview-link" :aria-label="`预览 ${row.original_name}`" @click="openDocumentPreview(row.id, row.original_name)">{{ row.original_name }}</button><small>{{ Math.max(1, Math.ceil(row.size / 1024)) }} KB · {{ row.created_at?.slice(0, 10) }}</small></span><el-button text type="primary" @click="openDocumentPreview(row.id, row.original_name)">预览</el-button><el-button :icon="Download" text :aria-label="`下载 ${row.original_name}`" @click="downloadFile(row)" /></div>
    </template>
    <div v-if="timelineResource" class="timeline-box">
      <header class="timeline-head">
        <h4>审批与操作时间线</h4>
        <el-button link type="primary" @click="toggleTimeline">{{ timelineOpen ? '收起时间线' : '查看操作记录' }}</el-button>
      </header>
      <template v-if="timelineOpen">
        <el-alert v-if="timelineError" :title="timelineError" type="error" :closable="false" />
        <p v-else-if="timelineLoading" class="muted">正在加载时间线…</p>
        <p v-else-if="!timelineRows.length" class="muted">暂无审计记录。</p>
        <ul v-else class="timeline-list">
          <li v-for="entry in timelineRows" :key="entry.id">
            <div class="timeline-row-top">
              <strong>{{ auditOperation(String(entry.operation || '')) }}</strong>
              <small>{{ entry.actor_name }} · {{ dateTimeText(entry.created_at) }}</small>
            </div>
            <small v-if="auditDetail(entry.detail) !== '—'" class="record-secondary">{{ auditDetail(entry.detail) }}</small>
          </li>
        </ul>
      </template>
    </div>
  </section>
</template>
<style scoped>
.record-context { border-top: 1px solid var(--surface-border); margin-top: 20px; padding-top: 16px; }
.record-context header, .file-summary, .stock-history-row { display: flex; align-items: center; gap: 10px; }
.record-context h3 { margin: 0; flex: 1; }
.record-context header { margin-bottom: 14px; flex-wrap: wrap; }
.file-summary, .stock-history-row { border: 1px solid var(--soft-line); border-radius: 6px; padding: 10px; margin-top: 8px; font-size: 13px; }
.file-summary > span, .stock-history-row > span { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.file-summary > .el-icon { color: var(--brand); font-size: 20px; flex-shrink: 0; }
small { display: block; font-size: 12px; margin-top: 6px; }
.preview-link { border: 0; background: none; padding: 0; color: var(--el-color-primary); cursor: pointer; text-align: left; overflow-wrap: anywhere; font: inherit; }
.timeline-box { border-top: 1px dashed var(--line); margin-top: 16px; padding-top: 12px; }
.timeline-head { margin-bottom: 8px !important; }
.timeline-head h4 { margin: 0; flex: 1; font-size: 14px; }
.timeline-list { list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 8px; }
.timeline-list li { border-left: 2px solid var(--brand-line); padding: 4px 0 4px 10px; font-size: 12px; }
.timeline-row-top { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 6px; }
.timeline-row-top small { margin-top: 0; color: var(--ink-4); }
</style>
