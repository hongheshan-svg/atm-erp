<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { read, write } from '../api'
import { can } from '../session'
import type { Row } from '../types'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'

const props = defineProps<{
  resource: 'bank-records' | 'acceptance-bills'
  projectId?: number
  revision: number
}>()
const emit = defineEmits<{ changed: [] }>()

interface AutoPreview {
  ready_count: number
  doubt_count: number
  manual_count: number
  ready: Row[]
  doubt: Row[]
}

const preview = ref<AutoPreview>({ ready_count: 0, doubt_count: 0, manual_count: 0, ready: [], doubt: [] })
const busy = ref(false)
const expanded = ref(false)
const error = ref('')
const resultNote = ref('')
let requestSeq = 0

const allowed = computed(() => can(['admin', 'finance']))
const noun = computed(() => (props.resource === 'bank-records' ? '流水' : '票据'))
const unit = computed(() => (props.resource === 'bank-records' ? '笔' : '张'))
const undoHint = computed(() => (
  props.resource === 'bank-records'
    ? '入账后有误可随时在对应行点击「撤销银行匹配」或「撤销内部互转」撤回。'
    : '核销后有误可随时在对应行点击「撤销票据核销」撤回。'
))
const visible = computed(() => allowed.value && (
  preview.value.ready_count > 0 || preview.value.doubt_count > 0 || Boolean(resultNote.value) || Boolean(error.value)
))

async function loadPreview() {
  if (!allowed.value) {
    preview.value = { ready_count: 0, doubt_count: 0, manual_count: 0, ready: [], doubt: [] }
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
        ready: Array.isArray(data.ready) ? data.ready : [],
        doubt: Array.isArray(data.doubt) ? data.doubt : [],
      }
    }
  } catch {
    if (seq === requestSeq) {
      preview.value = { ready_count: 0, doubt_count: 0, manual_count: 0, ready: [], doubt: [] }
    }
  }
}

watch([() => props.resource, () => props.projectId, () => props.revision, allowed], () => {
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
</script>

<template>
  <section v-if="visible" class="auto-match-bar" :aria-label="`${noun}自动匹配`">
    <div class="auto-match-head">
      <div class="auto-match-text">
        <template v-if="preview.ready_count > 0">
          <span>
            已识别 <strong>{{ preview.ready_count }}</strong> {{ unit }}确定{{ noun }}可直接自动匹配
            <span v-if="preview.doubt_count > 0" class="muted">（另有 {{ preview.doubt_count }} {{ unit }}存在疑点需人工核对）</span>
            <span v-if="preview.manual_count > 0" class="muted">· 已跳过 {{ preview.manual_count }} {{ unit }}人工撤销记录</span>
          </span>
        </template>
        <template v-else-if="preview.doubt_count > 0">
          <span>
            当前有 <strong>{{ preview.doubt_count }}</strong> {{ unit }}{{ noun }}存在匹配疑点（如账号差异或多重组合），已保留给人工核对。
          </span>
        </template>
        <template v-else>
          <span>当前没有待自动匹配的确定{{ noun }}。</span>
        </template>
      </div>
      <div class="auto-match-actions">
        <el-button
          v-if="preview.ready_count > 0 || preview.doubt_count > 0"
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
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <el-alert v-if="resultNote" :title="resultNote" type="success" :closable="true" role="status" @close="resultNote = ''" />

    <div v-if="expanded && (preview.ready.length || preview.doubt.length)" class="auto-match-details">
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
      <div v-if="preview.doubt.length" class="auto-match-group">
        <div class="auto-match-group-title">
          <el-tag type="warning" size="small">存在疑点，留给人工确认（{{ preview.doubt_count }}）</el-tag>
        </div>
        <ul>
          <li v-for="item in preview.doubt" :key="`doubt-${item.id}`">
            <span class="auto-match-meta">{{ item.date }} · {{ item.counterparty || '无户名' }} · ¥{{ money(item.amount) }}</span>
            <span class="auto-match-label">{{ item.label }}</span>
            <span class="auto-match-doubt">（{{ item.reason }}）</span>
          </li>
        </ul>
      </div>
    </div>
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
}
</style>
