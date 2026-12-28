<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { read } from '../api'
import type { Row } from '../types'
import { dateTimeText } from '../utils/datetime'
import { money } from '../utils/money'

// 审批进度：流程上每个节点的人都看得到走到哪一步、现在等谁（含姓名、用户名与角色）。没有在办的整块不显示；读取失败不影响工作台其他内容。
const props = defineProps<{ revision: unknown }>()
const rows = ref<Row[]>([])
const filter = ref<'all' | 'mine' | 'other'>('all')
const marks: Record<string, string> = { done: '✓', now: '●', todo: '○', no: '✕' }
const states: Record<string, string> = { done: '已完成', now: '等待办理', todo: '未到节点', no: '未通过' }

watch(() => props.revision, async () => {
  try { rows.value = (await read('/business/approval-progress/')).results || [] } catch { rows.value = [] }
}, { immediate: true })

const waitingOnMeCount = computed(() => rows.value.filter(row => row.waiting_on_me).length)
const shownRows = computed(() => {
  if (filter.value === 'mine') return rows.value.filter(row => row.waiting_on_me)
  if (filter.value === 'other') return rows.value.filter(row => !row.waiting_on_me)
  return rows.value
})

type Actor = { name: string; username: string; roles: string[] }

function actorsOf(step: Row): Actor[] {
  return Array.isArray(step.actors) ? (step.actors as Actor[]) : []
}

function extraCount(step: Row): number {
  const total = Number(step.actor_total || 0)
  const list = actorsOf(step)
  return total > list.length ? total - list.length : 0
}

function currentSummary(row: Row): string {
  const step = ((row.steps || []) as Row[]).find(s => s.state === 'now')
  if (!step) {
    const failed = ((row.steps || []) as Row[]).find(s => s.state === 'no')
    return failed ? `在「${failed.label}」未通过` : '流程已完成'
  }
  const detail = String(step.who_detail || step.who || '').trim()
  return detail ? `当前节点：${step.label} · 等 ${detail}` : `当前节点：${step.label} · 待办理`
}
</script>

<template>
  <section v-if="rows.length" class="panel progress" aria-label="审批进度">
    <header class="ap-head">
      <div>
        <h2>审批进度 <span class="record-count">{{ rows.length }}</span></h2>
        <p class="muted">流程各节点的人员均可查看当前进度、当前办理人用户名及角色。</p>
      </div>
      <div v-if="waitingOnMeCount > 0 && waitingOnMeCount < rows.length" class="ap-tabs" role="group" aria-label="筛选审批进度">
        <button type="button" :aria-pressed="filter === 'all'" @click="filter = 'all'">全部（{{ rows.length }}）</button>
        <button type="button" :aria-pressed="filter === 'mine'" @click="filter = 'mine'">待我处理（{{ waitingOnMeCount }}）</button>
        <button type="button" :aria-pressed="filter === 'other'" @click="filter = 'other'">跟进中（{{ rows.length - waitingOnMeCount }}）</button>
      </div>
    </header>

    <article v-for="row in shownRows" :key="row.key" class="ap-card" :class="{ 'is-mine': row.waiting_on_me }">
      <div class="ap-card-top">
        <h3>
          <span class="ap-kind">{{ row.kind }}</span>
          <router-link :to="row.link">{{ row.title }}</router-link>
          <span v-if="row.waiting_on_me" class="ap-mine-tag">待我处理</span>
        </h3>
        <strong v-if="row.amount" class="ap-amount">{{ money(row.amount) }} 元</strong>
      </div>
      <p class="ap-current">{{ currentSummary(row) }}</p>
      <ol class="ap-steps">
        <li v-for="step in row.steps" :key="step.label" class="ap-step" :class="step.state">
          <div class="ap-step-head">
            <span class="mark" aria-hidden="true">{{ marks[step.state] }}</span>
            <strong>{{ step.label }}</strong>
            <span v-if="step.state === 'now'" class="ap-now-pill">当前</span>
          </div>
          <div class="ap-step-body">
            <template v-if="actorsOf(step).length">
              <div v-for="actor in actorsOf(step)" :key="`${actor.username}-${actor.name}`" class="ap-actor">
                <span class="ap-actor-name">{{ step.state === 'now' ? `等 ${actor.name}` : actor.name }}</span>
                <code v-if="actor.username" class="ap-username">@{{ actor.username }}</code>
                <span v-for="roleName in actor.roles" :key="roleName" class="ap-role">{{ roleName }}</span>
              </div>
              <small v-if="extraCount(step) > 0" class="ap-extra">等共 {{ step.actor_total }} 人可办</small>
            </template>
            <small v-else class="ap-fallback">
              {{
                step.state === 'now'
                  ? (step.who_detail || step.who ? `等 ${step.who_detail || step.who}` : '待办理')
                  : step.state === 'todo'
                    ? (step.role_hint ? `待 ${step.role_hint} 办理` : '还没到')
                    : (step.who_detail || step.who || states[step.state])
              }}
            </small>
            <small v-if="step.at" class="ap-time">{{ dateTimeText(step.at) }}</small>
            <small v-if="step.note" class="ap-note">{{ step.note }}</small>
          </div>
        </li>
      </ol>
    </article>
  </section>
