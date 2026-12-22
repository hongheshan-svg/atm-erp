<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { read, write } from '../api'
import { actionCommand } from '../business'
import { materialEditor } from '../session'
import { message, requestKey } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'

// 识别图纸标题栏：只和物料现有资料对照，预填原有的编辑或升版表单，由人保存。
const props = defineProps<{ item: Row; files: Row[] }>()
const emit = defineEmits<{ saved: [] }>()
const ai = ref<Row | null>(null)
const result = ref<Row | null>(null)
const source = ref('')
const busy = ref(false)
const error = ref('')
const command = ref<Command | null>(null)
let generation = 0
read('/business/items/judge-similar/').then(status => { ai.value = status || {} }).catch(() => {})
watch(() => props.item.id, () => { generation++; result.value = null; error.value = ''; busy.value = false; command.value = null })
const ready = computed(() => !!ai.value?.ready && !!ai.value.documents)
const readable = computed(() => props.files.filter(file => /\.(pdf|png|jpe?g)$/i.test(file.original_name)))
const cad = computed(() => props.files.some(file => /\.(dwg|dxf)$/i.test(file.original_name)))
const statuses: Record<string, string> = { same: '一致', differ: '不一致', empty: '系统里为空', unreadable: '图上没读到', only: '只显示，不保存' }
async function recognise(file: Row) {
  const current = ++generation
  busy.value = true
  error.value = ''
  result.value = null
  source.value = file.original_name
  try {
    const found = await write(`/business/items/${props.item.id}/read-title-block/`, { document: file.id }, requestKey())
    if (current === generation) result.value = found
  } catch (e) { if (current === generation) error.value = message(e) }
  finally { if (current === generation) busy.value = false }
}
async function open(work: () => Promise<Command>) {
  busy.value = true
  error.value = ''
  try { command.value = await work() } catch (e) { error.value = message(e) } finally { busy.value = false }
}
const fill = () => open(async () => {
  const next = await actionCommand('items', await read(`/business/items/${props.item.id}/`), '编辑')
  return {
    ...next,
    initial: { ...next.initial, ...result.value!.fill },
    notice: { type: 'warning', text: `已把图纸上的内容填到系统里空着的项，请对照图纸核对后保存。${next.notice?.text || ''}` },
  }
})
const upgrade = (line: Row) => open(async () => {
  const revision = result.value!.upgrade.revision
  const next = await actionCommand('bom', await read(`/business/bom/${line.id}/`), '升版')
  return {
    ...next,
    initial: { ...next.initial, drawing_revision: revision },
    notice: { type: 'warning', text: `新版本按图纸填了“${revision}”，请对照图纸核对。${next.notice?.text || ''}` },
  }
})
function saved() { result.value = null; emit('saved') }
</script>
<template>
  <section v-if="ai && (readable.length || cad)" class="title-block" aria-label="识别图纸标题栏">
    <template v-if="readable.length">
      <p v-if="!ready" class="muted">识别图纸标题栏需要 AI。请管理员在“设置 → AI 识别”里启用，并允许发送整页。</p>
      <template v-else>
        <p class="muted">识别标题栏会把整页图纸发给 AI（{{ ai.document_name || ai.name }}）。识别结果不会自动保存。</p>
        <el-button v-for="file in readable" :key="file.id" class="title-block-file" :disabled="busy" @click="recognise(file)">识别标题栏：{{ file.original_name }}</el-button>
      </template>
    </template>
    <p v-if="cad" class="muted">DWG、DXF 不支持识别。请另存为 PDF 后上传。</p>
    <p v-if="busy && !result" role="status">正在处理…</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <div v-if="result" role="status">
      <p><strong>{{ source }}</strong></p>
      <ul v-if="result.notices.length" class="title-block-warn"><li v-for="text in result.notices" :key="text">{{ text }}</li></ul>
      <ul class="title-block-rows">
        <li v-for="row in result.rows" :key="row.field" :class="{ 'title-block-warn': row.status === 'differ' }">
          <span>{{ row.label }}：{{ row.drawing || '—' }}</span>
          <small>{{ statuses[row.status] }}<template v-if="row.status === 'differ'">（系统：{{ row.system }}）</template></small>
        </li>
      </ul>
      <el-button v-if="materialEditor() && Object.keys(result.fill).length" type="primary" :disabled="busy" @click="fill">填到编辑表单</el-button>
      <template v-if="result.upgrade">
        <el-button v-for="line in result.upgrade.lines" :key="line.id" class="title-block-file" :disabled="busy" @click="upgrade(line)">在 {{ line.project }}{{ line.assembly_unit ? ` · ${line.assembly_unit}` : '' }} 升版</el-button>
        <p v-if="!result.upgrade.lines.length" class="muted">没有你能升版的项目 BOM。请项目工程师在 BOM 里对该行点“升版”。</p>
      </template>
    </div>
    <ActionDialog :command="command" @close="command = null" @saved="saved" />
  </section>
</template>
<style scoped>
.title-block { margin-top: 12px; padding: 10px 12px; border: 1px solid var(--brand-line); border-radius: 8px; background: var(--brand-wash-2); overflow-wrap: anywhere; }
.title-block-file { max-width: 100%; height: auto; min-height: 32px; white-space: normal; margin: 0 8px 8px 0; }
.title-block-rows { list-style: none; padding: 0; margin: 0 0 8px; display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 6px; }
.title-block-rows small { display: block; color: var(--ink-4); }
.title-block-warn { color: #a85d00; }
ul.title-block-warn:not(.title-block-rows) { padding-left: 18px; }
@media (max-width: 600px) { .title-block .el-button { min-height: 40px; } }
</style>
