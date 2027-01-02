<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { download, read, write } from '../api'
import { user } from '../session'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'

const opened = defineModel<boolean>({ required: true })
const emit = defineEmits<{ saved: [] }>()
const rows = ref<Row[]>([])
const unmatched = ref<Row[]>([])
const category = ref('')
const bankFilter = ref('')
const bankStatus = (row: Row): string => row.funds?.status || '无同额流水'
const bankCounts = computed(() => {
  const counts = new Map<string, number>()
  for (const row of unmatched.value) {
    const label = bankStatus(row)
    counts.set(label, (counts.get(label) || 0) + 1)
  }
  return counts
})
watch(bankCounts, counts => {
  if (!counts.has(bankFilter.value)) bankFilter.value = ''
})
const search = ref('')
const purchaseFilter = ref('')
const groupKey = (row: Row, code: string) => String(row.partner) + ':' + code
const purchaseGroups = computed(() => {
  const groups = new Map<string, { name: string, count: number }>()
  for (const row of unmatched.value) {
    for (const code of row.missing_pos || []) {
      const key = groupKey(row, code)
      const group = groups.get(key) || { name: code + ' · ' + row.partner_name, count: 0 }
      group.count++
      groups.set(key, group)
    }
  }
  return [...groups].sort((a, b) => b[1].count - a[1].count)
})
watch(purchaseGroups, groups => {
  if (!groups.some(([key]) => key === purchaseFilter.value)) purchaseFilter.value = ''
})
const categories = computed(() => {
  const counts = new Map<string, number>()
  for (const row of unmatched.value) {
    if (row.category) counts.set(row.category, (counts.get(row.category) || 0) + 1)
  }
  return [...counts]
})
watch(categories, list => {
  if (!list.some(([label]) => label === category.value)) category.value = ''
})
const visible = computed(() => {
  const q = search.value.trim().toLowerCase()
  return unmatched.value.filter(row => (!category.value || row.category === category.value)
    && (!bankFilter.value || bankStatus(row) === bankFilter.value)
    && (!purchaseFilter.value || row.missing_pos?.some((code: string) => groupKey(row, code) === purchaseFilter.value))
    && (!q || [row.invoice_number, row.partner_name, row.billing_month, ...(row.missing_pos || []), ...(row.funds?.distributions || []).flatMap((part: Row) => [part.order, part.project])].some(value => String(value || '').toLowerCase().includes(q))))
})
const chosen = ref<number[]>([])
const aiRows = ref<Row[]>([])
const aiChosen = ref<number[]>([])
const aiBusy = ref(false)
const review = ref<Row[]>([])
const claimReview = ref<Row[]>([])
const claimIssues = ref<Row[]>([])
const claimGroups = computed(() => {
  const groups = new Map<string, Row[]>()
  for (const row of claimReview.value) {
    const items = groups.get(row.claim) || []
    items.push(row)
    groups.set(row.claim, items)
  }
  return [...groups].map(([code, items]) => ({ code, items, head: items[0]! }))
})
const conflicts = computed(() => claimReview.value.filter(row => row.conflict).length)
const progress = ref('')
const finished = ref(false)
const completed = new Set<number>()
const sourceName = (row: Row) => row.source === 'payment' ? '原收付款' : row.source === 'ai' ? '模型' : row.source === 'learned' ? '历史经验' : '规则'
const busy = ref(false)
const error = ref('')
let generation = 0
let confirmationKey = ''
let aiConfirmKey = ''
const allChosen = computed(() => !!rows.value.length && chosen.value.length === rows.value.length)