</template>

<style scoped>
.ap-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 10px 16px; margin-bottom: 10px; }
.ap-head h2 { margin: 0 0 4px; display: flex; align-items: center; gap: 8px; }
.ap-head p { margin: 0; font-size: 13px; }
.ap-tabs { display: inline-flex; gap: 4px; padding: 3px; border-radius: var(--r-field); background: var(--line-2); }
.ap-tabs button { border: 0; border-radius: var(--r-ctl); padding: 4px 10px; background: transparent; color: var(--ink-3); font-size: 12px; cursor: pointer; }
.ap-tabs button[aria-pressed='true'] { background: var(--panel); color: var(--brand-ink); font-weight: 600; box-shadow: var(--shadow-card); }

.ap-card { padding: 12px 14px; border: 1px solid var(--line-2); border-radius: var(--r-field); margin-top: 10px; background: var(--panel); }
.ap-card.is-mine { border-color: var(--warn-line); background: var(--subtle-2); }
.ap-card-top { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 6px 12px; }
.ap-card h3 { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; margin: 0; font-size: 14px; overflow-wrap: anywhere; }
.ap-kind { padding: 1px 7px; border-radius: var(--r-xs); background: var(--brand-wash); color: var(--brand-ink); font-size: 12px; font-weight: 600; }
.ap-mine-tag { padding: 1px 7px; border-radius: 999px; background: var(--warn-wash); color: var(--warn); font-size: 11px; font-weight: 600; }
.ap-amount { font-size: 14px; color: var(--amount); font-variant-numeric: tabular-nums; white-space: nowrap; }
.ap-current { margin: 6px 0 10px; font-size: 12px; color: var(--ink-3); }

.ap-steps { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 8px; margin: 0; padding: 0; list-style: none; }
.ap-step { display: grid; align-content: start; gap: 5px; padding: 8px 10px; border: 1px solid var(--line-2); border-radius: var(--r-ctl); background: var(--subtle); color: var(--ink-4); font-size: 12px; }
.ap-step.done { background: var(--panel); border-color: var(--ok-line); }
.ap-step.now { background: var(--warn-wash); border-color: var(--warn-line); color: var(--warn); }
.ap-step.no { background: var(--risk-wash); border-color: var(--risk-line); color: var(--risk); }

.ap-step-head { display: flex; align-items: center; gap: 5px; font-size: 13px; color: var(--ink); }
.ap-step.now .ap-step-head { color: var(--warn); }
.ap-step.no .ap-step-head { color: var(--risk); }
.ap-step.done .mark { color: var(--ok); font-weight: 700; }
.ap-step.now .mark { color: var(--warn); }
.ap-step.no .mark { color: var(--risk); font-weight: 700; }
.ap-now-pill { margin-left: auto; padding: 0 6px; border-radius: 999px; background: var(--panel); color: var(--warn); font-size: 11px; font-weight: 600; }

.ap-step-body { display: grid; gap: 4px; }
.ap-actor { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; line-height: 1.4; }
.ap-actor-name { font-weight: 500; color: var(--ink-2); }
.ap-step.now .ap-actor-name { color: var(--warn); font-weight: 600; }
.ap-username { padding: 0 4px; border-radius: 4px; background: var(--code-bg); color: var(--ink-4); font-size: 11px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.ap-role { padding: 0 6px; border-radius: 999px; background: var(--brand-wash); color: var(--brand-ink); font-size: 11px; white-space: nowrap; }
.ap-time, .ap-extra, .ap-fallback { color: var(--ink-4); font-size: 11px; }
.ap-note { color: var(--risk); font-size: 12px; overflow-wrap: anywhere; }
@media (max-width: 600px) { .ap-steps { grid-template-columns: 1fr; } }
</style>
