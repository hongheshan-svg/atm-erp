<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { read, write } from '../api'
import { can, user } from '../session'
import type { Row } from '../types'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'

const props = defineProps<{
  resource: 'bank-records' | 'acceptance-bills'
  projectId?: number
  revision: number
}>()
const emit = defineEmits<{ changed: [] }>()

interface AIStatus {
  ready: boolean
  name: string
}

interface AutoPreview {
  ready_count: number
  doubt_count: number
  manual_count: number
  pending_reconciliation_count: number
  combo_ready_count: number
  combo_doubt_count: number
  unmatched_count: number
  has_more?: boolean
  ai: AIStatus
  ready: Row[]
  doubt: Row[]
  pending_reconciliation: Row[]
  combo_ready: Row[]
  combo_doubt: Row[]
}

interface AISuggestion {
  key: string
  source_kind: 'bank' | 'bill'
  source_id: number
  date: string
  counterparty: string
  amount: string
  remaining: string
  direction: 'in' | 'out'
  action: string
  target?: number | null
  kind?: string
  amount_to_apply?: string
  items: Row[]
  confidence: 'high' | 'medium' | 'low'
  match_type: string
  label: string
  reason: string
  warnings: string[]
  is_partial: boolean
  executable: boolean
  guidance_link: string
  default_checked: boolean
}

const emptyPreview = (): AutoPreview => ({
  ready_count: 0,
  doubt_count: 0,
  manual_count: 0,
  pending_reconciliation_count: 0,
  combo_ready_count: 0,
  combo_doubt_count: 0,
  unmatched_count: 0,
  ai: { ready: false, name: '' },
  ready: [],
  doubt: [],
  pending_reconciliation: [],
  combo_ready: [],
  combo_doubt: [],
})

const preview = ref<AutoPreview>(emptyPreview())
const busy = ref(false)
const comboBusy = ref(false)
const aiBusy = ref(false)
const aiApplyBusy = ref(false)
const expanded = ref(false)
const error = ref('')
const resultNote = ref('')
const aiMessage = ref('')
const aiSuggestions = ref<AISuggestion[]>([])
const aiSelected = ref<string[]>([])
const nextBatch = ref('')
const aiAnalyzed = ref(0)
const heldForReview = ref(0)
const stopAfterBatch = ref(false)
let analysisSeq = 0
const triageOpen = ref(false)
const triageBusy = ref(false)
const triageApplyBusy = ref(false)
const triageData = ref<Row | null>(null)
const triageSelected = ref<string[]>([])
let requestSeq = 0

const allowed = computed(() => can(['admin', 'finance']))
const noun = computed(() => (props.resource === 'bank-records' ? '流水' : '票据'))
const unit = computed(() => (props.resource === 'bank-records' ? '笔' : '张'))
const aiScope = computed(() => (props.resource === 'bank-records' ? 'bank' : 'bills'))
const undoHint = computed(() => (
  props.resource === 'bank-records'
    ? '入账后有误可随时在对应行点击「撤销银行匹配」或「撤销内部互转」撤回。'
    : '核销后有误可随时在对应行点击「撤销票据核销」撤回。'
))
const hasRuleDetails = computed(() => (
  preview.value.ready_count > 0
  || preview.value.doubt_count > 0
  || preview.value.combo_ready_count > 0
  || preview.value.combo_doubt_count > 0
  || preview.value.pending_reconciliation_count > 0
))
const visible = computed(() => allowed.value && (
  hasRuleDetails.value
  || preview.value.unmatched_count > 0
  || preview.value.has_more
  || aiSuggestions.value.length > 0
  || Boolean(aiMessage.value)
  || Boolean(resultNote.value)
  || Boolean(error.value)
))
const executableAiSuggestions = computed(() => aiSuggestions.value.filter(item => item.executable))
const selectedAiItems = computed(() => {
  const chosen = new Set(aiSelected.value)
  return executableAiSuggestions.value.filter(item => chosen.has(item.key))
})

function confidenceLabel(level: string): string {
  if (level === 'high') return '高置信'
  if (level === 'medium') return '中置信'
  return '低置信'
}

function confidenceType(level: string): 'success' | 'warning' | 'info' {
  if (level === 'high') return 'success'
  if (level === 'medium') return 'warning'
  return 'info'
}

