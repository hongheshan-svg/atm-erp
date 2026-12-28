<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { buyer } from '../modules/shared'
import { useNarrow } from '../utils/media'
import { quantityText as qty } from '../utils/quantity'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'
import SupplierReplyReader from './SupplierReplyReader.vue'

const props = defineProps<{ projectId?: number; revision?: number }>()

const scope = ref<'all' | 'overdue' | '3d' | '7d'>('all')
const search = ref('')
const unfollowedOnly = ref(false)
const data = ref<Row | null>(null)
const loading = ref(false)
const error = ref('')
let generation = 0

// 窄屏下先看供应商列表，点选某家后进入明细视图，避免左右挤压或整页过长。
const narrow = useNarrow('(max-width: 900px)')
const activeSupplierId = ref<number | null>(null)
const narrowDetailOpen = ref(false)
const selectedLineIds = ref<number[]>([])

const canFollowUp = computed(() => buyer())
const rawSuppliers = computed<Row[]>(() => (data.value?.suppliers || []) as Row[])
const summary = computed<Row>(() => (data.value?.summary || {}) as Row)

const unfollowedCount = computed(() =>
  rawSuppliers.value.reduce((acc, sup) => acc + ((sup.lines || []) as Row[]).filter(line => !line.latest_note).length, 0),
)

const suppliers = computed<Row[]>(() => {
  if (!unfollowedOnly.value) return rawSuppliers.value
  return rawSuppliers.value.flatMap((sup): Row[] => {
    const lines = ((sup.lines || []) as Row[]).filter(line => !line.latest_note)
    if (!lines.length) return []
    const overdueLines = lines.filter(line => line.overdue).length
    const due3dLines = lines.filter(line => !line.overdue && line.days_left != null && Number(line.days_left) <= 3).length
    const earliestDue = lines.map(line => line.due_date).filter(Boolean).sort()[0] || null
    return [{
      ...sup,
      lines,
      total_lines: lines.length,
      overdue_lines: overdueLines,
      due_3d_lines: due3dLines,
      earliest_due_date: earliestDue,
    }]
  })
})

const activeSupplier = computed<Row | null>(() => {
  if (!suppliers.value.length) return null
  return suppliers.value.find(sup => Number(sup.supplier) === activeSupplierId.value) || suppliers.value[0]
})

const activeLines = computed<Row[]>(() => ((activeSupplier.value?.lines || []) as Row[]))

const selectedLines = computed<Row[]>(() => {
  if (!selectedLineIds.value.length) return []
  const picked = new Set(selectedLineIds.value)
  return activeLines.value.filter(line => picked.has(Number(line.id)))
})

const allLinesSelected = computed(() => activeLines.value.length > 0 && selectedLines.value.length === activeLines.value.length)
const someLinesSelected = computed(() => selectedLines.value.length > 0 && selectedLines.value.length < activeLines.value.length)

watch(suppliers, list => {
  if (!list.length) {
    activeSupplierId.value = null
    narrowDetailOpen.value = false
    selectedLineIds.value = []
    return
  }
  const exists = list.some(sup => Number(sup.supplier) === activeSupplierId.value)
  if (!exists) {
    activeSupplierId.value = Number(list[0].supplier)
    selectedLineIds.value = []
  } else {
    const validIds = new Set(activeLines.value.map(line => Number(line.id)))
    selectedLineIds.value = selectedLineIds.value.filter(id => validIds.has(id))
  }
}, { immediate: true })

function selectSupplier(id: unknown) {
  const num = Number(id)
  if (activeSupplierId.value !== num) {
    activeSupplierId.value = num
    selectedLineIds.value = []
  }
  if (narrow.value) narrowDetailOpen.value = true
}

function toggleAllLines(checked: boolean) {
  selectedLineIds.value = checked ? activeLines.value.map(line => Number(line.id)) : []
}

function toggleLine(id: unknown) {
  const num = Number(id)
  if (selectedLineIds.value.includes(num)) {
    selectedLineIds.value = selectedLineIds.value.filter(item => item !== num)
  } else {
    selectedLineIds.value = [...selectedLineIds.value, num]
  }
}

function supplierUnfollowed(sup: Row): number {
  return ((sup.lines || []) as Row[]).filter(line => !line.latest_note).length
}

