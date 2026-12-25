<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read } from '../api'
import { today } from '../forms'
import { pageSize } from '../pagination'
import { purchasing } from '../session'
import { money } from '../utils/money'
import { message } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import BusinessTable from './BusinessTable.vue'
import ListPagination from './ListPagination.vue'
import TransferTools from './TransferTools.vue'

// 生产辅料：采购上传购买明细，系统按月照各项目的材料成本分摊，只计项目成本。
const props = defineProps<{ revision?: number }>()
const PATH = '/business/auxiliary-purchases/'
const thisYear = Number(today().slice(0, 4))
const years = Array.from({ length: 6 }, (_, index) => thisYear - index)
const year = ref(thisYear)
const month = ref('')
const search = ref('')
const includeCancelled = ref(false)
const page = ref(1)
const report = ref<Row | null>(null)
const list = ref<Row>({ results: [], count: 0, total_amount: '0.00' })
const picked = ref<number[]>([])
const busy = ref(false)
const error = ref('')
const command = ref<Command | null>(null)
const editable = computed(() => purchasing())
const filters = computed(() => ({
  year: year.value,
  ...(month.value ? { month: month.value } : {}),
  ...(search.value.trim() ? { search: search.value.trim() } : {}),
  ...(includeCancelled.value ? { include_cancelled: 'true' } : {}),
}))

let generation = 0
onBeforeUnmount(() => { generation++ })
async function load() {
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const [shares, rows] = await Promise.all([
      read(`${PATH}allocation/`, { year: year.value }),
      read(PATH, { ...filters.value, page: page.value, page_size: pageSize.value }),
    ])
    if (current !== generation) return
    report.value = shares
    list.value = rows
    picked.value = []
  } catch (e) { if (current === generation) error.value = message(e) } finally { if (current === generation) busy.value = false }
}
function query() { page.value = 1; void load() }
function add() {
  command.value = {
    title: '登记生产辅料', path: PATH, submitLabel: '保存',
    notice: { type: 'info', text: '只计入项目成本，不产生应付。已经走采购单、报销或公司日常费用的不要再登记。' },
    fields: [
      { key: 'date', label: '购买日期', type: 'date', initial: today() },
      { key: 'name', label: '辅料名称', placeholder: '例如：尼龙扎带' },
      { key: 'specification', label: '规格', optional: true },
      { key: 'quantity', label: '数量', optional: true },
      { key: 'unit', label: '单位', optional: true },
      { key: 'amount', label: '含税金额（元，总价）' },
      { key: 'vendor', label: '供应商', optional: true },
      { key: 'note', label: '备注', optional: true },
    ],
  }
}
function toggle(id: number) {
  picked.value = picked.value.includes(id) ? picked.value.filter(value => value !== id) : [...picked.value, id]
}
const live = computed(() => (list.value.results as Row[]).filter(row => !row.cancelled).map(row => Number(row.id)))
const allPicked = computed(() => !!live.value.length && live.value.every(id => picked.value.includes(id)))
function cancel() {
  const ids = [...picked.value]
  command.value = {
    title: `作废 ${ids.length} 条辅料`, path: `${PATH}cancel/`, submitLabel: '作废',
    notice: { type: 'warning', text: '作废后记录保留，不再分摊，相关项目的成本随之减少。' },
    fields: [{ key: 'reason', label: '作废原因', type: 'textarea' }],
    prepare: data => ({ ids, reason: data.reason }),
  }
}
function saved() { command.value = null; ElMessage.success('已保存，项目成本已按最新明细分摊。'); void load() }
watch(() => props.revision, load)
watch(pageSize, query)
void load()
</script>