async function loadPreview() {
  if (!allowed.value) {
    preview.value = emptyPreview()
    return
  }
  const seq = ++requestSeq
  try {
    const data = await read(`/business/${props.resource}/auto-apply/`, {
      ...(props.projectId ? { project: props.projectId } : {}),
    })
    if (seq === requestSeq) {
      preview.value = {
        ready_count: Number(data.ready_count || 0),
        doubt_count: Number(data.doubt_count || 0),
        manual_count: Number(data.manual_count || 0),
        pending_reconciliation_count: Number(data.pending_reconciliation_count || 0),
        combo_ready_count: Number(data.combo_ready_count || 0),
        combo_doubt_count: Number(data.combo_doubt_count || 0),
        unmatched_count: Number(data.unmatched_count || 0),
        has_more: Boolean(data.has_more),
        ai: {
          ready: Boolean(data.ai?.ready),
          name: String(data.ai?.name || ''),
        },
        ready: Array.isArray(data.ready) ? data.ready : [],
        doubt: Array.isArray(data.doubt) ? data.doubt : [],
        pending_reconciliation: Array.isArray(data.pending_reconciliation) ? data.pending_reconciliation : [],
        combo_ready: Array.isArray(data.combo_ready) ? data.combo_ready : [],
        combo_doubt: Array.isArray(data.combo_doubt) ? data.combo_doubt : [],
      }
    }
  } catch {
    if (seq === requestSeq) {
      preview.value = emptyPreview()
    }
  }
}

watch([() => props.resource, () => props.projectId, () => user.value?.id, allowed], () => {
  analysisSeq++
  requestSeq++
  aiBusy.value = false
  aiMessage.value = nextBatch.value = resultNote.value = error.value = ''
  aiSuggestions.value = []
  aiSelected.value = []
  triageData.value = null
  triageSelected.value = []
  preview.value = emptyPreview()
})

watch([() => props.resource, () => props.projectId, () => props.revision, () => user.value?.id, allowed], () => {
  void loadPreview()
}, { immediate: true })

async function runAutoMatch() {
  if (busy.value || !preview.value.ready_count) return
  busy.value = true
  error.value = ''
  resultNote.value = ''
  try {
    const data = await write(
      `/business/${props.resource}/auto-apply/`,
      props.projectId ? { project: props.projectId } : {},
      requestKey(),
    )
    const parts = [`已自动匹配 ${data.count} ${unit.value}${noun.value}`]
    if (data.skipped?.length) parts.push(`${data.skipped.length} ${unit.value}存在疑点已留给人工核对`)
    if (data.failed?.length) parts.push(`${data.failed.length} ${unit.value}未入账：${data.failed.map((item: Row) => item.reason).join('；')}`)
    resultNote.value = `${parts.join('；')}。${undoHint.value}`
    expanded.value = false
    emit('changed')
    await loadPreview()
  } catch (e) {
    error.value = message(e)
  } finally {
    busy.value = false
  }
}

async function runComboMatch() {
  if (comboBusy.value || !preview.value.combo_ready_count) return
  comboBusy.value = true
  error.value = ''
  resultNote.value = ''
  try {
    const data = await write(
      '/business/smart-reconcile/apply-combos/',
      props.projectId ? { project: props.projectId } : {},
      requestKey(),
    )
    const parts = [`已完成 ${data.count} 组银行流水与承兑汇票联合结算核销`]
    if (data.failed?.length) parts.push(`${data.failed.length} 组未核销：${data.failed.map((item: Row) => item.reason).join('；')}`)
    resultNote.value = `${parts.join('；')}。如有误可在对应流水与票据行分别撤销。`
    expanded.value = false
    emit('changed')
    await loadPreview()
  } catch (e) {
    error.value = message(e)
  } finally {
    comboBusy.value = false
  }
}

