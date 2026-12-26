<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { catalog, options } from '../catalog'
import { participants } from '../modules/shared'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import { dateTimeText } from '../utils/datetime'
import type { Option, Row } from '../types'
import BusinessTable from './BusinessTable.vue'

const props = defineProps<{ delivery: Row; editable?: boolean }>()
const emit = defineEmits<{ close: []; changed: [] }>()

const rows = ref<Row[]>([])
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const stage = ref<'fat' | 'sat'>('fat')
const title = ref('')
const note = ref('')
const due = ref('')
let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const res = await read(`/business/deliveries/${props.delivery.id}/punch-items/`)
    if (current === generation) rows.value = Array.isArray(res?.results) ? res.results : []
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

async function addItem() {
  if (!title.value.trim() || busy.value) return
  busy.value = true
  error.value = ''
  try {
    await write(`/business/deliveries/${props.delivery.id}/punch-items/`, { stage: stage.value, title: title.value.trim(), note: note.value.trim(), ...(due.value ? { due_date: due.value } : {}) }, requestKey())
    title.value = ''
    note.value = ''
    due.value = ''
    ElMessage.success('整改项已新增。')
    emit('changed')
    await load()
  } catch (e) {
    error.value = message(e)
  } finally {
    busy.value = false
  }
}

// 登错了直接改：内容、负责人、期限和备注都能改；随发货自动登记的内容不能改，也不能删除。
const editing = ref<Row | null>(null)
const people = ref<Option[]>([])
async function edit(item: Row) {
  error.value = ''
  editing.value = { id: item.id, source: item.source, stage: item.stage, title: item.title, note: item.note || '', due_date: item.due_date || '', owner: item.owner || '' }
  if (people.value.length) return
  try {
    const [c, scope] = await Promise.all([catalog(['users']), read(`/business/projects/${props.delivery.project}/`)])
    people.value = options(participants(c.users, scope))
  } catch (e) { error.value = message(e) }
}
async function send(path: string, body: Row, done: string) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await write(`/business/deliveries/${props.delivery.id}/punch-items/${path}/`, body, requestKey())
    editing.value = null
    ElMessage.success(done)
    emit('changed')
    await load()
  } catch (e) { error.value = message(e) }
  finally { busy.value = false }
}
function saveEdit() {
  const item = editing.value
  if (!item) return
  const { id, source, title: name, ...rest } = item
  void send(`${id}/edit`, { ...rest, ...(source ? {} : { title: name.trim() }), owner: item.owner || null, due_date: item.due_date || null }, '整改项已更正。')
}
async function remove(item: Row) {
  let why: string
  try {
    why = (await ElMessageBox.prompt(`删除“${item.title}”，请写明原因。`, '删除整改项', { confirmButtonText: '删除', cancelButtonText: '取消', inputValidator: (text: string) => Boolean(text?.trim()) || '请填写原因' })).value
  } catch { return }
  await send(`${item.id}/remove`, { reason: why.trim() }, '整改项已删除。')
}

async function toggle(item: Row) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await write(`/business/deliveries/${props.delivery.id}/punch-items/${item.id}/toggle/`, {}, requestKey())
    emit('changed')
    await load()
  } catch (e) {
    error.value = message(e)
  } finally {
    busy.value = false
  }
}