const followDialog = ref<Row | null>(null)
const followNote = ref('')
const followDueDate = ref('')
const followSaving = ref(false)
const followError = ref('')

// 粘贴供应商回复：AI 启用时才显示入口；保存仍走下面的跟进表单。
const replyReady = ref(false)
const replySupplier = ref<Row | null>(null)
const replySaved = ref<number[]>([])
if (buyer()) read('/business/purchases/read-reply/').then(status => { replyReady.value = !!status?.ready; if (data.value) void openMail() }).catch(() => {})
function openReply(supplier: Row) {
  replySaved.value = []
  replySupplier.value = supplier
}
// 从来信点“识别交期回复”过来：带着信的正文打开识别框，并定位到对应供应商。
const route = useRoute()
const replyText = ref('')
let openedMail = ''
async function openMail() {
  const id = String(route?.query.mail || '')
  if (!id || id === openedMail || !replyReady.value) return
  openedMail = id
  try {
    const letter = (await read('/business/mail/', { id })).results[0]
    const supplier = letter && rawSuppliers.value.find(row => row.supplier === letter.partner)
    if (!supplier) { error.value = '这家供应商在当前范围内没有未到货的采购单。'; return }
    unfollowedOnly.value = false
    selectSupplier(supplier.supplier)
    replyText.value = letter.text
    openReply(supplier)
  } catch (e) { error.value = message(e) }
}
function followReply(row: Row) {
  openFollowUp(row)
  followNote.value = String(row.note || '')
  if (row.new_date) followDueDate.value = String(row.new_date)
}