async function runAiAnalyze(resume = false, batches = 1) {
  if (aiBusy.value || aiApplyBusy.value || !allowed.value || (resume && !nextBatch.value)) return
  const seq = ++analysisSeq
  aiBusy.value = true
  stopAfterBatch.value = false
  error.value = ''
  try {
    for (let index = 0; index < batches; index++) {
      const cursor = resume || index ? nextBatch.value : ''
      const data = await write(
        '/business/smart-reconcile/ai-analyze/',
        {
          scope: aiScope.value,
          ...(props.projectId ? { project: props.projectId } : {}),
          ...(cursor ? { cursor } : {}),
        },
        requestKey(),
      )
      if (seq !== analysisSeq || !allowed.value) return
      if (!cursor) {
        aiSuggestions.value = []
        aiSelected.value = []
        aiAnalyzed.value = heldForReview.value = 0
      }
      const seen = new Set(aiSuggestions.value.map(item => item.key))
      const list = Array.isArray(data.suggestions) ? (data.suggestions as AISuggestion[]).filter(item => !seen.has(item.key)) : []
      aiSuggestions.value.push(...list)
      aiSelected.value.push(...list.filter(item => item.executable && item.default_checked).map(item => item.key))
      nextBatch.value = String(data.next_cursor || '')
      aiAnalyzed.value += Number(data.analyzed_count || 0)
      heldForReview.value += Number(data.registered_review || 0)
      aiMessage.value = cursor && data.ai_ready !== false
        ? `已分析 ${aiAnalyzed.value} 条，当前有 ${aiSuggestions.value.length} 条建议。`
        : String(data.message || '')
      if (!nextBatch.value || stopAfterBatch.value) break
    }
  } catch (e) {
    if (seq === analysisSeq) error.value = message(e)
  } finally {
    if (seq === analysisSeq) aiBusy.value = false
  }
}

function toggleAiItem(key: string) {
  if (aiSelected.value.includes(key)) {
    aiSelected.value = aiSelected.value.filter(item => item !== key)
  } else {
    aiSelected.value = [...aiSelected.value, key]
  }
}

function selectAllAi() {
  aiSelected.value = executableAiSuggestions.value.map(item => item.key)
}

function clearAiSelection() {
  aiSelected.value = []
}

async function applySelectedAi() {
  if (aiApplyBusy.value || aiBusy.value || !allowed.value || !selectedAiItems.value.length || selectedAiItems.value.length > 50) return
  const seq = analysisSeq
  aiApplyBusy.value = true
  error.value = ''
  resultNote.value = ''
  try {
    const payload = {
      items: selectedAiItems.value.map(item => ({
        source_kind: item.source_kind,
        source_id: item.source_id,
        remaining: item.remaining,
        action: item.action,
        target: item.target,
        kind: item.kind,
        amount_to_apply: item.amount_to_apply,
        items: item.items,
        reason: `${item.match_type}：${item.reason}`,
      })),
    }
    const data = await write('/business/smart-reconcile/apply-ai/', payload, requestKey())
    if (seq !== analysisSeq || !allowed.value) return
    const doneIds = new Set(
      ((data.done || []) as Row[]).map(row => `${row.source_kind}:${row.source_id}`),
    )
    aiSuggestions.value = aiSuggestions.value.filter(
      item => !doneIds.has(`${item.source_kind}:${item.source_id}`),
    )
    aiSelected.value = aiSelected.value.filter(key => aiSuggestions.value.some(item => item.key === key))
    const parts = [`已确认并入账 ${data.count} 条 AI 对账建议`]
    if (data.failed?.length) {
      parts.push(`${data.failed.length} 条未入账：${data.failed.map((item: Row) => item.reason).join('；')}`)
    }
    resultNote.value = `${parts.join('；')}。已确认的代付/简称户名将自动沉淀学习，后续免 AI 即可识别；${undoHint.value}`
    emit('changed')
    await loadPreview()
  } catch (e) {
    if (seq === analysisSeq) error.value = message(e)
  } finally {
    aiApplyBusy.value = false
  }
}

const triageClusters = computed<Row[]>(() => (Array.isArray(triageData.value?.clusters) ? triageData.value!.clusters : []))
const executableTriageClusters = computed<Row[]>(() => triageClusters.value.filter(c => c.executable && c.action !== 'manual'))

async function loadTriage(useAi = false) {
  if (triageBusy.value) return
  triageOpen.value = true
  triageBusy.value = true
  error.value = ''
  try {
    const data = await write('/business/smart-reconcile/triage/', { use_ai: useAi }, requestKey())
    triageData.value = data
    triageSelected.value = ((data.clusters || []) as Row[])
      .filter(c => c.executable && c.default_checked)
      .map(c => String(c.key))
  } catch (e) {
    error.value = message(e)
  } finally {
    triageBusy.value = false
  }
}

