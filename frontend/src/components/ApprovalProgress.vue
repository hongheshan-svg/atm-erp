<script setup lang="ts">
import { ref, watch } from 'vue'
import { read } from '../api'
import type { Row } from '../types'
import { dateTimeText } from '../utils/datetime'
import { money } from '../utils/money'

// 审批进度：自己提交或批过的单据走到哪一步、现在等谁。没有在办的整块不显示；读取失败不影响工作台其他内容。
const props = defineProps<{ revision: unknown }>()
const rows = ref<Row[]>([])
const marks: Record<string, string> = { done: '✓', now: '…', todo: '○', no: '✕' }
const states: Record<string, string> = { done: '已完成', now: '等待办理', todo: '还没到', no: '没有通过' }
watch(() => props.revision, async () => {
  try { rows.value = (await read('/business/approval-progress/')).results || [] } catch { rows.value = [] }
}, { immediate: true })
</script>

<template>
  <section v-if="rows.length" class="panel progress" aria-label="审批进度">
    <h2>审批进度</h2>
    <p class="muted">你提交的和你批过的，走到了哪一步。</p>
    <article v-for="row in rows" :key="row.key">
      <h3><router-link :to="row.link">{{ row.kind }} · {{ row.title }}</router-link><span v-if="row.amount">{{ money(row.amount) }} 元</span></h3>
      <ol>
        <li v-for="step in row.steps" :key="step.label" :class="step.state">
          <span class="mark" aria-hidden="true">{{ marks[step.state] }}</span>
          <strong>{{ step.label }}</strong>
          <small>{{ step.state === 'now' ? (step.who ? `等 ${step.who}` : '待办理') : step.state === 'todo' ? '还没到' : [step.who, step.at ? dateTimeText(step.at) : ''].filter(Boolean).join(' ') || states[step.state] }}</small>
          <small v-if="step.note">{{ step.note }}</small>
        </li>
      </ol>
    </article>
  </section>
</template>

<style scoped>
.progress article { padding: 10px 0; border-top: 1px solid var(--brand-line); }
.progress h3 { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 4px 12px; margin: 0 0 8px; font-size: 15px; overflow-wrap: anywhere; }
.progress ol { display: flex; flex-wrap: wrap; gap: 8px 20px; margin: 0; padding: 0; list-style: none; }
.progress li { display: grid; grid-template-columns: 18px auto; column-gap: 4px; min-width: 120px; color: #64748b; }
.progress li small { grid-column: 2; overflow-wrap: anywhere; }
.progress li.done .mark { color: #15803d; }
.progress li.now { color: #a85d00; }
.progress li.no { color: #b42318; }
@media (max-width: 600px) { .progress ol { display: grid; } }
</style>
