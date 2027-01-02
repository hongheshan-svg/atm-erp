<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { write } from '../api'
import type { Row } from '../types'
import { message, requestKey } from '../utils/request'

type Pending = {
  file: File
  folder: number | null
  revision: string
  reason: string
  key: string
  existing?: number
  digest?: string
  error?: string
  blocked?: boolean
}

const props = defineProps<{
  folders: Row[]
  ai: Row
  busy: boolean
  upload: (target: Row, file: File, key: string) => Promise<Row>
}>()
const emit = defineEmits<{ working: [text: string]; changed: []; open: [id: number] }>()
const active = computed(() => props.folders.filter(folder => folder.is_active))
const pending = ref<Pending[]>([])
const useAI = ref(false)
const drag = ref(false)
const notice = ref('')
let stopped = false
let running = false
onBeforeUnmount(() => {
  stopped = true
  if (running) emit('working', '')
})

function target(row: Pending) {
  return active.value.find(f => f.id === row.folder && f.revision === row.revision)
}
function select(row: Pending, event: Event) {
  const value = Number((event.target as HTMLSelectElement).value)
  const folder = active.value.find(f => f.id === value)
  row.folder = folder?.id ?? null
  row.revision = folder?.revision ?? ''
  row.reason = folder ? '手动指定' : '未选择，本次跳过'
  row.key = requestKey()
  row.error = ''
}
const selected = computed(() => pending.value.filter(row => !row.blocked && target(row)))
const auto = computed(() => selected.value.filter(row => target(row)?.auto_post).length)

async function classify(files?: FileList | null) {
  drag.value = false
  if (!files?.length || props.busy || running) return
  if (files.length + pending.value.length > 10) {
    notice.value = '每批最多 10 份，请先处理或清空当前列表。'
    return
  }
  running = true
  notice.value = ''
  const batch = Array.from(files)
  try {
    for (const [index, file] of batch.entries()) {
      if (stopped) break
      emit('working', `正在分拣 ${index + 1}/${batch.length} · ${file.name}`)
      const row: Pending = { file, folder: null, revision: '', reason: '', key: requestKey() }
      const body = new FormData()
      body.append('file', file)
      if (useAI.value && props.ai.ready) body.append('use_ai', '1')
      try {
        const result = await write('/business/inbox/sort/', body, requestKey())
        if (stopped) break
        row.digest = result.sha256
        row.existing = result.existing
        row.reason = result.reason
        if (row.existing) row.blocked = true
        else if (row.digest && pending.value.some(item => item.digest === row.digest)) {
          notice.value = `${file.name} 与本批已有文件内容相同，已跳过。`
          continue
        } else if (result.folder) {
          row.folder = result.folder
          row.revision = result.revision
        }
      } catch (e) {
        row.reason = message(e)
      }
      if (!stopped) pending.value.push(row)
    }
  } finally {
    running = false
    if (!stopped) emit('working', '')
  }
}
function pick(event: Event) {
  const input = event.target as HTMLInputElement
  void classify(input.files)
  input.value = ''
}
async function submit() {
  if (props.busy || running || !selected.value.length) return
  const batch = [...selected.value]
  let accepted = 0
  running = true
  try {
    for (const row of batch) {
      if (stopped) break
      const folder = target(row)
      if (!folder) continue
      emit('working', `投递到${folder.name} · ${row.file.name}`)
      try {
        const result = await props.upload(folder, row.file, row.key)
        if (stopped) break
        row.blocked = true
        row.existing = result.id
        row.reason = `已投递到${folder.name} · ${result.status_label || '已接收'}`
        row.error = result.status === 'rejected' ? result.message : ''
        accepted++
      } catch (e) {
        row.error = message(e)
      }
    }
  } finally {
    running = false
    if (!stopped) {
      emit('working', '')
      notice.value = `已接收 ${accepted}/${batch.length} 份，请查看每份的处理结果。`
      emit('changed')
    }
  }
}
</script>

<template>
  <section class="sorter" :class="{ drag }" aria-label="混合文件分拣" @drop.prevent="classify($event.dataTransfer?.files)"
    @dragover.prevent="drag = !busy" @dragleave="drag = false">
    <div class="bar">
      <strong>混合文件分拣</strong>
      <label class="file-button">选择多份文件<input type="file" multiple aria-label="分拣文件" :disabled="busy"
        :accept="active[0]?.suffixes?.join(',')" @change="pick" /></label>
      <span class="muted">也可拖到这里，每批最多 10 份。先推荐目录，确认投递后按目录设置处理。</span>
    </div>
    <label v-if="ai.ready" class="hint"><input v-model="useAI" type="checkbox" :disabled="busy" />
      难以判断时使用 AI 分拣（文件名、表格开头{{ ai.documents ? '、文档开头或首张图片' : '' }}会发给配置的模型，可能产生费用）
    </label>
    <div v-for="(row, index) in pending" :key="row.key" class="item">
      <div><strong>{{ row.file.name }}</strong>
        <div class="muted">{{ row.reason }}</div>
        <div v-if="row.error" class="warn">{{ row.error }}</div>
      </div>
      <el-button v-if="row.existing" text :disabled="busy" @click="emit('open', row.existing)">查看原件与结果</el-button>
      <div v-else>
        <select :value="target(row)?.id || ''" :aria-label="row.file.name + ' 的投递目录'" :disabled="busy" @change="select(row, $event)">
          <option value="">请选择目录或跳过</option>
          <option v-for="folder in active" :key="folder.id" :value="folder.id">{{ folder.name }}</option>
        </select>
        <div v-if="row.folder && !target(row)" class="warn">目录设置已变化，请重新选择</div>
        <div v-if="target(row)?.auto_post" class="warn">已开启自动入账或导入</div>
      </div>
      <el-button text :disabled="busy" :aria-label="'移出本批 ' + row.file.name" @click="pending.splice(index, 1)">移出</el-button>
    </div>
    <div v-if="pending.length" class="bar">
      <el-button type="primary" :disabled="busy || !selected.length" @click="submit">确认投递 {{ selected.length }} 份</el-button>
      <span v-if="auto" class="warn">{{ auto }} 份将按自动入账或导入设置处理</span>
      <el-button :disabled="busy" text @click="pending = []; notice = ''">清空列表</el-button>
    </div>
    <span v-if="notice" role="status">{{ notice }}</span>
  </section>
</template>

<style scoped>
.sorter { display: grid; gap: 10px; padding: 14px; border-radius: 8px; border: 1px dashed var(--brand-line); }
.sorter.drag { background: var(--brand-wash-2); }
.bar, .hint { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }
.hint { font-size: 13px; }
.hint input { width: auto; min-height: 0; }
.item { display: grid; grid-template-columns: minmax(0, 1fr) minmax(200px, 32%) auto; gap: 10px; align-items: center; padding-top: 10px; border-top: 1px solid var(--brand-line); overflow-wrap: anywhere; }
.item select { width: 100%; min-height: 36px; }
.warn { color: #a85d00; font-size: 13px; }
@media (max-width: 640px) {
  .item { grid-template-columns: minmax(0, 1fr) auto; }
  .item > :first-child { grid-column: 1 / -1; }
}
</style>
