<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import { dateTimeText } from '../utils/datetime'
import type { Row } from '../types'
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
    await write(`/business/deliveries/${props.delivery.id}/punch-items/`, { stage: stage.value, title: title.value.trim(), note: note.value.trim() }, requestKey())
    title.value = ''
    note.value = ''
    ElMessage.success('整改项已新增。')
    emit('changed')
    await load()
  } catch (e) {
    error.value = message(e)
  } finally {
    busy.value = false
  }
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
  <el-dialog :model-value="true" :title="`FAT / SAT 整改清单 · ${delivery.code}`" width="min(780px, 94vw)" append-to-body @close="emit('close')">
    <p class="muted">记录出厂预验收 (FAT) 和现场终验收 (SAT) 发现的待整改项，打印发货/验收单时自动带出签字确认。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <form v-if="editable" class="punch-form" @submit.prevent="addItem">
      <select v-model="stage" aria-label="验收阶段">
        <option value="fat">出厂预验收 (FAT)</option>
        <option value="sat">现场终验收 (SAT)</option>
      </select>
      <input v-model="title" type="text" required maxlength="200" placeholder="整改项内容（如：气路压力表更换、安全光栅联锁复检）" aria-label="整改项内容" />
      <input v-model="note" type="text" maxlength="500" placeholder="备注（选填）" aria-label="整改备注" />
      <el-button type="primary" native-type="submit" :loading="busy">新增</el-button>
    </form>
    <BusinessTable label="FAT / SAT 整改清单" :data="rows" :aria-busy="loading" max-height="380" stripe>
      <el-table-column prop="stage_label" label="阶段" width="140" />
      <el-table-column prop="title" label="整改项" min-width="200" />
      <el-table-column prop="note" label="说明" min-width="140" />
      <el-table-column label="状态" width="90">
        <template #default="{ row }">
          <el-tag :type="row.status === 'closed' ? 'success' : 'warning'" size="small">{{ row.status === 'closed' ? '已关闭' : '待整改' }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="关闭时间" width="150"><template #default="{ row }">{{ row.closed_at ? dateTimeText(row.closed_at) : '—' }}</template></el-table-column>
      <el-table-column v-if="editable" label="操作" width="90" fixed="right">
        <template #default="{ row }">
          <el-button size="small" :type="row.status === 'closed' ? 'default' : 'primary'" plain :loading="busy" @click="toggle(row)">{{ row.status === 'closed' ? '重开' : '关闭' }}</el-button>
        </template>
      </el-table-column>
    </BusinessTable>
    <template #footer><el-button @click="emit('close')">关闭</el-button></template>
  </el-dialog>
</template>
<style scoped>
.punch-form { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; align-items: center; }
.punch-form select, .punch-form input { padding: 6px 10px; border: 1px solid var(--line); border-radius: var(--r-ctl); font: inherit; }
.punch-form input[aria-label="整改项内容"] { flex: 2 1 240px; }
.punch-form input[aria-label="整改备注"] { flex: 1 1 140px; }
</style>
