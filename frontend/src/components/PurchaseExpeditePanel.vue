<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { buyer } from '../modules/shared'
import { quantityText as qty } from '../utils/quantity'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'
import SupplierReplyReader from './SupplierReplyReader.vue'

const props = defineProps<{ projectId?: number; revision?: number }>()

const scope = ref<'all' | 'overdue' | '3d' | '7d'>('all')
const search = ref('')
const data = ref<Row | null>(null)
const loading = ref(false)
const error = ref('')
let generation = 0

const canFollowUp = computed(() => buyer())
const suppliers = computed<Row[]>(() => (data.value?.suppliers || []) as Row[])
const summary = computed<Row>(() => (data.value?.summary || {}) as Row)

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
// 从来信点“识别交期回复”过来：带着信的正文打开识别框。
const route = useRoute()
const replyText = ref('')
let openedMail = ''
async function openMail() {
  const id = String(route?.query.mail || '')
  if (!id || id === openedMail || !replyReady.value) return
  openedMail = id
  try {
    const letter = (await read('/business/mail/', { id })).results[0]
    const supplier = letter && suppliers.value.find(row => row.supplier === letter.partner)
    if (!supplier) { error.value = '这家供应商在当前范围内没有未到货的采购单。'; return }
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

function buildChaseText(supplier: Row): string {
  const header = `【催货清单】${supplier.supplier_name}${supplier.contact ? `（${supplier.contact}）` : ''}，您好！以下在途订单请帮忙核对发货进度：`
  const rows = ((supplier.lines || []) as Row[]).map((line, idx) => {
    const spec = [line.specification, line.drawing_number ? `图号 ${line.drawing_number}` : ''].filter(Boolean).join(' / ')
    const status = line.overdue ? `已逾期 ${line.overdue_days} 天` : line.due_date ? `承诺交期 ${line.due_date}` : '待确认交期'
    return `${idx + 1}. 采购单 ${line.purchase_code}｜${line.item_name}${spec ? `（${spec}）` : ''}｜未到 ${qty(line.open_quantity)} ${line.unit || ''}｜${status}`
  })
  return [header, ...rows, '辛苦回复预计发出时间或快递单号，谢谢！'].join('\n')
}

async function copyChaseList(supplier: Row) {
  const text = buildChaseText(supplier)
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success(`已复制「${supplier.supplier_name}」催货清单，可直接粘贴到微信发送。`)
  } catch {
    ElMessage.info(text)
  }
}
</script>
<template>
  <section class="expedite-board" aria-label="供应商催货看板">
    <div v-if="data" class="expedite-kpis" role="group" aria-label="催货概览">
      <button type="button" class="expedite-kpi is-risk" :class="{ active: scope === 'overdue' }" @click="scope = 'overdue'">
        <span>已逾期未到</span>
        <strong>{{ summary.overdue_lines ?? 0 }} 行</strong>
      </button>
      <button type="button" class="expedite-kpi is-warn" :class="{ active: scope === '3d' }" @click="scope = '3d'">
        <span>3 天内到期</span>
        <strong>{{ summary.due_3d_lines ?? 0 }} 行</strong>
      </button>
      <button type="button" class="expedite-kpi" :class="{ active: scope === '7d' }" @click="scope = '7d'">
        <span>7 天内到期</span>
        <strong>{{ summary.due_7d_lines ?? 0 }} 行</strong>
      </button>
      <button type="button" class="expedite-kpi" :class="{ active: scope === 'all' }" @click="scope = 'all'">
        <span>全部在途明细</span>
        <strong>{{ summary.total_open_lines ?? 0 }} 行 · {{ summary.supplier_count ?? 0 }} 家供应商</strong>
      </button>
    </div>

    <form class="expedite-toolbar" @submit.prevent="load">
      <input v-model="search" aria-label="搜索催货看板" placeholder="供应商、采购单号、项目、物料、图号" />
      <el-button native-type="submit" :loading="loading">查询</el-button>
      <el-button :disabled="loading" @click="search = ''; scope = 'all'; load()">重置</el-button>
    </form>

    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />

    <p v-else-if="!loading && !suppliers.length" class="panel muted expedite-empty">当前筛选下暂无待催货的在途采购明细。</p>

    <div v-else class="expedite-suppliers" :aria-busy="loading">
      <article v-for="sup in suppliers" :key="sup.supplier" class="panel expedite-card">
        <header class="expedite-card-head">
          <div>
            <h3>{{ sup.supplier_name }}</h3>
            <small class="muted">
              {{ sup.supplier_code }}
              <template v-if="sup.contact || sup.phone"> · {{ [sup.contact, sup.phone].filter(Boolean).join(' ') }}</template>
              · 共 {{ sup.total_lines }} 行未到齐
            </small>
          </div>
          <div class="expedite-card-actions">
            <span v-if="sup.overdue_lines > 0" class="expedite-pill is-risk">已逾期 {{ sup.overdue_lines }} 行</span>
            <span v-else-if="sup.due_3d_lines > 0" class="expedite-pill is-warn">3 天内到期 {{ sup.due_3d_lines }} 行</span>
            <el-button size="small" @click="copyChaseList(sup)">复制催货清单</el-button>
            <el-button v-if="replyReady && canFollowUp" size="small" @click="openReply(sup)">粘贴供应商回复</el-button>
          </div>
        </header>

        <BusinessTable :label="`${sup.supplier_name}待催货明细`" :data="sup.lines" :numbered="false">
          <el-table-column label="采购单 / 项目" min-width="155">
            <template #default="{ row }">
              <router-link :to="{ path: `/projects/${row.project}`, query: { tab: 'purchases', resource: 'purchases', focus: row.purchase } }">
                <strong>{{ row.purchase_code }}</strong>
              </router-link>
              <small class="ex-sub">{{ row.project_code }} · {{ row.project_name }}</small>
            </template>
          </el-table-column>
          <el-table-column label="物料 / 规格 / 图号" min-width="180">
            <template #default="{ row }">
              <strong>{{ row.item_name }}</strong>
              <small class="ex-sub">{{ [row.item_code, row.specification, row.drawing_number ? `图号 ${row.drawing_number}` : ''].filter(Boolean).join(' · ') }}</small>
            </template>
          </el-table-column>
          <el-table-column label="未到 / 采购" width="110" align="right">
            <template #default="{ row }">
              <strong class="ex-open">{{ qty(row.open_quantity) }} {{ row.unit }}</strong>
              <small class="ex-sub">采 {{ qty(row.quantity) }}<template v-if="Number(row.pending_quantity) > 0"> · 待检 {{ qty(row.pending_quantity) }}</template></small>
            </template>
          </el-table-column>
          <el-table-column label="承诺交期" width="135">
            <template #default="{ row }">
              <span :class="{ 'ex-late': row.overdue }">{{ row.due_date || '未设置' }}</span>
              <small v-if="row.overdue" class="ex-late ex-sub">已逾期 {{ row.overdue_days }} 天</small>
              <small v-else-if="row.days_left != null && row.days_left <= 3" class="ex-warn ex-sub">{{ row.days_left === 0 ? '今天到期' : `${row.days_left} 天后到期` }}</small>
            </template>
          </el-table-column>
          <el-table-column label="最近跟进" min-width="175">
            <template #default="{ row }">
              <template v-if="row.latest_note">
                <span>{{ row.latest_note.note }}</span>
                <small class="ex-sub">{{ row.latest_note.actor }} · {{ row.latest_note.date }}</small>
              </template>
              <span v-else class="muted">暂无跟进记录</span>
            </template>
          </el-table-column>
          <el-table-column v-if="canFollowUp" label="操作" width="96" fixed="right">
            <template #default="{ row }">
              <el-button size="small" type="primary" link @click="openFollowUp(row)">催货跟进</el-button>
            </template>
          </el-table-column>
        </BusinessTable>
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
.expedite-board { display: grid; gap: 12px; }
.expedite-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; }
.expedite-kpi { display: grid; gap: 4px; text-align: left; padding: 10px 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--panel); color: inherit; cursor: pointer; }
.expedite-kpi span { font-size: 12px; color: var(--ink-4); }
.expedite-kpi strong { font-size: 18px; color: var(--brand-ink); font-variant-numeric: tabular-nums; }
.expedite-kpi.is-risk strong { color: var(--risk); }
.expedite-kpi.is-warn strong { color: var(--warn); }
.expedite-kpi.active { border-color: var(--brand-line); background: var(--brand-wash-2); }
.expedite-toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.expedite-toolbar input { flex: 1 1 240px; max-width: 380px; }
.expedite-empty { padding: 24px; text-align: center; }
.expedite-suppliers { display: grid; gap: 12px; }
.expedite-card { margin: 0; padding: 14px 16px; display: grid; gap: 10px; }
.expedite-card-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.expedite-card-head h3 { margin: 0; font-size: 15px; }
.expedite-card-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.expedite-pill { padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 500; }
.expedite-pill.is-risk { background: var(--risk-wash); color: var(--risk); }
.expedite-pill.is-warn { background: var(--warn-wash); color: var(--warn); }
.ex-sub { display: block; color: var(--mute); font-size: 12px; }
.ex-open { color: var(--brand-ink); font-variant-numeric: tabular-nums; }
.ex-late { color: var(--risk); font-weight: 600; }
.ex-warn { color: var(--warn); font-weight: 500; }
.follow-form { display: grid; gap: 12px; }
.follow-form label { display: grid; gap: 6px; font-size: 13px; }
</style>