async function load() {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const params: Record<string, unknown> = { scope: scope.value }
    if (props.projectId) params.project = props.projectId
    if (search.value.trim()) params.search = search.value.trim()
    const result = await read('/business/purchases/expedite/', params)
    if (current === generation) { data.value = result; void openMail() }
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

watch(() => [scope.value, props.projectId, props.revision], load, { immediate: true })

function resetFilters() {
  search.value = ''
  unfollowedOnly.value = false
  if (scope.value !== 'all') scope.value = 'all'
  else void load()
}

function openFollowUp(line: Row) {
  followDialog.value = line
  followNote.value = ''
  followDueDate.value = String(line.due_date || '')
  followError.value = ''
}

async function submitFollowUp() {
  if (!followDialog.value || followSaving.value) return
  if (!followNote.value.trim()) {
    followError.value = '请填写催货跟进情况（如预计发货时间、物流单号或异常说明）。'
    return
  }
  followSaving.value = true
  followError.value = ''
  try {
    const line = followDialog.value
    const payload: Record<string, unknown> = { note: followNote.value.trim() }
    if (followDueDate.value && followDueDate.value !== String(line.due_date || '')) {
      payload.line = line.id
      payload.due_date = followDueDate.value
    }
    await write(`/business/purchases/${line.purchase}/expedite/`, payload, requestKey())
    ElMessage.success('已登记催货跟进记录。')
    replySaved.value.push(Number(line.id))
    followDialog.value = null
    await load()
  } catch (e) {
    followError.value = message(e)
  } finally {
    followSaving.value = false
  }
}

function buildChaseText(supplier: Row, lines: Row[]): string {
  const header = `【催货清单】${supplier.supplier_name}${supplier.contact ? `（${supplier.contact}）` : ''}，您好！以下在途订单请帮忙核对发货进度：`
  const rows = lines.map((line, idx) => {
    const spec = [line.specification, line.drawing_number ? `图号 ${line.drawing_number}` : ''].filter(Boolean).join(' / ')
    const status = line.overdue ? `已逾期 ${line.overdue_days} 天` : line.due_date ? `承诺交期 ${line.due_date}` : '待确认交期'
    return `${idx + 1}. 采购单 ${line.purchase_code}｜${line.item_name}${spec ? `（${spec}）` : ''}｜未到 ${qty(line.open_quantity)} ${line.unit || ''}｜${status}`
  })
  return [header, ...rows, '辛苦回复预计发出时间或快递单号，谢谢！'].join('\n')
}

async function copyChaseList(supplier: Row) {
  const targetLines = selectedLines.value.length ? selectedLines.value : ((supplier.lines || []) as Row[])
  const text = buildChaseText(supplier, targetLines)
  const suffix = selectedLines.value.length ? `（已选 ${targetLines.length} 行）` : ''
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success(`已复制「${supplier.supplier_name}」催货清单${suffix}，可直接粘贴到微信发送。`)
  } catch {
    ElMessage.info(text)
  }
}
</script>
<template>
  <section class="expedite-board" aria-label="供应商催货看板">
    <div v-if="data" class="expedite-kpis" role="group" aria-label="催货概览">
      <button type="button" class="expedite-kpi is-risk" :class="{ active: scope === 'overdue' }" :aria-pressed="scope === 'overdue'" @click="scope = 'overdue'">
        <span>已逾期未到</span>
        <strong>{{ summary.overdue_lines ?? 0 }} 行</strong>
      </button>
      <button type="button" class="expedite-kpi is-warn" :class="{ active: scope === '3d' }" :aria-pressed="scope === '3d'" @click="scope = '3d'">
        <span>3 天内到期</span>
        <strong>{{ summary.due_3d_lines ?? 0 }} 行</strong>
      </button>
      <button type="button" class="expedite-kpi" :class="{ active: scope === '7d' }" :aria-pressed="scope === '7d'" @click="scope = '7d'">
        <span>7 天内到期</span>
        <strong>{{ summary.due_7d_lines ?? 0 }} 行</strong>
      </button>
      <button type="button" class="expedite-kpi" :class="{ active: scope === 'all' }" :aria-pressed="scope === 'all'" @click="scope = 'all'">
        <span>全部在途明细</span>
        <strong>{{ summary.total_open_lines ?? 0 }} 行 · {{ summary.supplier_count ?? 0 }} 家</strong>
      </button>
    </div>

    <form class="expedite-toolbar" @submit.prevent="load">
      <input v-model="search" aria-label="搜索催货看板" placeholder="供应商、采购单号、项目、物料、图号" />
      <el-button native-type="submit" :loading="loading">查询</el-button>
      <el-button :disabled="loading" @click="resetFilters">重置</el-button>
      <label v-if="rawSuppliers.length" class="expedite-check">
        <input v-model="unfollowedOnly" type="checkbox" />
        <span>仅看暂无跟进（{{ unfollowedCount }} 行）</span>
      </label>
    </form>

    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />

    <div v-else-if="!loading && !suppliers.length" class="panel muted expedite-empty">
      <p v-if="unfollowedOnly && rawSuppliers.length" style="margin: 0 0 8px">当前筛选下的在途采购明细均已有跟进记录。</p>
      <p v-else style="margin: 0">当前筛选下暂无待催货的在途采购明细。</p>
      <el-button v-if="unfollowedOnly && rawSuppliers.length" size="small" @click="unfollowedOnly = false">查看全部明细</el-button>
    </div>

    <div v-else class="expedite-split" :class="{ 'is-narrow': narrow }" :aria-busy="loading">
      <aside v-show="!narrow || !narrowDetailOpen" class="panel expedite-nav" aria-label="待催供应商列表">
        <header class="expedite-nav-head">
          <strong>供应商列表（{{ suppliers.length }}）</strong>
          <small class="muted">按逾期与交期排序</small>
        </header>
        <ul class="expedite-sup-list">
          <li v-for="sup in suppliers" :key="sup.supplier">
            <button
              type="button"
              class="expedite-sup-item"
              :class="{ active: Number(sup.supplier) === Number(activeSupplier?.supplier) }"
              :aria-current="Number(sup.supplier) === Number(activeSupplier?.supplier) ? 'true' : undefined"
              @click="selectSupplier(sup.supplier)"
            >
              <div class="expedite-sup-top">
                <strong class="expedite-sup-name" :title="String(sup.supplier_name || '')">{{ sup.supplier_name }}</strong>
                <span v-if="sup.overdue_lines > 0" class="expedite-pill is-risk">逾期 {{ sup.overdue_lines }}</span>
                <span v-else-if="sup.due_3d_lines > 0" class="expedite-pill is-warn">3天内 {{ sup.due_3d_lines }}</span>
                <span v-else class="expedite-pill is-normal">正常</span>
              </div>
              <div class="expedite-sup-meta">
                <span>{{ sup.total_lines }} 行未到</span>
                <span v-if="sup.earliest_due_date">最早 {{ sup.earliest_due_date }}</span>
                <span v-if="supplierUnfollowed(sup) > 0" class="ex-unfollowed">待跟进 {{ supplierUnfollowed(sup) }}</span>
                <span v-else class="ex-followed">已跟进</span>
              </div>
            </button>
          </li>
        </ul>
      </aside>

      <article v-if="activeSupplier && (!narrow || narrowDetailOpen)" class="panel expedite-detail" :aria-label="`${activeSupplier.supplier_name}催货明细`">
        <header class="expedite-card-head">
          <div class="expedite-detail-title">
            <el-button v-if="narrow" link type="primary" size="small" class="expedite-back" @click="narrowDetailOpen = false">← 返回供应商列表</el-button>
            <div class="expedite-title-row">
              <h3>{{ activeSupplier.supplier_name }}</h3>
              <span v-if="activeSupplier.overdue_lines > 0" class="expedite-pill is-risk">已逾期 {{ activeSupplier.overdue_lines }} 行</span>
              <span v-else-if="activeSupplier.due_3d_lines > 0" class="expedite-pill is-warn">3 天内到期 {{ activeSupplier.due_3d_lines }} 行</span>
            </div>
            <small class="muted">
              {{ activeSupplier.supplier_code }}
              <template v-if="activeSupplier.contact || activeSupplier.phone"> · {{ [activeSupplier.contact, activeSupplier.phone].filter(Boolean).join(' ') }}</template>
              · 共 {{ activeSupplier.total_lines }} 行未到齐
            </small>
          </div>
          <div class="expedite-card-actions">
            <el-button v-if="selectedLines.length" link size="small" @click="selectedLineIds = []">清空勾选</el-button>
            <el-button size="small" type="primary" plain @click="copyChaseList(activeSupplier)">
              {{ selectedLines.length ? `复制已选催货清单（${selectedLines.length}）` : '复制催货清单' }}
            </el-button>
            <el-button v-if="replyReady && canFollowUp" size="small" @click="openReply(activeSupplier)">粘贴供应商回复</el-button>
          </div>
        </header>

        <div class="expedite-table-wrap">
          <BusinessTable :key="String(activeSupplier.supplier)" :label="`${activeSupplier.supplier_name}待催货明细`" :data="activeLines" :numbered="false" :max-height="narrow ? undefined : 520" size="small" stripe>
            <el-table-column width="42" align="center">
              <template #header>
                <input
                  type="checkbox"
                  class="ex-checkbox"
                  aria-label="全选当前供应商明细"
                  :checked="allLinesSelected"
                  :indeterminate="someLinesSelected"
                  @change="toggleAllLines(($event.target as HTMLInputElement).checked)"
                />
              </template>
              <template #default="{ row }">
                <input
                  type="checkbox"
                  class="ex-checkbox"
                  :aria-label="`勾选 ${row.purchase_code} ${row.item_name}`"
                  :checked="selectedLineIds.includes(Number(row.id))"
                  @change="toggleLine(row.id)"
                />
              </template>
            </el-table-column>
            <el-table-column label="采购单 / 项目" min-width="148">
              <template #default="{ row }">
                <router-link :to="{ path: `/projects/${row.project}`, query: { tab: 'purchases', resource: 'purchases', focus: row.purchase } }">
                  <strong>{{ row.purchase_code }}</strong>
                </router-link>
                <small class="ex-sub" :title="`${row.project_code} · ${row.project_name}`">{{ row.project_code }} · {{ row.project_name }}</small>
              </template>
            </el-table-column>
            <el-table-column label="物料 / 规格 / 图号" min-width="175">
              <template #default="{ row }">
                <strong>{{ row.item_name }}</strong>
                <small class="ex-sub" :title="[row.item_code, row.specification, row.drawing_number ? `图号 ${row.drawing_number}` : ''].filter(Boolean).join(' · ')">
                  {{ [row.item_code, row.specification, row.drawing_number ? `图号 ${row.drawing_number}` : ''].filter(Boolean).join(' · ') }}
                </small>
              </template>
            </el-table-column>
            <el-table-column label="未到 / 采购" width="108" align="right">
              <template #default="{ row }">
                <strong class="ex-open">{{ qty(row.open_quantity) }} {{ row.unit }}</strong>
                <small class="ex-sub">采 {{ qty(row.quantity) }}<template v-if="Number(row.pending_quantity) > 0"> · 待检 {{ qty(row.pending_quantity) }}</template></small>
              </template>
            </el-table-column>
            <el-table-column label="承诺交期" width="124">
              <template #default="{ row }">
                <span :class="{ 'ex-late': row.overdue }">{{ row.due_date || '未设置' }}</span>
                <small v-if="row.overdue" class="ex-late ex-sub">已逾期 {{ row.overdue_days }} 天</small>
                <small v-else-if="row.days_left != null && row.days_left <= 3" class="ex-warn ex-sub">{{ row.days_left === 0 ? '今天到期' : `${row.days_left} 天后到期` }}</small>
              </template>
            </el-table-column>
            <el-table-column label="最近跟进" min-width="165">
              <template #default="{ row }">
                <template v-if="row.latest_note">
                  <span class="ex-note" :title="String(row.latest_note.note || '')">{{ row.latest_note.note }}</span>
                  <small class="ex-sub">{{ row.latest_note.actor }} · {{ row.latest_note.date }}</small>
                </template>
                <span v-else class="muted">暂无跟进记录</span>
              </template>
            </el-table-column>
            <el-table-column v-if="canFollowUp" label="操作" width="88" fixed="right">
              <template #default="{ row }">
                <el-button size="small" type="primary" link @click="openFollowUp(row)">催货跟进</el-button>
              </template>
            </el-table-column>
          </BusinessTable>
        </div>
      </article>
    </div>

    <SupplierReplyReader :supplier="replySupplier" :initial="replyText" :saved="replySaved" @close="replySupplier = null; replyText = ''" @follow="followReply" />

    <el-dialog :model-value="Boolean(followDialog)" title="登记供应商催货跟进" width="min(520px, 94vw)" @close="followDialog = null">
      <template v-if="followDialog">
        <p class="muted" style="margin-top: 0">
          {{ followDialog.purchase_code }} · {{ followDialog.item_name }}（未到 {{ qty(followDialog.open_quantity) }} {{ followDialog.unit }}）
        </p>
        <el-alert v-if="followError" :title="followError" type="error" :closable="false" style="margin-bottom: 10px" role="alert" />
        <div class="follow-form">
          <label>
            跟进说明（必填）
            <textarea v-model="followNote" rows="3" aria-label="催货跟进说明" placeholder="例如：已联系李工确认，本周五顺丰发出" :disabled="followSaving" />
          </label>
          <label>
            新承诺交期（选填，修改将同步更新本行交期）
            <input v-model="followDueDate" type="date" aria-label="新承诺交期" :disabled="followSaving" />
          </label>
        </div>
      </template>
      <template #footer>
        <el-button :disabled="followSaving" @click="followDialog = null">取消</el-button>
        <el-button type="primary" :loading="followSaving" @click="submitFollowUp">保存跟进</el-button>
      </template>
    </el-dialog>
  </section>