function toggleTriageCluster(ckey: string) {
  if (triageSelected.value.includes(ckey)) {
    triageSelected.value = triageSelected.value.filter(k => k !== ckey)
  } else {
    triageSelected.value = [...triageSelected.value, ckey]
  }
}

async function applyTriage() {
  if (triageApplyBusy.value || !triageSelected.value.length) return
  const chosen = new Set(triageSelected.value)
  const items = executableTriageClusters.value
    .filter(c => chosen.has(String(c.key)))
    .map(c => ({
      action: c.action,
      category: c.category || '',
      counterparty: c.counterparty || '',
      reason: c.reason || '',
      ...(c.action === 'internal_offset' ? { pairs: c.pairs || [] } : { bank_ids: c.bank_ids || [] }),
    }))
  if (!items.length) return
  triageApplyBusy.value = true
  error.value = ''
  try {
    const res = await write('/business/smart-reconcile/triage-apply/', { items }, requestKey())
    resultNote.value = `已完成批量清淤入账 ${res.applied_rows || 0} 笔银行流水（沉淀 ${res.learned_counterparties || 0} 个户名记忆）。${undoHint.value}`
    triageOpen.value = false
    emit('changed')
    await loadPreview()
  } catch (e) {
    error.value = message(e)
  } finally {
    triageApplyBusy.value = false
  }
}
</script>

