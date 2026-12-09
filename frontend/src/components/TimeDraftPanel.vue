<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { today } from '../forms'
import { hrSummaryReader } from '../session'
import { message, requestKey } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import BusinessTable from './BusinessTable.vue'

const props = defineProps<{ revision?: number }>()
const emit = defineEmits<{ changed: [] }>()

const drafts = ref<Row[]>([])
const loading = ref(false)
const error = ref('')
const statusFilter = ref('pending')
const selectedIds = ref<number[]>([])
const command = ref<Command | null>(null)
const batchBusy = ref(false)

const showCompare = ref(false)
const compareMonth = ref(today().slice(0, 7))
const compareData = ref<Row | null>(null)
const compareBusy = ref(false)
const compareError = ref('')

// 全员考勤口径：与后端 attendance-compare 一致，人事、财务、管理员或获授权的总经理。
const canCompare = computed(() => hrSummaryReader())
const confirmableDrafts = computed(() => drafts.value.filter(d => d.can_confirm))
let generation = 0

async function loadDrafts() {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const res = await read('/business/time/self-drafts/', statusFilter.value ? { status: statusFilter.value } : {})
    if (current !== generation) return
    drafts.value = res?.results || []
    selectedIds.value = []
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

async function openSelfSubmit() {
  error.value = ''
  try {
    const res = await read('/business/tasks/', { project_open: 'true', page_size: 100 })
    const options = (res?.results || [])
      .filter((t: Row) => t.status === 'open' || t.status === 'done')
      .map((t: Row) => ({ value: t.id, label: `${t.project_code} · ${t.title}` }))
    if (!options.length) {
      ElMessage.info('当前没有可填报工时的项目执行任务。')
      return
    }
    command.value = {
      title: '自助填报工时草稿',
      path: '/business/time/self-drafts/',
      fields: [
        { key: 'task', label: '所属任务', type: 'select', options },
        { key: 'date', label: '工作日期', type: 'date', initial: today() },
        { key: 'hours', label: '工时（小时，最多 24）', initial: '8' },
        { key: 'reason', label: '工作内容说明', optional: true, placeholder: '如：装配主机架与气路测试' },
      ],
      notice: { type: 'info', text: '草稿提交后不直接计入项目成本，须经专业主管或项目经理批量确认后生成正式工时台账。' },
    }
  } catch (e) {
    error.value = message(e)
  }
}

function toggleSelect(id: number, checked: boolean) {
  if (checked) {
    if (!selectedIds.value.includes(id)) selectedIds.value = [...selectedIds.value, id]
  } else {
    selectedIds.value = selectedIds.value.filter(x => x !== id)
  }
}

async function runBatch(action: 'confirm' | 'reject') {
  if (!selectedIds.value.length || batchBusy.value) return
  batchBusy.value = true
  error.value = ''
  try {
    const res = await write('/business/time/confirm-batch/', {
      ids: selectedIds.value,
      action,
      note: action === 'reject' ? '主管退回重填' : '',
    }, requestKey())
    ElMessage.success(action === 'confirm' ? `已批量确认 ${res.count} 条工时并入账。` : `已驳回 ${res.count} 条工时草稿。`)
    await loadDrafts()
    emit('changed')
  } catch (e) {
    error.value = message(e)
  } finally {
    batchBusy.value = false
  }
}

async function loadCompare() {
  compareBusy.value = true
  compareError.value = ''
  try {
    compareData.value = await read('/business/time/attendance-compare/', { month: compareMonth.value })
  } catch (e) {
    compareError.value = message(e)
  } finally {
    compareBusy.value = false
  }
}

function toggleCompare() {
  showCompare.value = !showCompare.value
  if (showCompare.value && !compareData.value) void loadCompare()
}

watch(() => props.revision, () => { void loadDrafts() })
watch(statusFilter, () => { void loadDrafts() })
onBeforeUnmount(() => { generation++ })
void loadDrafts()
</script>

<template>
  <section class="panel td-panel" aria-label="自助工时草稿与考勤核对">
    <div class="td-head">
      <div>
        <h3>员工自助工时草稿 · 主管批量确认</h3>
        <p class="muted">员工按任务提交工时草稿，经专业主管或项目经理一键批量确认后自动生成不可变正式工时流水。</p>
      </div>
      <div class="toolbar">
        <select v-model="statusFilter" aria-label="草稿状态筛选" class="td-select">
          <option value="pending">待确认</option>
          <option value="confirmed">已确认入账</option>
          <option value="rejected">已驳回</option>
          <option value="">全部</option>
        </select>
        <el-button type="primary" @click="openSelfSubmit">填报工时草稿</el-button>
        <el-button
          v-if="confirmableDrafts.length"
          type="success"
          :disabled="!selectedIds.length"
          :loading="batchBusy"
          @click="runBatch('confirm')"
        >批量确认入账（{{ selectedIds.length }}）</el-button>
        <el-button
          v-if="confirmableDrafts.length"
          type="danger"
          plain
          :disabled="!selectedIds.length"
          :loading="batchBusy"
          @click="runBatch('reject')"
        >批量驳回</el-button>
        <el-button v-if="canCompare" plain @click="toggleCompare">
          {{ showCompare ? '收起考勤工时核对' : '企微考勤 vs 项目工时核对' }}
        </el-button>
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <p v-if="!loading && !drafts.length" class="muted">当前没有符合条件的工时草稿。</p>

    <BusinessTable v-if="drafts.length" label="工时草稿列表" :data="drafts" stripe>
      <el-table-column v-if="confirmableDrafts.length" label="选" width="46">
        <template #default="{ row }">
          <input
            v-if="row.can_confirm"
            type="checkbox"
            :checked="selectedIds.includes(row.id)"
            :aria-label="`选择草稿 ${row.id}`"
            @change="toggleSelect(row.id, ($event.target as HTMLInputElement).checked)"
          />
        </template>
      </el-table-column>
      <el-table-column label="项目 / 任务" min-width="200">
        <template #default="{ row }">
          <strong>{{ row.project_code }}</strong> · {{ row.task_title }}
          <small class="record-secondary">{{ row.project_name }}</small>
        </template>
      </el-table-column>
      <el-table-column label="员工" prop="user_name" width="110" />
      <el-table-column label="日期" prop="date" width="110" />
      <el-table-column label="工时" width="90" align="right">
        <template #default="{ row }">{{ row.hours }} h</template>
      </el-table-column>
      <el-table-column label="说明" prop="reason" min-width="150" />
      <el-table-column label="状态" width="110">
        <template #default="{ row }">
          <span>{{ row.status_label }}</span>
          <small v-if="row.review_note" class="record-secondary">{{ row.review_note }}</small>
        </template>
      </el-table-column>
    </BusinessTable>

    <div v-if="showCompare && canCompare" class="td-compare">
      <div class="td-head">
        <div>
          <h4>企微月度考勤工时 vs 项目已确认工时核对</h4>
          <p class="muted">对比企微出勤（实出勤×8h + 加班）与项目已确认工时，识别未归属项目的工时缺口。</p>
        </div>
        <div class="toolbar">
          <input v-model="compareMonth" type="month" class="td-select" aria-label="核对月份" @change="loadCompare" />
          <el-button :loading="compareBusy" @click="loadCompare">查询</el-button>
        </div>
      </div>
      <el-alert v-if="compareError" :title="compareError" type="error" :closable="false" />
      <p v-else-if="compareData && !compareData.results?.length" class="muted">{{ compareMonth }} 暂无考勤或项目工时数据。</p>
      <BusinessTable v-else-if="compareData?.results?.length" label="考勤工时核对表" :data="compareData.results" :numbered="true" stripe>
        <el-table-column label="员工" min-width="130">
          <template #default="{ row }">
            <strong>{{ row.employee_name }}</strong>
            <small v-if="row.department" class="record-secondary">{{ row.department }}</small>
          </template>
        </el-table-column>
        <el-table-column label="实出勤(天)" prop="actual_days" width="100" align="right" />
        <el-table-column label="加班(h)" prop="overtime_hours" width="90" align="right" />
        <el-table-column label="考勤总工时(h)" prop="attendance_hours" width="120" align="right" />
        <el-table-column label="项目已确认(h)" prop="project_hours" width="120" align="right" />
        <el-table-column label="未归属工时(h)" prop="unallocated_hours" width="120" align="right" />
        <el-table-column label="项目工时覆盖率" width="120" align="right">
          <template #default="{ row }">{{ row.coverage_pct == null ? '—' : `${row.coverage_pct}%` }}</template>
        </el-table-column>
      </BusinessTable>
    </div>

    <ActionDialog :command="command" @close="command = null" @saved="command = null; loadDrafts(); emit('changed')" />
  </section>
</template>

<style scoped>
.td-panel { display: flex; flex-direction: column; gap: 12px; margin-bottom: 16px; }
.td-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 10px; }
.td-head h3, .td-head h4 { margin: 0 0 4px; font-size: 16px; }
.td-head p { margin: 0; font-size: 13px; }
.td-select { min-height: 32px; padding: 0 10px; border: 1px solid var(--line); border-radius: 6px; background: #fff; font-size: 13px; }
.td-compare { border-top: 1px solid var(--surface-border); padding-top: 14px; display: flex; flex-direction: column; gap: 10px; }
</style>