</template>
<style scoped>
.expedite-board { display: grid; gap: 10px; }
.expedite-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; }
.expedite-kpi { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; text-align: left; padding: 8px 12px; border: 1px solid var(--surface-border); border-radius: var(--r-field); background: var(--panel); color: inherit; cursor: pointer; transition: border-color .15s, background-color .15s; }
.expedite-kpi:hover { border-color: var(--brand-line); }
.expedite-kpi span { font-size: 12px; color: var(--ink-4); white-space: nowrap; }
.expedite-kpi strong { font-size: 15px; color: var(--brand-ink); font-variant-numeric: tabular-nums; white-space: nowrap; }
.expedite-kpi.is-risk strong { color: var(--risk); }
.expedite-kpi.is-warn strong { color: var(--warn); }
.expedite-kpi.active { border-color: var(--brand); background: var(--brand-wash-2); box-shadow: inset 0 0 0 1px var(--brand-line); }
.expedite-toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.expedite-toolbar input:not([type='checkbox']) { flex: 1 1 240px; max-width: 360px; }
.expedite-check { display: inline-flex; align-items: center; gap: 6px; margin-left: auto; font-size: 13px; color: var(--ink-3); cursor: pointer; user-select: none; }
.expedite-check input, .ex-checkbox { width: 15px; height: 15px; cursor: pointer; accent-color: var(--brand); }
.expedite-empty { padding: 28px 16px; text-align: center; }

