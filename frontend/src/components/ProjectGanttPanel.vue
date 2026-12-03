<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { read } from '../api'
import { message } from '../utils/request'
import BusinessTable from './BusinessTable.vue'
import type { Row } from '../types'
import { ganttHeight, ganttOption, workloadOption } from '../utils/project-charts'

// ECharts 只在打开排期页时按需加载，不拖慢项目列表首屏。
const EChart = defineAsyncComponent(() => import('./EChart.vue'))

interface GanttPhase {
  key: string
  label: string
  start: string
  end: string
  total: number
  done: number
  overdue: number
}
interface GanttProject {
  id: number
  code: string
  name: string
  customer_name: string
  manager_name: string
  status: string
  status_label: string
  start: string
  end: string
  task_total: number
  task_done: number
  task_overdue: number
  progress_pct: number
  phases: GanttPhase[]
}

const props = defineProps<{ revision?: number }>()
const statusFilter = ref('')
const loading = ref(false)
const error = ref('')
const data = ref<{
  today: string
  range_start: string
  range_end: string
  projects: GanttProject[]
  workload: Row[]
} | null>(null)
let generation = 0

async function load() {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const res = await read('/business/projects/gantt/', statusFilter.value ? { status: statusFilter.value } : {})
    if (current === generation) data.value = res
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

function dayMs(iso: string) {
  return new Date(iso + 'T00:00:00').getTime()
}

const spanDays = computed(() => {
  if (!data.value) return 30
  return Math.max(1, Math.round((dayMs(data.value.range_end) - dayMs(data.value.range_start)) / 86400000))
})

function barStyle(start: string, end: string) {
  if (!data.value) return {}
  const base = dayMs(data.value.range_start)
  const leftDays = Math.max(0, (dayMs(start) - base) / 86400000)
  const widthDays = Math.max(1, (dayMs(end) - dayMs(start)) / 86400000 + 1)
  const left = Math.min(98, (leftDays / spanDays.value) * 100)
  const width = Math.max(2, Math.min(100 - left, (widthDays / spanDays.value) * 100))
  return { left: `${left.toFixed(2)}%`, width: `${width.toFixed(2)}%` }
}

const todayLeft = computed(() => {
  if (!data.value) return '0%'
  const offset = (dayMs(data.value.today) - dayMs(data.value.range_start)) / 86400000
  const pct = Math.max(0, Math.min(100, (offset / spanDays.value) * 100))
  return `${pct.toFixed(2)}%`
})

const router = useRouter()
const gantt = computed(() => (data.value?.projects.length ? ganttOption(data.value as unknown as Parameters<typeof ganttOption>[0]) : null))
// 图只画手上有未完成任务的人；只有近期工时、没有在办任务的人看下方表格。
const busy = computed(() => (data.value?.workload || []).filter(row => Number(row.open_tasks) > 0))
const workload = computed(() => (busy.value.length ? workloadOption(busy.value) : null))
function openProject(params: Record<string, unknown>) {
  const project = data.value?.projects[Number(params.dataIndex)]
  if (project && params.seriesName !== '起点') void router.push(`/projects/${project.id}`)
}

watch(() => props.revision, () => { void load() })
watch(statusFilter, () => { void load() })
onBeforeUnmount(() => { generation++ })
void load()
</script>

<template>
  <div class="gantt-wrap">
    <section class="panel" aria-label="项目排期甘特图">
      <div class="gantt-head">
        <div>
          <h2>多项目排期甘特图</h2>
          <p class="muted">基于各项目签约/计划交期与阶段任务实时聚合（只读视图，不另建排程表）。红线为今日 {{ data?.today || '' }}。</p>
        </div>
        <div class="toolbar">
          <select v-model="statusFilter" aria-label="按状态筛选排期" class="gantt-select">
            <option value="">在执行 / 交付 / 质保中</option>
            <option value="active">仅执行中</option>
            <option value="delivering">仅交付中</option>
            <option value="warranty">仅质保中</option>
            <option value="closed">已结项</option>
          </select>
          <el-button :loading="loading" @click="load">刷新</el-button>
        </div>
      </div>

      <el-alert v-if="error" :title="error" type="error" :closable="false" />
      <p v-else-if="loading && !data" class="muted">正在加载项目排期…</p>
      <p v-else-if="data && !data.projects.length" class="muted">当前筛选范围内没有项目。</p>

      <EChart v-if="gantt" :option="gantt" label="多项目排期甘特图：每个项目从开始到交期的横条，深色为已完成比例，红色为逾期或超期，竖线为今天" :height="ganttHeight(data!.projects.length)" class="gantt-chart" @select="openProject" />
      <details v-if="data && data.projects.length" class="gantt-details"><summary>查看排期明细与阶段进度</summary>
      <div class="gantt-board">
        <div class="gantt-axis">
          <span class="gantt-col-name">项目 / 交期</span>
          <div class="gantt-track-axis">
            <span>{{ data.range_start }}</span>
            <span>今日 {{ data.today }}</span>
            <span>{{ data.range_end }}</span>
          </div>
        </div>

        <div v-for="proj in data.projects" :key="proj.id" class="gantt-row">
          <div class="gantt-col-name">
            <router-link :to="`/projects/${proj.id}`"><strong>{{ proj.code }}</strong> {{ proj.name }}</router-link>
            <small class="record-secondary">
              {{ proj.customer_name }} · {{ proj.manager_name }} · {{ proj.task_done }}/{{ proj.task_total }} 任务
              <span v-if="proj.task_overdue" class="gantt-risk">· 逾期 {{ proj.task_overdue }}</span>
            </small>
          </div>
          <div class="gantt-track">
            <div class="gantt-today" :style="{ left: todayLeft }" aria-hidden="true" />
            <div
              class="gantt-bar"
              :class="{ 'is-risk': proj.task_overdue > 0 || (proj.status === 'active' && proj.end < data.today) }"
              :style="barStyle(proj.start, proj.end)"
              :title="`${proj.code} ${proj.start} 至 ${proj.end}（完成 ${proj.progress_pct}%）`"
            >
              <span class="gantt-bar-fill" :style="{ width: `${proj.progress_pct}%` }" />
              <span class="gantt-bar-text">{{ proj.start }} ~ {{ proj.end }}（{{ proj.progress_pct }}%）</span>
            </div>
            <div v-if="proj.phases.length" class="gantt-phases">
              <span
                v-for="ph in proj.phases"
                :key="ph.key"
                class="gantt-phase-pill"
                :class="{ 'is-done': ph.done === ph.total, 'is-risk': ph.overdue > 0 }"
              >
                {{ ph.label }} {{ ph.done }}/{{ ph.total }}
              </span>
            </div>
          </div>
        </div>
      </div>
      </details>
    </section>

    <section v-if="data" class="panel" aria-label="工程师任务负荷">
      <div class="gantt-head">
        <div>
          <h2>人员与工程师任务负荷</h2>
          <p class="muted">汇总当前未完成任务、逾期任务、并行项目数与近 30 天已确认工时，辅助排工与瓶颈识别。</p>
        </div>
      </div>
      <p v-if="!data.workload.length" class="muted">当前所选项目暂无分配中的任务或近期工时记录。</p>
      <EChart v-if="workload" :option="workload" label="人员任务负荷：每人未完成任务数，红色为逾期任务" :height="56 + busy.length * 30" class="gantt-chart" />
      <BusinessTable v-if="data.workload.length" label="人员负荷表" :data="data.workload" :numbered="true" stripe>
        <el-table-column label="人员" min-width="140">
          <template #default="{ row }">
            <strong>{{ row.name }}</strong>
            <small v-if="row.department" class="record-secondary">{{ row.department }}</small>
          </template>
        </el-table-column>
        <el-table-column label="未完成任务" prop="open_tasks" width="110" align="right" />
        <el-table-column label="逾期任务" width="100" align="right">
          <template #default="{ row }">
            <span :class="Number(row.overdue_tasks) > 0 ? 'gantt-risk' : ''">{{ row.overdue_tasks }}</span>
          </template>
        </el-table-column>
        <el-table-column label="并行项目数" prop="project_count" width="110" align="right" />
        <el-table-column label="近 30 天已确认工时" width="150" align="right">
          <template #default="{ row }">{{ row.hours_30d }} 小时</template>
        </el-table-column>
      </BusinessTable>
    </section>
  </div>
</template>

<style scoped>
.gantt-wrap { display: flex; flex-direction: column; gap: 16px; }
.gantt-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 12px; margin-bottom: 12px; }
.gantt-head h2 { margin: 0 0 4px; font-size: 17px; }
.gantt-head p { margin: 0; font-size: 13px; }
.gantt-select { min-height: 32px; padding: 0 10px; border: 1px solid var(--line); border-radius: 6px; background: #fff; font-size: 13px; }
.gantt-chart { margin-bottom: 12px; }
.gantt-details summary { cursor: pointer; color: var(--brand-ink); font-size: 13px; margin: 4px 0 10px; }
.gantt-board { display: flex; flex-direction: column; gap: 8px; overflow-x: auto; }
.gantt-axis, .gantt-row { display: grid; grid-template-columns: 260px minmax(420px, 1fr); gap: 14px; align-items: center; }
.gantt-axis { font-size: 12px; color: var(--ink-4); padding-bottom: 6px; border-bottom: 1px solid var(--line); }
.gantt-track-axis { display: flex; justify-content: space-between; }
.gantt-row { padding: 8px 0; border-bottom: 1px solid var(--line-3); }
.gantt-col-name a { color: var(--brand-ink); font-size: 13px; }
.gantt-track { position: relative; min-height: 44px; display: flex; flex-direction: column; justify-content: center; gap: 6px; padding: 4px 0; }
.gantt-today { position: absolute; top: 0; bottom: 0; width: 2px; background: var(--risk); opacity: 0.7; pointer-events: none; z-index: 2; }
.gantt-bar { position: relative; height: 22px; border-radius: 4px; background: var(--brand-wash); border: 1px solid var(--brand-line); overflow: hidden; }
.gantt-bar.is-risk { background: var(--risk-wash); border-color: var(--risk); }
.gantt-bar-fill { position: absolute; left: 0; top: 0; bottom: 0; background: var(--brand); opacity: 0.28; }
.gantt-bar.is-risk .gantt-bar-fill { background: var(--risk); opacity: 0.25; }
.gantt-bar-text { position: relative; z-index: 1; font-size: 11px; line-height: 20px; padding: 0 6px; white-space: nowrap; color: var(--ink); }
.gantt-phases { display: flex; flex-wrap: wrap; gap: 4px; }
.gantt-phase-pill { font-size: 11px; padding: 1px 6px; border-radius: 4px; background: var(--line-2); color: var(--ink-3); }
.gantt-phase-pill.is-done { background: var(--ok-wash); color: var(--ok); }
.gantt-phase-pill.is-risk { background: var(--risk-wash); color: var(--risk); }
.gantt-risk { color: var(--risk); font-weight: 600; }
@media (max-width: 720px) {
  .gantt-axis, .gantt-row { grid-template-columns: 1fr; gap: 6px; }
}
</style>