<template>
  <section v-if="visible" class="auto-match-bar" :aria-label="`${noun}自动匹配`">
    <div class="auto-match-head">
      <div class="auto-match-text">
        <template v-if="preview.ready_count > 0">
          <span>
            已识别 <strong>{{ preview.ready_count }}</strong> {{ unit }}确定{{ noun }}可直接自动匹配
            <span v-if="preview.doubt_count > 0" class="muted">（另有 {{ preview.doubt_count }} {{ unit }}存在疑点需人工核对）</span>
            <span v-if="preview.combo_ready_count > 0" class="muted">· 另有 {{ preview.combo_ready_count }} 组流水+承兑联合结算</span>
            <span v-if="preview.pending_reconciliation_count > 0" class="muted">· {{ preview.pending_reconciliation_count }} {{ unit }}待先确认付款对账单</span>
            <span v-if="preview.manual_count > 0" class="muted">· 已跳过 {{ preview.manual_count }} {{ unit }}人工撤销记录</span>
          </span>
        </template>
        <template v-else-if="preview.combo_ready_count > 0">
          <span>
            已识别 <strong>{{ preview.combo_ready_count }}</strong> 组银行流水与承兑汇票联合结算可直接核销
            <span v-if="preview.doubt_count > 0" class="muted">（另有 {{ preview.doubt_count }} {{ unit }}存在疑点）</span>
            <span v-if="preview.pending_reconciliation_count > 0" class="muted">· {{ preview.pending_reconciliation_count }} {{ unit }}待先确认付款对账单</span>
          </span>
        </template>
        <template v-else-if="preview.doubt_count > 0">
          <span>
            当前有 <strong>{{ preview.doubt_count }}</strong> {{ unit }}{{ noun }}存在匹配疑点（如账号差异或多重组合），已保留给人工核对。
          </span>
        </template>
        <template v-else-if="preview.pending_reconciliation_count > 0">
          <span>
            当前有 <strong>{{ preview.pending_reconciliation_count }}</strong> {{ unit }}应付{{ noun }}已对上采购单或草稿对账单，完成付款对账单确认后即可自动核销。
          </span>
        </template>
        <template v-else-if="preview.unmatched_count > 0">
          <span>
            当前有 <strong>{{ preview.unmatched_count }}</strong> {{ unit }}待认领{{ noun }}未命中常规规则
            <span v-if="preview.ai.ready" class="muted">，可使用 AI 智能对账识别简称、代付、摘要语义与部分收付款。</span>
            <span v-else class="muted">（管理员在「设置 → AI 识别」启用 AI 后，可辅助识别代付、简称与部分收付款）。</span>
          </span>
        </template>
        <template v-else>
          <span>当前没有待自动匹配的确定{{ noun }}。</span>
        </template>
      </div>
      <div class="auto-match-actions">
        <el-button
          v-if="hasRuleDetails"
          size="small"
          text
          @click="expanded = !expanded"
        >
          {{ expanded ? '收起明细' : '查看明细' }}
        </el-button>
        <el-button
          v-if="preview.ready_count > 0"
          size="small"
          type="primary"
          :loading="busy"
          @click="runAutoMatch"
        >
          一键自动匹配确定{{ noun }}（{{ preview.ready_count }}）
        </el-button>
        <el-button
          v-if="preview.combo_ready_count > 0"
          size="small"
          type="success"
          :loading="comboBusy"
          @click="runComboMatch"
        >
          一键核销联合结算（{{ preview.combo_ready_count }}）
        </el-button>
        <el-button
          v-if="(preview.unmatched_count > 0 || preview.has_more) && preview.ai.ready"
          size="small"
          type="warning"
          plain
          :loading="aiBusy"
          :disabled="aiApplyBusy"
          @click="runAiAnalyze()"
        >
          {{ nextBatch ? '从头重新分析' : 'AI 智能对账' }}{{ preview.has_more ? '（分批）' : '（' + preview.unmatched_count + '）' }}
        </el-button>
        <el-button
          v-if="props.resource === 'bank-records' && !props.projectId && preview.unmatched_count > 0"
          size="small"
          plain
          :loading="triageBusy"
          @click="loadTriage(false)"
        >
          批量清淤归类
        </el-button>
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <el-alert
      v-if="aiBusy"
      title="AI 正在分析未匹配记录并比对候选应收应付，通常需要 15～60 秒，请稍候…"
      type="info"
      :closable="false"
      role="status"
    />
    <el-alert v-if="resultNote" :title="resultNote" type="success" :closable="true" role="status" @close="resultNote = ''" />

    <div v-if="expanded && hasRuleDetails" class="auto-match-details">
      <div v-if="preview.ready.length" class="auto-match-group">
        <div class="auto-match-group-title">
          <el-tag type="success" size="small">确定自动匹配（{{ preview.ready_count }}）</el-tag>
          <span class="muted">{{ undoHint }}</span>
        </div>
        <ul>
          <li v-for="item in preview.ready" :key="`ready-${item.id}`">
            <span class="auto-match-meta">{{ item.date }} · {{ item.counterparty || '无户名' }} · ¥{{ money(item.amount) }}</span>
            <span class="auto-match-label">→ {{ item.label }}</span>
            <span class="muted">（{{ item.basis }}）</span>
          </li>
        </ul>
      </div>
      <div v-if="preview.combo_ready.length" class="auto-match-group">
        <div class="auto-match-group-title">
          <el-tag type="success" size="small">银行流水 + 承兑汇票联合结算（{{ preview.combo_ready_count }}）</el-tag>
          <span class="muted">同往来单位的现金转账与承兑汇票合计精确结清应收或已确认对账单</span>
        </div>
        <ul>
          <li v-for="item in preview.combo_ready" :key="String(item.key)">
            <span class="auto-match-meta">{{ item.partner_name }} · 合计 ¥{{ money(item.total) }}</span>
            <span class="auto-match-label">{{ item.label }}</span>
            <span class="muted">（{{ item.basis }}）</span>
          </li>
        </ul>
      </div>
      <div v-if="preview.pending_reconciliation.length" class="auto-match-group">
        <div class="auto-match-group-title">
          <el-tag type="info" size="small">待先确认付款对账单（{{ preview.pending_reconciliation_count }}）</el-tag>
          <span class="muted">遵循「付款先对账」，确认对账单后即可自动核销</span>
        </div>
        <ul>
          <li v-for="item in preview.pending_reconciliation" :key="`pending-${item.id}`">
            <span class="auto-match-meta">{{ item.date }} · {{ item.counterparty || '无户名' }} · ¥{{ money(item.amount) }}</span>
            <span class="auto-match-label">{{ item.label }}</span>
            <a v-if="item.guidance_link" :href="`/erp${item.guidance_link}`" class="guidance-link">前往处理</a>
          </li>
        </ul>
      </div>
      <div v-if="preview.doubt.length || preview.combo_doubt.length" class="auto-match-group">
        <div class="auto-match-group-title">
          <el-tag type="warning" size="small">存在疑点，留给人工确认（{{ preview.doubt_count + preview.combo_doubt_count }}）</el-tag>
        </div>
        <ul>
          <li v-for="item in preview.doubt" :key="`doubt-${item.id}`">
            <span class="auto-match-meta">{{ item.date }} · {{ item.counterparty || '无户名' }} · ¥{{ money(item.amount) }}</span>
            <span class="auto-match-label">{{ item.label }}</span>
            <span class="auto-match-doubt">（{{ item.reason }}）</span>
          </li>
          <li v-for="item in preview.combo_doubt" :key="`cdoubt-${item.key}`">
            <span class="auto-match-meta">{{ item.partner_name }} · 合计 ¥{{ money(item.total) }}</span>
            <span class="auto-match-label">{{ item.label }}</span>
            <span class="auto-match-doubt">（{{ item.doubt }}）</span>
          </li>
        </ul>
      </div>
    </div>

    <div v-if="aiMessage || aiSuggestions.length" class="ai-panel" aria-label="AI 智能对账建议">
      <div class="ai-panel-head">
        <div class="ai-panel-title">
          <el-tag type="warning" size="small">AI 辅助对账{{ preview.ai.name ? ` · ${preview.ai.name}` : '' }}</el-tag>
          <span>{{ aiMessage }}</span>
          <span v-if="heldForReview">另有 {{ heldForReview }} 笔已登记，需核对原收付款，未送模型。</span>
          <template v-if="nextBatch">
            <el-button v-if="!aiBusy" size="small" :disabled="aiApplyBusy" @click="runAiAnalyze(true)">继续下一批</el-button>
            <el-button v-if="!aiBusy" size="small" :disabled="aiApplyBusy" @click="runAiAnalyze(true, 5)">连续分析至多 5 批</el-button>
            <el-button v-else size="small" :disabled="stopAfterBatch" @click="stopAfterBatch = true">本批后停止</el-button>
          </template>
        </div>
        <div v-if="executableAiSuggestions.length" class="ai-panel-actions">
          <el-button size="small" text @click="selectAllAi">全选可执行项</el-button>
          <el-button size="small" text @click="clearAiSelection">清空</el-button>
          <el-button
            size="small"
            type="primary"
            :disabled="aiBusy || !selectedAiItems.length || selectedAiItems.length > 50"
            :loading="aiApplyBusy"
            @click="applySelectedAi"
          >
            批量确认勾选的 AI 建议（{{ selectedAiItems.length }}）
          </el-button>
        </div>
      </div>
      <p v-if="nextBatch" class="muted">继续分析保留已有建议和勾选。每批最多 15 条，可能产生模型费用，不会自动入账。</p>
      <p v-if="selectedAiItems.length > 50" role="alert">一次最多确认 50 笔，请分批勾选。</p>
      <p class="muted ai-safety-note">
        所有 AI 建议均已经过服务端余额、方向、项目范围与对账单状态校验；仅勾选确认后才会入账，高置信且无风险提醒项默认勾选。
      </p>
      <ul v-if="aiSuggestions.length" class="ai-suggestion-list">
        <li v-for="item in aiSuggestions" :key="item.key" class="ai-suggestion-item">
          <label class="ai-check-row">
            <input
              v-if="item.executable"
              type="checkbox"
              :checked="aiSelected.includes(item.key)"
              :aria-label="`勾选 ${item.counterparty} ${item.label}`"
              @change="toggleAiItem(item.key)"
            >
            <span class="ai-item-body">
              <span class="ai-item-top">
                <el-tag :type="confidenceType(item.confidence)" size="small">{{ confidenceLabel(item.confidence) }}</el-tag>
                <el-tag type="info" size="small">{{ item.match_type }}</el-tag>
                <span class="auto-match-meta">
                  {{ item.source_kind === 'bank' ? '[流水]' : '[票据]' }}
                  {{ item.date }} · {{ item.counterparty || '无户名' }} · 待匹配 ¥{{ money(item.remaining) }}
                </span>
                <span class="auto-match-label">→ {{ item.label }}</span>
                <a v-if="!item.executable && item.guidance_link" :href="`/erp${item.guidance_link}`" class="guidance-link">前往对账</a>
              </span>
              <template v-if="item.items?.length > 1">
                <span v-for="(part, index) in item.items" :key="index" class="ai-reason">
                  {{ index + 1 }}. {{ part.label }} · ¥{{ money(part.amount) }}
                </span>
              </template>
              <span class="muted ai-reason">依据：{{ item.reason }}</span>
              <span v-for="(warn, wIdx) in item.warnings" :key="wIdx" class="auto-match-doubt">⚠ {{ warn }}</span>
            </span>
          </label>
        </li>
      </ul>
    </div>

    <el-dialog
      v-if="triageOpen"
      v-model="triageOpen"
      title="银行流水聚类批量清淤"
      width="min(980px, 95vw)"
      append-to-body
    >
      <p class="muted ai-safety-note">
        按对手方户名与摘要将大批量无项目流水自动聚类：自动配对本方公户互转对冲、识别税费/水电/房租等公司日常运营费用及手续费/结息/备用金等非经营往来；在办客户与供应商货款单独保护，绝不误归类。
      </p>
      <div v-if="triageData" class="ai-panel-head" style="margin: 10px 0">
        <span>
          待认领共 <strong>{{ triageData.total_unmatched_count }}</strong> 笔，聚为 <strong>{{ triageClusters.length }}</strong> 组（可执行 {{ executableTriageClusters.length }} 组 / {{ triageData.ready_row_count }} 笔）
        </span>
        <div class="ai-panel-actions">
          <el-button
            v-if="triageData.ai?.ready"
            size="small"
            type="warning"
            plain
            :loading="triageBusy"
            @click="loadTriage(true)"
          >
            请 AI 研判疑难户名
          </el-button>
          <el-button size="small" text @click="triageSelected = executableTriageClusters.map(c => String(c.key))">全选可执行组</el-button>
          <el-button size="small" text @click="triageSelected = []">清空</el-button>
        </div>
      </div>
      <p v-if="triageBusy && !triageClusters.length" role="status">正在聚类分析银行流水…</p>
      <ul v-if="triageClusters.length" class="ai-suggestion-list" style="max-height: 440px; overflow-y: auto">
        <li v-for="c in triageClusters" :key="String(c.key)" class="ai-suggestion-item">
          <label class="ai-check-row">
            <input
              v-if="c.executable && c.action !== 'manual'"
              type="checkbox"
              :checked="triageSelected.includes(String(c.key))"
              @change="toggleTriageCluster(String(c.key))"
            >
            <span class="ai-item-body">
              <span class="ai-item-top">
                <el-tag :type="confidenceType(String(c.confidence || 'low'))" size="small">{{ c.action_label || c.action }}</el-tag>
                <span class="auto-match-meta">{{ c.direction_label }} · {{ c.counterparty }} · {{ c.count }} 笔 · 合计 ¥{{ money(c.total_amount) }}</span>
              </span>
              <span class="muted ai-reason">{{ c.reason }}{{ c.sample_memo ? `（摘要示例：${c.sample_memo}）` : '' }}</span>
            </span>
          </label>
        </li>
      </ul>
      <template #footer>
        <el-button :disabled="triageApplyBusy" @click="triageOpen = false">关闭</el-button>
        <el-button
          type="primary"
          :loading="triageApplyBusy"
          :disabled="!triageSelected.length"
          @click="applyTriage"
        >
          执行所选归类（{{ triageSelected.length }} 组）
        </el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.auto-match-bar {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 12px;
  padding: 10px 14px;
  border: 1px solid var(--border, #dcdfe6);
  border-radius: 10px;
  background: var(--brand-wash-2, #f5f9ff);
}
.auto-match-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  font-size: 13px;
}
.auto-match-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.auto-match-details {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding-top: 8px;
  border-top: 1px dashed var(--border, #dcdfe6);
  font-size: 12px;
}
.auto-match-group-title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.auto-match-group ul {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.auto-match-meta {
  font-weight: 500;
  margin-right: 6px;
}
.auto-match-label {
  margin-right: 4px;
}
.auto-match-doubt {
  color: #b45309;
  display: block;
}
.guidance-link {
  margin-left: 6px;
  color: var(--brand, #2563eb);
  text-decoration: underline;
}
.ai-panel {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 10px;
  border-top: 1px solid var(--border, #dcdfe6);
  font-size: 12px;
}
.ai-panel-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.ai-panel-title {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 13px;
}
.ai-panel-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.ai-safety-note {
  margin: 0;
}
.ai-suggestion-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.ai-suggestion-item {
  padding: 8px 10px;
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 8px;
  background: #fff;
}
.ai-check-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  cursor: pointer;
}
.ai-item-body {
  display: flex;
  flex-direction: column;
  gap: 4px;
  flex: 1;
}
.ai-item-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.ai-reason {
  display: block;
}
</style>