.expedite-split {
  display: grid;
  grid-template-columns: minmax(260px, 300px) minmax(0, 1fr);
  gap: 12px;
  align-items: stretch;
  max-height: clamp(480px, calc(100vh - 260px), 700px);
}
.expedite-split.is-narrow {
  grid-template-columns: minmax(0, 1fr);
  max-height: none;
}

.expedite-nav {
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  min-height: 0;
  max-height: clamp(480px, calc(100vh - 260px), 700px);
  overflow: hidden;
}
.expedite-nav-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 12px;
  border-bottom: 1px solid var(--line-2);
  background: var(--subtle);
  font-size: 13px;
}
.expedite-nav-head small { font-size: 11px; }
.expedite-sup-list {
  list-style: none;
  margin: 0;
  padding: 6px;
  display: grid;
  align-content: start;
  gap: 4px;
  overflow-y: auto;
  flex: 1 1 auto;
}
.expedite-split.is-narrow .expedite-sup-list { max-height: 65vh; }
.expedite-sup-item {
  width: 100%;
  display: grid;
  gap: 4px;
  text-align: left;
  padding: 8px 10px;
  border: 1px solid transparent;
  border-left: 3px solid transparent;
  border-radius: var(--r-ctl);
  background: transparent;
  color: inherit;
  cursor: pointer;
  transition: background-color .12s, border-color .12s;
}
.expedite-sup-item:hover { background: var(--subtle); }
.expedite-sup-item.active {
  background: var(--brand-wash-2);
  border-color: var(--brand-line);
  border-left-color: var(--brand);
}
.expedite-sup-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; min-width: 0; }
.expedite-sup-name { font-size: 13px; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.expedite-sup-meta { display: flex; flex-wrap: wrap; gap: 2px 8px; font-size: 11px; color: var(--ink-4); font-variant-numeric: tabular-nums; }
.ex-unfollowed { color: var(--warn); }
.ex-followed { color: var(--ok); }

.expedite-detail {
  margin: 0;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
  min-height: 0;
  max-height: clamp(480px, calc(100vh - 260px), 700px);
  overflow: hidden;
}
.expedite-split.is-narrow .expedite-nav,
.expedite-split.is-narrow .expedite-detail { max-height: none; }
.expedite-card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--line-2);
  flex: none;
}
.expedite-detail-title { display: grid; gap: 2px; min-width: 0; }
.expedite-back { justify-self: start; padding: 0; margin-bottom: 2px; }
.expedite-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.expedite-card-head h3 { margin: 0; font-size: 15px; }
.expedite-card-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.expedite-table-wrap { flex: 1 1 auto; min-height: 0; overflow-y: auto; }
.expedite-table-wrap :deep(.el-table__cell) { padding: 6px 0; }

.expedite-pill { padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 500; white-space: nowrap; flex: none; }
.expedite-pill.is-risk { background: var(--risk-wash); color: var(--risk); }
.expedite-pill.is-warn { background: var(--warn-wash); color: var(--warn); }
.expedite-pill.is-normal { background: var(--subtle); color: var(--mute); border: 1px solid var(--line); }

.ex-sub { display: block; color: var(--mute); font-size: 12px; line-height: 1.35; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ex-note { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; line-height: 1.35; }
.ex-open { color: var(--brand-ink); font-variant-numeric: tabular-nums; }
.ex-late { color: var(--risk); font-weight: 600; }
.ex-warn { color: var(--warn); font-weight: 500; }
.follow-form { display: grid; gap: 12px; }
.follow-form label { display: grid; gap: 6px; font-size: 13px; }

@media (max-width: 900px) {
  .expedite-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .expedite-check { margin-left: 0; }
}
@media (max-width: 520px) {
  .expedite-kpis { grid-template-columns: 1fr; }
}
</style>