watch([() => user.value?.id, () => user.value?.roles?.join(',')], () => {
  generation++
  opened.value = false
  rows.value = aiRows.value = unmatched.value = review.value = claimReview.value = claimIssues.value = []
  chosen.value = aiChosen.value = []
  progress.value = error.value = ''
  completed.clear()
})
watch(opened, async value => {
  const id = ++generation
  category.value = bankFilter.value = purchaseFilter.value = search.value = ''
  if (!value) return
  aiBusy.value = false
  finished.value = false
  completed.clear()
  review.value = []
  claimReview.value = claimIssues.value = []
  progress.value = ''
  rows.value = []
  unmatched.value = []
  chosen.value = []
  aiRows.value = []
  aiChosen.value = []
  error.value = ''
  busy.value = true
  confirmationKey = requestKey()
  aiConfirmKey = requestKey()
  try {
    const data = await read('/business/invoices/match/')
    if (id !== generation) return
    review.value = data.expense_review || []
    claimReview.value = data.claim_review || []
    claimIssues.value = data.claim_issues || []
    rows.value = data.results || []
    unmatched.value = data.unmatched || []
    chosen.value = rows.value.map(row => row.invoice)
  } catch (e) { if (id === generation) error.value = message(e) } finally { if (id === generation) busy.value = false }
}, { immediate: true })
// 勾选变化后是另一次提交，换新的幂等键；同一选择因网络问题重试仍沿用原键。
watch(chosen, () => { confirmationKey = requestKey() })
watch(aiChosen, () => { aiConfirmKey = requestKey() })

function toggleAll() {
  chosen.value = allChosen.value ? [] : rows.value.map(row => row.invoice)
}

async function exportReview() {
  if (busy.value || aiBusy.value) return
  const id = generation
  busy.value = true
  error.value = ''
  try {
    await download('/business/invoices/match/', '发票待核清单.xlsx', { file_format: 'xlsx' })
  } catch (e) { if (id === generation) error.value = message(e) }
  finally { if (id === generation) busy.value = false }
}

async function runAiMatch() {
  if (aiBusy.value || busy.value) return
  aiBusy.value = true
  error.value = ''
  const id = generation
  const existingIds = new Set(rows.value.map(r => Number(r.invoice)))
  const done = unmatched.value.filter(r => completed.has(r.invoice))
  try {
    while (id === generation) {
      const data = await write('/business/invoices/ai-match/', { use_ai: true, completed: [...completed] }, requestKey())
      if (id !== generation) return
      const meta = data.ai || {}
      const newlyDone = (meta.completed || []) as number[]
      for (const pk of newlyDone) completed.add(pk)
      const extra = ((data.results || []) as Row[]).filter(r => !existingIds.has(Number(r.invoice)))
      aiRows.value = [...aiRows.value.filter(r => completed.has(r.invoice)), ...extra]
      unmatched.value = [...done, ...(data.unmatched || [])]
      done.push(...((data.unmatched || []) as Row[]).filter(r => newlyDone.includes(r.invoice)))
      const noCandidates = meta.submitted?.length === 0 && !meta.pending && !meta.error && meta.ready
      progress.value = [meta.used ? (meta.name || '已调用模型') : noCandidates ? '没有可送模型的候选，请查看待核原因' : '本批未取得模型结果',
        '模型已分析 ' + completed.size + ' 张', '待送 ' + (meta.pending || 0) + ' 张', '待重试 ' + (meta.retry || 0) + ' 张',
        ...['规则', '原收付款', '历史经验', '模型'].map(label => label + '建议 ' + aiRows.value.filter(r => sourceName(r) === label).length + ' 张'),
      ].join(' · ')
      if (meta.error || meta.retry || meta.ready === false) {
        error.value = meta.error || (meta.retry ? '部分发票未返回结果，请重试未完成项。' : '模型未就绪，请管理员检查 AI 配置。')
        break
      }
      finished.value = meta.pending === 0
      if (!meta.pending || !newlyDone.length) break
    }
  } catch (e) {
    if (id === generation) error.value = message(e)
  } finally {
    if (id === generation) aiBusy.value = false
  }
}

async function submitAi() {
  if (aiBusy.value || busy.value || !aiChosen.value.length) return
  aiBusy.value = true
  error.value = ''
  const id = generation
  const selectedSet = new Set(aiChosen.value)
  const items = aiRows.value
    .filter(r => selectedSet.has(Number(r.invoice)))
    .map(r => ({
      invoice: r.invoice,
      action: r.action,
      ...(r.preview ? { preview: r.preview } : {}),
      ...(r.rule_check ? { rule_check: r.rule_check } : {}),
      target: r.target ?? null,
      entry: r.entry ?? null,
      allocations: r.allocations || [],
      expense_category: r.expense_category || '',
    }))
  try {
    const data = await write('/business/invoices/ai-apply/', { items }, aiConfirmKey)
    if (id !== generation) return
    ElMessage.success(`已处理 ${data.count} 张发票（关联单据 ${data.linked_count || 0} 张，转公司费用 ${data.expense_count || 0} 张）。`)
    opened.value = false
    emit('saved')
  } catch (e) {
    if (id === generation) error.value = message(e)
  } finally {
    if (id === generation) aiBusy.value = false
  }
}