<template>
  <section class="panel aux-panel" aria-label="生产辅料">
    <header class="panel-heading">
      <div>
        <h2>生产辅料</h2>
        <p class="muted">上传买过的扎带、胶水、螺丝等明细，系统按购买月份、照当月各项目的材料成本比例分摊到项目成本。不用填项目，也不产生应付。</p>
      </div>
      <div class="toolbar">
        <label class="inline-check">年份<select v-model.number="year" @change="query"><option v-for="value in years" :key="value" :value="value">{{ value }}</option></select></label>
        <TransferTools resource="auxiliary-purchases" :path="PATH" :params="filters" @changed="load" />
        <el-button v-if="editable" type="primary" @click="add">登记辅料</el-button>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />

    <template v-if="report">
      <h3>{{ report.year }} 年分摊 <small class="muted">合计 {{ money(report.total, { currency: true }) }}</small></h3>
      <el-alert v-if="Number(report.unallocated) > 0" type="warning" :closable="false" :title="`有 ${money(report.unallocated, { currency: true })} 没有分摊：那个月没有项目领料。补登领料后自动分摊。`" />
      <p v-if="!report.months.length" class="muted">这一年还没有辅料。点「导入导出 → 导入」上传明细，一次可传全年的。</p>
      <details v-for="row in report.months" :key="row.month" class="aux-month">
        <summary><strong>{{ row.month }}</strong><span>{{ row.count }} 条</span><span>{{ money(row.total, { currency: true }) }}</span><span class="muted">{{ row.projects ? `分给 ${row.projects} 个项目` : '未分摊' }}</span></summary>
        <ul v-if="row.projects">
          <li v-for="part in row.rows" :key="part.project"><router-link :to="{ path: `/projects/${part.project}`, query: { tab: 'cost' } }">{{ part.code }} · {{ part.name }}</router-link><span class="muted">当月用料 {{ money(part.materials) }}</span><strong>{{ money(part.amount, { currency: true }) }}</strong></li>
          <li v-if="row.others"><span>其他 {{ row.others.count }} 个项目</span><strong>{{ money(row.others.amount, { currency: true }) }}</strong></li>
        </ul>
        <p v-else class="muted">当月没有项目领料，补登后自动分摊。</p>
      </details>
    </template>

    <h3>购买明细 <small class="muted">{{ list.count }} 条，合计 {{ money(list.total_amount, { currency: true }) }}</small></h3>
    <form class="toolbar" @submit.prevent="query">
      <select v-model="month" aria-label="月份" @change="query"><option value="">全年</option><option v-for="value in 12" :key="value" :value="String(value)">{{ value }} 月</option></select>
      <input v-model="search" type="search" aria-label="搜索辅料" placeholder="名称、规格或供应商" />
      <label class="inline-check"><input v-model="includeCancelled" type="checkbox" @change="query" />含已作废</label>
      <el-button native-type="submit" :loading="busy">查询</el-button>
      <el-button v-if="editable && picked.length" type="danger" plain @click="cancel">作废选中的 {{ picked.length }} 条</el-button>
    </form>
    <BusinessTable v-if="list.results.length" label="辅料购买明细" :data="list.results" :row-offset="(page - 1) * pageSize" stripe>
      <el-table-column v-if="editable" width="50"><template #header><input type="checkbox" aria-label="选中本页" :checked="allPicked" @change="picked = allPicked ? [] : live" /></template><template #default="{ row }"><input v-if="!row.cancelled" type="checkbox" :aria-label="`选中 ${row.name}`" :checked="picked.includes(row.id)" @change="toggle(row.id)" /></template></el-table-column>
      <el-table-column prop="date" label="购买日期" width="115" />
      <el-table-column label="辅料" min-width="180"><template #default="{ row }"><span :class="{ 'aux-cancelled': row.cancelled }">{{ row.name }}<span v-if="row.specification" class="muted"> · {{ row.specification }}</span></span><small v-if="row.cancelled" class="record-secondary">已作废：{{ row.cancel_reason }}</small></template></el-table-column>
      <el-table-column label="数量" width="100" align="right"><template #default="{ row }">{{ row.quantity ? `${row.quantity} ${row.unit}` : '—' }}</template></el-table-column>
      <el-table-column label="含税金额" width="120" align="right"><template #default="{ row }">{{ money(row.amount) }}</template></el-table-column>
      <el-table-column label="供应商" min-width="130" show-overflow-tooltip><template #default="{ row }">{{ row.vendor || '—' }}</template></el-table-column>
      <el-table-column label="备注" min-width="120" show-overflow-tooltip><template #default="{ row }">{{ row.note || '—' }}</template></el-table-column>
      <el-table-column prop="created_by_name" label="登记人" width="100" />
    </BusinessTable>
    <p v-else-if="!busy" class="muted">没有符合条件的明细。</p>
    <ListPagination v-if="list.count > 0" :page="page" :total="list.count" @change="page = $event; load()" />
    <ActionDialog :command="command" @close="command = null" @saved="saved" />
  </section>
</template>

<style scoped>
.aux-panel h3 { margin: 18px 0 8px; }
.aux-month { border-bottom: 1px solid var(--surface-border); }
.aux-month summary { display: flex; flex-wrap: wrap; gap: 4px 18px; padding: 10px 4px; cursor: pointer; }
.aux-month summary::before { content: '▸'; color: var(--mute); }
.aux-month[open] summary::before { content: '▾'; }
.aux-month ul { list-style: none; margin: 0; padding: 0 4px 10px 22px; }
.aux-month li { display: flex; flex-wrap: wrap; gap: 4px 16px; padding: 5px 0; }
.aux-month li strong { margin-left: auto; font-variant-numeric: tabular-nums; }
.aux-cancelled { text-decoration: line-through; color: var(--mute); }
</style>
