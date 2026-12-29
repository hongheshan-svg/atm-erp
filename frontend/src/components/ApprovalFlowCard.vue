<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { read } from '../api'
import type { Row } from '../types'
import { dateTimeText } from '../utils/datetime'

type Actor = { name: string; username: string; roles: string[] }

const props = defineProps<{
  resource?: string
  progress?: Row | null
  revision?: unknown
  compact?: boolean
}>()

const marks: Record<string, string> = { done: '✓', now: '●', todo: '○', no: '✕' }
const states: Record<string, string> = { done: '已完成', now: '等待办理', todo: '未到节点', no: '未通过' }

const fetched = ref<Row | null>(null)
const loading = ref(false)
let generation = 0

async function load() {
  if (props.progress) {
    fetched.value = null
    return
  }
  const target = (props.resource || '').trim()
  if (!target) {
    fetched.value = null
    return
  }
  const current = ++generation
  loading.value = true
  try {
    const res = await read('/business/approval-progress/', { resource: target })
    if (current === generation) fetched.value = res?.has_flow ? res : null
  } catch {
    if (current === generation) fetched.value = null
  } finally {
    if (current === generation) loading.value = false
  }
}

watch(() => [props.resource, props.revision, Boolean(props.progress)], () => { void load() }, { immediate: true })
onBeforeUnmount(() => { generation++ })

const data = computed<Row | null>(() => props.progress || fetched.value)
const steps = computed<Row[]>(() => (Array.isArray(data.value?.steps) ? (data.value?.steps as Row[]) : []))

function actorsOf(step: Row): Actor[] {
  return Array.isArray(step.actors) ? (step.actors as Actor[]) : []
}

function extraCount(step: Row): number {
  const total = Number(step.actor_total || 0)
  const list = actorsOf(step)
  return total > list.length ? total - list.length : 0
}

const summary = computed(() => {
  const nowStep = steps.value.find(s => s.state === 'now')
  if (!nowStep) {
    const failed = steps.value.find(s => s.state === 'no')
    return failed ? `在「${failed.label}」未通过` : '审批已完成'
  }
  const detail = String(nowStep.who_detail || nowStep.who || '').trim()
  return detail ? `当前节点：${nowStep.label} · 等 ${detail}` : `当前节点：${nowStep.label} · 待办理`
})
</script>

<template>
  <section v-if="steps.length" class="approval-flow" :class="{ compact }" aria-label="审批流程节点">
    <header class="af-head">
      <strong>审批流程</strong>
      <span v-if="data?.waiting_on_me" class="af-mine-tag">待我处理</span>
      <span class="af-summary">{{ summary }}</span>
    </header>
    <ol class="af-steps">
      <li v-for="step in steps" :key="`${step.label}-${step.state}`" class="af-step" :class="step.state">
        <div class="af-step-head">
          <span class="mark" aria-hidden="true">{{ marks[step.state] }}</span>
          <strong>{{ step.label }}</strong>
          <span v-if="step.state === 'now'" class="af-now-pill">当前</span>
        </div>
        <div class="af-step-body">
          <template v-if="actorsOf(step).length">
            <div v-for="actor in actorsOf(step)" :key="`${actor.username}-${actor.name}`" class="af-actor">
              <span class="af-actor-name">{{ step.state === 'now' ? `等 ${actor.name}` : actor.name }}</span>
              <code v-if="actor.username" class="af-username">@{{ actor.username }}</code>
              <span v-for="roleName in actor.roles" :key="roleName" class="af-role">{{ roleName }}</span>
            </div>
            <small v-if="extraCount(step) > 0" class="af-extra">等共 {{ step.actor_total }} 人可办</small>
          </template>
          <small v-else class="af-fallback">
            {{
              step.state === 'now'
                ? (step.who_detail || step.who ? `等 ${step.who_detail || step.who}` : '待办理')
                : step.state === 'todo'
                  ? (step.role_hint ? `待 ${step.role_hint} 办理` : '还没到')
                  : (step.who_detail || step.who || states[step.state])
            }}
          </small>
          <small v-if="step.at" class="af-time">{{ dateTimeText(step.at) }}</small>
          <small v-if="step.note" class="af-note">{{ step.note }}</small>
        </div>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.approval-flow {
  margin: 10px 0 12px;
  padding: 10px 12px;
  border: 1px solid var(--line-2);
  border-radius: var(--r-field);
  background: var(--subtle);
}
.approval-flow.compact { margin: 8px 0; padding: 8px 10px; }
.af-head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; margin-bottom: 8px; font-size: 12px; }
.af-head strong { font-size: 13px; color: var(--ink); }
.af-mine-tag { padding: 1px 7px; border-radius: 999px; background: var(--warn-wash); color: var(--warn); font-size: 11px; font-weight: 600; }
.af-summary { color: var(--ink-3); }

.af-steps { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 8px; margin: 0; padding: 0; list-style: none; }
.af-step { display: grid; align-content: start; gap: 5px; padding: 8px 10px; border: 1px solid var(--line-2); border-radius: var(--r-ctl); background: var(--panel); color: var(--ink-4); font-size: 12px; }
.af-step.done { border-color: var(--ok-line); }
.af-step.now { background: var(--warn-wash); border-color: var(--warn-line); color: var(--warn); }
.af-step.no { background: var(--risk-wash); border-color: var(--risk-line); color: var(--risk); }

.af-step-head { display: flex; align-items: center; gap: 5px; font-size: 12px; color: var(--ink); }
.af-step.now .af-step-head { color: var(--warn); }
.af-step.no .af-step-head { color: var(--risk); }
.af-step.done .mark { color: var(--ok); font-weight: 700; }
.af-step.now .mark { color: var(--warn); }
.af-step.no .mark { color: var(--risk); font-weight: 700; }
.af-now-pill { margin-left: auto; padding: 0 6px; border-radius: 999px; background: var(--panel); color: var(--warn); font-size: 11px; font-weight: 600; }

.af-step-body { display: grid; gap: 4px; }
.af-actor { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; line-height: 1.4; }
.af-actor-name { font-weight: 500; color: var(--ink-2); }
.af-step.now .af-actor-name { color: var(--warn); font-weight: 600; }
.af-username { padding: 0 4px; border-radius: 4px; background: var(--code-bg); color: var(--ink-4); font-size: 11px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.af-role { padding: 0 6px; border-radius: 999px; background: var(--brand-wash); color: var(--brand-ink); font-size: 11px; white-space: nowrap; }
.af-time, .af-extra, .af-fallback { color: var(--ink-4); font-size: 11px; }
.af-note { color: var(--risk); font-size: 12px; overflow-wrap: anywhere; }
@media (max-width: 600px) { .af-steps { grid-template-columns: 1fr; } }
</style>
