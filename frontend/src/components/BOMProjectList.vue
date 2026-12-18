<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { projectTypes } from '../resource-ui'
import { read } from '../api'
import { pageSize as globalSize } from '../pagination'
import type { Row } from '../types'
import { message } from '../utils/request'
import ListPagination from './ListPagination.vue'
import StatusBadge from './StatusBadge.vue'

const phase = defineModel<string>('phase', { required: true })
const kind = defineModel<string>('kind', { required: true })
const page = defineModel<number>('page', { required: true })
const minSize = 50
const pageSize = computed(() => Math.max(globalSize.value, minSize))
const phases = { '': '全部', ongoing: '进行中', completed: '已完成', cancelled: '已取消' }
const rows = ref<Row[]>([])
const total = ref(0)
const loading = ref(false)
const error = ref('')
const retry = ref(0)
const heading = ref<HTMLElement>()

function selectPhase(value: string) {
  phase.value = value
  page.value = 1
}
function changePage(value: number) {
  page.value = value
  heading.value?.scrollIntoView?.({ block: 'nearest' })
}
watch([phase, page, pageSize, retry, kind], async ([, currentPage, size], [, , oldSize], onCleanup) => {
  if (oldSize && oldSize !== size && currentPage > 1) {
    changePage(1)
    return
  }
  let current = true
  onCleanup(() => { current = false })
  loading.value = true
  error.value = ''
  try {
    const data = await read('/business/projects/', {
      ordering: 'phase', project_type: kind.value || undefined, phase: phase.value || undefined, page: currentPage, page_size: size,
    })
    if (!current) return
    rows.value = data.results
    total.value = data.count
  } catch (e) {
    if (current) error.value = message(e)
  } finally {
    if (current) loading.value = false
  }
}, { immediate: true })
</script>

<template>
  <section class="panel resource-list bom-landing" aria-labelledby="bom-landing-heading">
    <div ref="heading" class="panel-heading">
      <h2 id="bom-landing-heading">选择项目查看 BOM <span v-if="!loading && !error" class="record-count">{{ total }}</span></h2>
      <div class="resource-status-tabs" role="group" aria-label="项目进度">
        <button v-for="(label, value) in phases" :key="value" type="button" :aria-pressed="phase === value" @click="selectPhase(value)">{{ label }}</button>
      </div>
      <select v-model="kind" aria-label="项目类型" @change="page = 1">
        <option value="">全部项目类型</option>
        <option v-for="(label, key) in projectTypes" :key="key" :value="key">{{ label }}</option>
      </select>
    </div>
    <p v-if="loading" class="muted" role="status">正在加载项目…</p>
    <div v-else-if="error" role="alert">
      项目加载失败，{{ error }}
      <el-button link type="primary" @click="retry++">重试</el-button>
      <el-button v-if="page > 1" link type="primary" @click="changePage(1)">返回第一页</el-button>
    </div>
    <template v-else>
      <ul v-if="rows.length">
        <li v-for="item in rows" :key="item.id">
          <router-link :to="{ path: '/bom', query: { project: item.id } }">
            <div class="project-line">
              <b>{{ item.code }}</b>
              <StatusBadge :value="item.status" :text="item.status === 'draft' ? '需求中' : undefined" />
            </div>
            <strong>{{ item.name }}</strong>
            <span class="customer">{{ [projectTypes[item.project_type], item.customer_name].filter(Boolean).join(' · ') }}</span>
            <div class="project-line details">
              <span>{{ item.due_date ? `交期 ${item.due_date}` : '交期未定' }}</span>
              <span v-if="item.manager_name">{{ item.manager_name }}</span>
            </div>
          </router-link>
        </li>
      </ul>
      <p v-else-if="phase || kind" class="muted" role="status">当前分组暂无项目。<el-button link type="primary" @click="kind = ''; selectPhase('')">查看全部项目</el-button></p>
      <p v-else class="muted" role="status">暂无可查看的项目，请联系项目经理核对项目成员。</p>
      <ListPagination v-if="total" :page="page" :total="total" :min-size="minSize" @change="changePage" />
    </template>
  </section>
</template>

<style scoped>
.panel-heading select { width: auto; max-width: 100%; }
.bom-landing ul { list-style: none; margin: 0; padding: 0; display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 280px), 1fr)); gap: 12px; }
.bom-landing a { display: flex; flex-direction: column; height: 100%; gap: 6px; padding: 12px 14px; border: 1px solid var(--surface-border); border-radius: var(--r-ctl); color: inherit; overflow-wrap: anywhere; }
.bom-landing a:hover, .bom-landing a:focus-visible { border-color: var(--brand-line); background: var(--brand-wash-2); }
.project-line { display: flex; justify-content: space-between; gap: 8px; align-items: center; font-size: 13px; }
.project-line b { font-variant-numeric: tabular-nums; }
.bom-landing strong { color: var(--brand-ink); font-size: 15px; }
.customer, .details { color: var(--ink-4); font-size: 13px; }
.details { margin-top: auto; }
.details span:first-child { white-space: nowrap; }
@media (max-width: 600px) {
  .bom-landing :deep(.list-pagination select) { padding-inline: 6px 24px; background-position: right 6px center; }
}
</style>