watch(() => props.delivery.id, () => { void load() }, { immediate: true })
</script>
<template>
  <el-dialog :model-value="true" :title="`整改与遗留清单 · ${delivery.code}`" width="min(960px, 94vw)" append-to-body @close="emit('close')">
    <p class="muted">记录出厂预验收 (FAT)、现场终验收 (SAT) 发现的问题和带遗留发货的事项，打印发货/验收单时自动带出。全部关闭后项目才能结项；任务完成或缺料领够后，对应的遗留项自动关闭。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <form v-if="editable" class="punch-form" @submit.prevent="addItem">
      <select v-model="stage" aria-label="验收阶段">
        <option value="fat">出厂预验收 (FAT)</option>
        <option value="sat">现场终验收 (SAT)</option>
      </select>
      <input v-model="title" type="text" required maxlength="200" placeholder="整改项内容（如：气路压力表更换、安全光栅联锁复检）" aria-label="整改项内容" />
      <input v-model="note" type="text" maxlength="500" placeholder="备注（选填）" aria-label="整改备注" />
      <input v-model="due" type="date" aria-label="整改期限（选填）" title="整改期限（选填）" />
      <el-button type="primary" native-type="submit" :loading="busy">新增</el-button>
    </form>
    <form v-if="editing" class="punch-form punch-edit" aria-label="更正整改项" @submit.prevent="saveEdit">
      <select v-model="editing.stage" aria-label="更正阶段"><option value="fat">出厂预验收 (FAT)</option><option value="sat">现场终验收 (SAT)</option></select>
      <input v-model="editing.title" type="text" required maxlength="200" :disabled="Boolean(editing.source)" :title="editing.source ? '随发货自动登记，内容不能改' : undefined" aria-label="更正内容" />
      <select v-model="editing.owner" aria-label="更正负责人"><option value="">未指定负责人</option><option v-for="person in people" :key="person.value" :value="person.value">{{ person.label }}</option></select>
      <input v-model="editing.due_date" type="date" aria-label="更正期限" />
      <input v-model="editing.note" type="text" maxlength="500" placeholder="备注（选填）" aria-label="更正备注" />
      <el-button type="primary" native-type="submit" :loading="busy">保存更正</el-button><el-button :disabled="busy" @click="editing = null">取消</el-button>
    </form>
    <BusinessTable label="整改与遗留清单" :data="rows" :aria-busy="loading" max-height="380" stripe>
      <el-table-column prop="stage_label" label="阶段" width="140" />
      <el-table-column prop="title" label="整改项" min-width="200" />
      <el-table-column label="负责人" width="90"><template #default="{ row }">{{ row.owner_name || '—' }}</template></el-table-column>
      <el-table-column label="期限" width="120"><template #default="{ row }"><span :class="{ 'punch-late': row.overdue }">{{ row.due_date || '—' }}{{ row.overdue ? ' 已逾期' : '' }}</span></template></el-table-column>
      <el-table-column prop="note" label="说明" min-width="140" />
      <el-table-column label="状态" width="90">
        <template #default="{ row }">
          <el-tag :type="row.status === 'closed' ? 'success' : 'warning'" size="small">{{ row.status === 'closed' ? '已关闭' : '待整改' }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="关闭时间" width="150"><template #default="{ row }">{{ row.closed_at ? dateTimeText(row.closed_at) : '—' }}</template></el-table-column>
      <el-table-column v-if="editable" label="操作" width="190" fixed="right">
        <template #default="{ row }">
          <el-button size="small" :type="row.status === 'closed' ? 'default' : 'primary'" plain :loading="busy" @click="toggle(row)">{{ row.status === 'closed' ? '重开' : '关闭' }}</el-button>
          <el-button size="small" :disabled="busy" @click="edit(row)">更正</el-button>
          <el-button v-if="!row.source" size="small" :disabled="busy" @click="remove(row)">删除</el-button>
        </template>
      </el-table-column>
    </BusinessTable>
    <template #footer><el-button @click="emit('close')">关闭</el-button></template>
  </el-dialog>
</template>
<style scoped>
.punch-edit { padding: 10px; border: 1px solid var(--brand-line); border-radius: 8px; }
.punch-edit input[aria-label="更正内容"] { flex: 2 1 240px; }
.punch-edit select { flex: 0 1 180px; width: auto; }
.punch-late { color: var(--risk); }
.punch-form input[type="date"] { flex: 0 1 170px; width: auto; }
.punch-form { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; align-items: center; }
.punch-form select, .punch-form input { padding: 6px 10px; border: 1px solid var(--line); border-radius: var(--r-ctl); font: inherit; }
.punch-form input[aria-label="整改项内容"] { flex: 2 1 240px; }
.punch-form input[aria-label="整改备注"] { flex: 1 1 140px; }
</style>