async function submit() {
  if (busy.value || !chosen.value.length) return
  busy.value = true
  error.value = ''
  const id = generation
  const links = rows.value.filter(row => chosen.value.includes(row.invoice)).map(row => ({
    invoice: row.invoice,
    ...(row.preview ? { preview: row.preview } : {}),
    ...(row.allocations ? { allocations: row.allocations } : { [row.direction === 'output' ? 'sale' : 'purchase']: row.target }),
    ...(row.entry ? { entry: row.entry } : {}),
  }))
  try {
    const data = await write('/business/invoices/match/', { links, only_unlinked: true }, confirmationKey)
    if (id !== generation) return
    ElMessage.success(`已关联 ${data.count} 张发票。`)
    opened.value = false
    emit('saved')
  } catch (e) { if (id === generation) error.value = message(e) } finally { if (id === generation) busy.value = false }
}
</script>

<template>
  <el-dialog v-model="opened" title="自动匹配关联单据" width="min(1000px, 94vw)" :close-on-click-modal="false">
    <p>检查所有未关联单据的有效发票，供应商发票按已对账未开票的金额和备注单号匹配，客户发票按备注单号、金额、仅剩的未开完票合同匹配。请核对匹配依据，取消勾选不正确的行，再确认关联。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="busy && !rows.length" role="status">正在匹配…</p>
    <p v-else-if="!rows.length && !error" role="status">没有可以自动匹配的发票。</p>
    <template v-if="rows.length">
      <label class="match-all"><input type="checkbox" :checked="allChosen" :disabled="busy" @change="toggleAll" />全选（已选 {{ chosen.length }} / {{ rows.length }} 张）</label>
      <BusinessTable label="自动匹配结果" :data="rows" max-height="420">
        <el-table-column label="选" width="46">
          <template #default="{ row }"><input v-model="chosen" type="checkbox" :value="row.invoice" :disabled="busy" :aria-label="`选择发票 ${row.invoice_number}`" /></template>
        </el-table-column>
        <el-table-column label="发票" min-width="190">
          <template #default="{ row }">{{ row.invoice_number }}<small class="record-secondary">{{ row.direction_label }} · {{ row.invoice_date }}</small></template>
        </el-table-column>
        <el-table-column prop="partner_name" label="往来单位" min-width="150" />
        <el-table-column label="含税金额" width="120" align="right"><template #default="{ row }">{{ money(row.amount) }}</template></el-table-column>
        <el-table-column label="匹配到" min-width="180">
          <template #default="{ row }">{{ row.target_code }} · {{ row.target_name }}<small v-for="part in row.parts" :key="part" class="record-secondary">{{ part }}</small><small v-if="row.entry_title" class="record-secondary">节点 {{ row.entry_title }}</small></template>
        </el-table-column>
        <el-table-column label="匹配依据" min-width="205">
          <template #default="{ row }">
            {{ row.basis }}
            <div v-if="row.funds?.label" class="muted">流水线索（仅供核对） · {{ row.funds.label }}</div>
          </template>
        </el-table-column>
      </BusinessTable>
    </template>
    <details v-if="claimIssues.length" open class="match-rest">
      <summary>报销票据待核 · {{ claimIssues.length }} 张报销单</summary>
      <p class="muted">同一张报销单的原票须全部核对通过。补齐进项台账后重新打开即可复核，无需重新报销。</p>
      <div class="review-list">
        <article v-for="issue in claimIssues" :key="issue.claim">
          <strong>{{ issue.claim }}</strong> · 共 {{ issue.count }} 张票 · {{ issue.reason }}
          <p v-if="issue.missing?.length">缺少 {{ issue.missing.length }} 张 · {{ issue.missing.join('、') }}</p>
        </article>
      </div>
    </details>
    <details v-if="claimReview.length" class="match-rest" :open="conflicts > 0">
      <summary>已核付报销 · {{ claimReview.length }} 张（只读）<strong v-if="conflicts"> · {{ conflicts }} 张还有其他入账依据，请复核</strong></summary>
      <p class="muted">已按票号、开票日期和金额逐张核对。整组沿用已有费用，撤销核付后重新核对。</p>
      <div class="review-list">
        <article v-for="group in claimGroups" :key="group.code">
          <strong>报销单 {{ group.code }} · {{ group.head.project_cost ? '项目费用' : '公司费用' }}</strong>
          · {{ group.items.length }} 张 · 核付 ¥ {{ money(group.head.claim_amount ?? group.head.amount) }}
          <p v-for="row in group.items" :key="row.invoice">
            {{ row.invoice_number }} · {{ row.invoice_date }} · {{ row.partner_name }} · ¥ {{ money(row.amount) }}
            <b v-if="row.conflict"> · 另有采购或费用记录，请核对原始凭证</b>
          </p>
        </article>
      </div>
    </details>
    <details v-if="review.length" class="match-rest">
      <summary>历史转费用复核 · {{ review.length }} 张（只读，已从待匹配中排除）</summary>
      <p v-for="r in review" :key="r.invoice">{{ r.invoice_date }} · {{ r.invoice_number }} · {{ r.partner_name }} · ¥ {{ money(r.amount) }} · {{ r.expense ? '费用记录 #' + r.expense : '旧备注标记，核实原凭证' }} {{ r.void ? ' · 发票已作废' : '' }} {{ r.also_linked ? ' · 同时有关联单据，请复核' : '' }}</p>
    </details>
    <p v-if="progress" role="status">{{ progress }}</p>
    <details v-if="unmatched.length" class="match-rest" :open="!rows.length && !aiRows.length">
      <summary>另有 {{ unmatched.length }} 张待分析或人工核对</summary>
      <div class="review-tools">
        <select v-model="category" aria-label="待核原因">
          <option value="">全部原因（{{ unmatched.length }}）</option>
          <option v-for="[label, n] of categories" :key="label" :value="label">{{ label }}（{{ n }}）</option>
        </select>
        <select v-if="purchaseGroups.length" v-model="purchaseFilter" aria-label="按待查采购单筛选">
          <option value="">待查采购单 {{ purchaseGroups.length }} 组（不限）</option>
          <option v-for="[key, group] of purchaseGroups" :key="key" :value="key">{{ group.name }}（{{ group.count }} 张）</option>
        </select>
        <select v-model="bankFilter" aria-label="银行流水线索">
          <option value="">全部流水状态</option>
          <option v-for="[label, count] in bankCounts" :key="label" :value="label">{{ label }}（{{ count }}）</option>
        </select>
        <input v-model="search" type="search" placeholder="票号、单位、账期、原单或项目" aria-label="搜索待核发票" />
        <span>显示 {{ visible.length }} 张</span>
        <el-button :disabled="busy || aiBusy" @click="exportReview">导出全部待核清单（Excel）</el-button>
      </div>
      <p class="muted">同户名、同方向、同额仅供查找原件。流水剩余金额不代表应付款，单票上限不可累加。筛选只影响显示。导出按当前台账重新核对全部规则未匹配票，不含未确认的 AI 建议。</p>
      <div class="review-list">
        <article v-for="row in visible" :key="row.invoice">
          <strong>{{ row.category || '待核对' }} · {{ row.invoice_number }}</strong> · {{ row.partner_name }} · ¥ {{ money(row.amount) }}
          <p>{{ row.direction_label }} {{ row.invoice_date }}<template v-if="row.available != null"> · 候选 {{ row.orders }} 份 · 单票上限 ¥ {{ money(row.available) }} · 差额 ¥ {{ money(row.gap) }}</template></p>
          <p v-if="row.billing_month">采购账期 {{ row.billing_month }}<template v-if="row.statement"> · 对账单 #{{ row.statement }}</template></p>
          <p v-for="code in row.missing_pos" :key="code">票面采购单 <strong>{{ code }}</strong> · {{ row.po_status?.[code] }}</p>
          <p v-if="row.funds?.label">
            流水线索 · {{ row.funds.label }}
            <router-link v-if="row.funds.bank" :to="{ path: '/finance', query: { section: 'bank', project: 'all', resource: 'bank-records', focus: row.funds.bank } }" target="_blank" rel="noopener">查看流水 #{{ row.funds.bank }}</router-link>
          </p>
          <details v-if="row.funds?.distributions?.length" class="funds-parts">
            <summary>查看 {{ row.funds.distributions.length }} 笔收付款分配 · 合计 ¥ {{ money(row.funds.applied) }}</summary>
            <p v-for="part in row.funds.distributions" :key="part.match">
              {{ part.date }} · {{ part.order || '无原单号' }} · 项目 {{ part.project }} · 收付款 #{{ part.payment }} · 本笔核销 ¥ {{ money(part.amount) }}
              <strong v-if="part.has_invoice"> · 原款项已有发票</strong>
            </p>
            <p class="muted">这里只列有效收付款分配。请先核实原票，不要按剩余金额补付款。</p>
          </details>
          <p v-if="row.funds?.payment">收付款 #{{ row.funds.payment }} 或对应流水中有票号线索，请核对归属。</p>
          <p v-if="row.reason">{{ row.reason }}</p>
          <p v-if="row.action_hint && row.action_hint !== row.reason">{{ row.action_hint }}</p>
        </article>
      </div>
    </details>
    <div v-if="aiRows.length" class="match-rest">
      <h4>归属、跨单分摊与转费用建议（已选 {{ aiChosen.length }} / {{ aiRows.length }} 张）</h4>
      <BusinessTable label="AI 发票归属建议" :data="aiRows" max-height="320">
        <el-table-column label="选" width="46">
          <template #default="{ row }"><input v-model="aiChosen" type="checkbox" :value="row.invoice" :disabled="aiBusy || busy" :aria-label="`勾选 AI 发票建议 ${row.invoice_number}`" /></template>
        </el-table-column>
        <el-table-column label="发票" min-width="180">
          <template #default="{ row }">{{ row.invoice_number }}<small class="record-secondary">{{ row.direction_label }} · {{ row.invoice_date }}</small></template>
        </el-table-column>
        <el-table-column prop="partner_name" label="往来单位" min-width="150" />
        <el-table-column label="含税金额" width="115" align="right"><template #default="{ row }">{{ money(row.amount) }}</template></el-table-column>
        <el-table-column label="建议处理" min-width="185">
          <template #default="{ row }">{{ row.target_code }} · {{ row.target_name }}
            <small v-for="part in row.parts" :key="part" class="record-secondary">{{ part }}</small>
          </template>
        </el-table-column>
        <el-table-column label="来源" width="94"><template #default="{ row }">{{ sourceName(row) }}</template></el-table-column>
        <el-table-column label="判断依据" min-width="205">
          <template #default="{ row }">
            {{ row.basis }}
            <div v-if="row.funds?.label" class="muted">流水线索（仅供核对） · {{ row.funds.label }}</div>
          </template>
        </el-table-column>
      </BusinessTable>
    </div>
    <template #footer>
      <el-button :disabled="busy || aiBusy" @click="opened = false">关闭</el-button>
      <el-button v-if="!finished && unmatched.some(r => !completed.has(r.invoice))" type="warning" plain :loading="aiBusy" :disabled="busy" @click="runAiMatch">{{ progress ? '继续分析未完成项' : 'AI 智能归属 / 拆单 / 转费用' }}</el-button>
      <el-button v-if="aiRows.length" type="success" :loading="aiBusy" :disabled="busy || !aiChosen.length" @click="submitAi">确认处理 {{ aiChosen.length }} 张</el-button>
      <el-button type="primary" :loading="busy" :disabled="aiBusy || !chosen.length" @click="submit">关联所选 {{ chosen.length }} 张</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.match-all { display: inline-flex; align-items: center; gap: 6px; margin-bottom: 8px; }
.match-rest { margin-top: 12px; }
.match-rest p { margin: 4px 0; }
.review-tools { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin: 10px 0; }
.review-tools input, .review-tools select { width: min(100%, 190px); }
.review-list { max-height: 34vh; overflow: auto; }
.review-list article { padding: 10px 0; border-top: 1px solid var(--brand-line); overflow-wrap: anywhere; }
.review-list strong { color: var(--el-color-primary); }
.funds-parts { margin-block: 8px; padding: 8px 12px; background: var(--el-fill-color-light); border-radius: 6px; }
.funds-parts summary { cursor: pointer; font-weight: 600; }
.funds-parts[open] summary { margin-bottom: 6px; }
</style>
