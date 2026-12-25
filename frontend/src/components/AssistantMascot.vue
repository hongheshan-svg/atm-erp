<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { read, saveBlob, write } from '../api'
import type { Row } from '../types'
import { message, requestKey } from '../utils/request'

// 右下角的岗位助手“小岗”：和企业微信里的助手是同一个。说话、发文件、点卡片都用本人的权限办理；问操作时按使用手册回答。
type Line = { id: string; mine: boolean; text: string; file?: string; failed?: boolean }
const CHECK_EVERY = 3 * 60_000
const open = ref(false)
const waiting = ref(0)
const intro = ref('')
const ideas = ref<string[]>([])
const cards = ref<Row[]>([])
const lines = ref<Line[]>([])
const draft = ref('')
const picked = ref<File | null>(null)
const busy = ref(false)
const pressing = ref('')
const loading = ref(false)
const error = ref('')
const body = ref<HTMLElement>()
const input = ref<HTMLTextAreaElement>()
const face = ref<HTMLButtonElement>()
const chooser = ref<HTMLInputElement>()
let alive = true
let count = 0
let timer: ReturnType<typeof setInterval> | undefined
// 没发成功时原样重试沿用同一个标识，服务端只办一次。
let attempt: { key: string; text: string; file: File | null } | null = null

const label = computed(() => (waiting.value ? `打开小岗，有 ${waiting.value} 件事等你处理` : '打开小岗'))

async function look() {
  if (document.hidden || open.value) return
  try {
    const found = await read('/business/assistant/')
    if (alive) waiting.value = found.waiting || 0
  } catch { /* 只是角标，取不到就下次再看 */ }
}
onMounted(() => {
  void look()
  timer = setInterval(look, CHECK_EVERY)
})
onBeforeUnmount(() => { alive = false; clearInterval(timer) })

function apply(state: Row) {
  waiting.value = state.waiting || 0
  cards.value = state.cards || []
  intro.value = state.intro || ''
  ideas.value = state.ideas || []
}
async function toEnd() {
  await nextTick()
  if (body.value) body.value.scrollTop = body.value.scrollHeight
}
// 答完停在刚说的那句话上，先看到回答；卡片在下面。
async function toLatest() {
  await nextTick()
  const said = [...(body.value?.querySelectorAll<HTMLElement>('.bubble.mine') || [])].at(-1)
  if (body.value && said) body.value.scrollTop = said.offsetTop - body.value.offsetTop - 8
}
function add(mine: boolean, text: string, extra: Partial<Line> = {}) {
  lines.value.push({ id: `new-${++count}`, mine, text, ...extra })
}
async function show() {
  open.value = true
  loading.value = true
  error.value = ''
  try {
    const state = await write('/business/assistant/open/', {}, requestKey())
    if (!alive) return
    apply(state)
    lines.value = (state.messages || []).flatMap((row: Row) => [
      { id: `${row.id}-m`, mine: true, text: row.text, file: row.file },
      ...(row.reply ? [{ id: `${row.id}-r`, mine: false, text: row.reply }] : []),
    ])
  } catch (e) {
    if (alive) error.value = message(e)
  } finally {
    loading.value = false
  }
  await toEnd()
  input.value?.focus()
}
function close() {
  open.value = false
  void nextTick(() => face.value?.focus())
}
function receive(state: Row) {
  apply(state)
  add(false, state.reply)
  if (state.file) {
    const bytes = Uint8Array.from(atob(state.file.data), char => char.charCodeAt(0))
    saveBlob(new Blob([bytes]), state.file.name)
    add(false, `已下载“${state.file.name}”。`)
  }
}
async function say(text = draft.value) {
  const words = text.trim()
  const file = picked.value
  if ((!words && !file) || busy.value) return
  if (!attempt || attempt.text !== words || attempt.file !== file) attempt = { key: requestKey(), text: words, file }
  busy.value = true
  error.value = ''
  add(true, words, { file: file?.name })
  draft.value = ''
  picked.value = null
  void toEnd()
  let payload: Row | FormData = { text: words }
  if (file) {
    payload = new FormData()
    payload.append('text', words)
    payload.append('file', file)
  }
  try {
    const state = await write('/business/assistant/say/', payload, attempt.key)
    attempt = null
    if (alive) receive(state)
  } catch (e) {
    if (!alive) return
    // 没发出去：放回输入框，改不改都能再发。
    lines.value.pop()
    draft.value = words
    picked.value = file
    error.value = message(e)
  } finally {
    busy.value = false
  }
  await toLatest()
  input.value?.focus()
}
async function press(card: Row, button: Row) {
  if (busy.value) return
  busy.value = true
  pressing.value = `${card.id}:${button.key}`
  error.value = ''
  try {
    const state = await write('/business/assistant/press/', { item: card.id, round: card.round, button: button.key }, requestKey())
    if (!alive) return
    add(true, `${card.title}：${button.text}`)
    receive(state)
    if (!state.finished) void nextTick(() => input.value?.focus())
  } catch (e) {
    if (alive) error.value = message(e)
  } finally {
    busy.value = false
    pressing.value = ''
  }
  await toLatest()
}
function choose(event: Event) {
  const target = event.target as HTMLInputElement
  picked.value = target.files?.[0] || null
  target.value = ''
  input.value?.focus()
}
function enter(event: KeyboardEvent) {
  // 中文输入法选字时的回车不发送。
  if (event.shiftKey || event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  void say()
}
// 只认 **加粗**，其余按文字显示，不渲染 HTML。
const parts = (text: string) => String(text || '').split(/\*\*(.+?)\*\*/g).map((value, index) => ({ value, bold: index % 2 === 1 }))
</script>

<template>
  <div class="mascot-root" @keydown.esc.stop="open && close()">
    <button v-if="!open" ref="face" type="button" class="mascot-face" :aria-label="label" title="小岗：说一句话就能办事，也可以问怎么操作" @click="show">
      <svg viewBox="0 0 64 64" aria-hidden="true">
        <line x1="32" y1="6" x2="32" y2="14" class="wire" /><circle cx="32" cy="5" r="3.5" class="lamp" />
        <rect x="4" y="27" width="7" height="14" rx="3.5" class="ear" /><rect x="53" y="27" width="7" height="14" rx="3.5" class="ear" />
        <rect x="9" y="13" width="46" height="40" rx="16" class="head" /><rect x="15" y="21" width="34" height="22" rx="11" class="screen" />
        <g class="eyes"><circle cx="25" cy="31" r="3" /><circle cx="39" cy="31" r="3" /></g><path d="M27 37.5q5 3.6 10 0" class="smile" />
        <path d="M22 55q10 6 20 0" class="neck" />
      </svg>
      <span v-if="waiting" class="mascot-badge" aria-hidden="true">{{ waiting > 99 ? '99+' : waiting }}</span>
    </button>
    <section v-else class="mascot-panel" role="dialog" aria-label="小岗 · 岗位助手">
      <header><div><strong>小岗</strong><small>岗位助手 · 办事、查数据、问操作</small></div><button type="button" class="mascot-close" aria-label="收起小岗" @click="close">×</button></header>
      <div ref="body" class="mascot-body" aria-live="polite">
        <p v-if="loading && !intro" class="muted">正在看看有没有等你办的事…</p>
        <div v-if="intro" class="bubble"><template v-for="(part, index) in parts(intro)" :key="index"><b v-if="part.bold">{{ part.value }}</b><template v-else>{{ part.value }}</template></template></div>
        <div v-for="line in lines" :key="line.id" class="bubble" :class="{ mine: line.mine }"><span v-if="line.file" class="bubble-file">附件：{{ line.file }}</span><template v-for="(part, index) in parts(line.text)" :key="index"><b v-if="part.bold">{{ part.value }}</b><template v-else>{{ part.value }}</template></template></div>
        <article v-for="card in cards" :key="`${card.id}-${card.round}`" class="mascot-card" :class="{ info: card.info }">
          <h4>{{ card.title }}</h4>
          <p v-if="card.detail"><template v-for="(part, index) in parts(card.detail)" :key="index"><b v-if="part.bold">{{ part.value }}</b><template v-else>{{ part.value }}</template></template></p>
          <div class="mascot-actions">
            <el-button v-for="button in card.buttons" :key="button.key" size="small" :type="button.main ? 'primary' : undefined" :disabled="busy" :loading="pressing === `${card.id}:${button.key}`" @click="press(card, button)">{{ button.text }}</el-button>
            <router-link v-if="card.link" :to="card.link" @click="close">去看单据</router-link>
          </div>
        </article>
        <p v-if="busy && !pressing" class="muted">正在处理…</p>
      </div>
      <div v-if="ideas.length" class="mascot-ideas"><button v-for="text in ideas" :key="text" type="button" :disabled="busy" @click="say(text)">{{ text }}</button></div>
      <p v-if="error" class="mascot-error" role="alert">{{ error }}</p>
      <form @submit.prevent="say()">
        <span v-if="picked" class="mascot-picked">{{ picked.name }}<button type="button" aria-label="去掉文件" @click="picked = null">×</button></span>
        <input ref="chooser" type="file" hidden accept=".jpg,.jpeg,.png,.pdf,.xlsx,.xls,.csv,.docx,.txt" aria-label="选择文件" @change="choose" />
        <div class="mascot-input">
          <el-button aria-label="发照片或文件" title="发照片或文件" :disabled="busy" @click="chooser?.click()">＋</el-button>
          <textarea ref="input" v-model="draft" rows="2" maxlength="5000" aria-label="跟小岗说" placeholder="例如：发货日期填错了怎么改" @keydown.enter="enter" />
          <el-button type="primary" native-type="submit" :loading="busy && !pressing" :disabled="!draft.trim() && !picked">发送</el-button>
        </div>
      </form>
      <p class="mascot-foot">点了卡片上的按钮才会办理，用的是你自己的权限。</p>
    </section>
  </div>
</template>

<style scoped>
/* 低于弹窗和手机导航（2000 以上），不会盖住正在填的表单。 */
.mascot-face { position: fixed; right: 18px; bottom: 18px; z-index: 1500; width: 60px; height: 60px; padding: 6px; border: 1px solid var(--brand-line); border-radius: 50%; background: var(--panel); box-shadow: 0 6px 20px #0f1f3629; cursor: pointer; transition: transform .16s ease; }
.mascot-face:hover { transform: translateY(-3px); }
.mascot-face:focus-visible { outline: 3px solid var(--brand); outline-offset: 2px; }
.mascot-face svg { display: block; width: 100%; height: 100%; }
.head { fill: var(--brand-lift); } .ear, .lamp { fill: var(--brand); } .screen { fill: #0f1f36; } .eyes { fill: #9be7ff; transform-origin: 32px 31px; animation: blink 5s infinite; }
.smile, .wire, .neck { fill: none; stroke-width: 2.4; stroke-linecap: round; } .smile { stroke: #9be7ff; } .wire, .neck { stroke: var(--brand); }
@keyframes blink { 0%, 94%, 100% { transform: scaleY(1); } 97% { transform: scaleY(.1); } }
.mascot-badge { position: absolute; top: -4px; right: -4px; min-width: 20px; height: 20px; padding: 0 5px; border-radius: 10px; background: #dc2626; color: #fff; font-size: 12px; line-height: 20px; }
.mascot-panel { position: fixed; right: 18px; bottom: 18px; z-index: 1500; display: flex; flex-direction: column; width: min(400px, calc(100vw - 24px)); height: min(640px, calc(100dvh - 90px)); border: 1px solid var(--line); border-radius: 14px; background: var(--panel); box-shadow: 0 16px 48px #0f1f3638; overflow: hidden; }
.mascot-panel header { display: flex; justify-content: space-between; align-items: center; padding: 10px 14px; border-bottom: 1px solid var(--line-2); }
.mascot-panel header small { margin-left: 8px; color: var(--ink-4); font-size: 12px; }
.mascot-close { width: 32px; height: 32px; border: 0; background: none; color: var(--ink-4); font-size: 22px; line-height: 1; cursor: pointer; }
.mascot-body { flex: 1; min-height: 0; overflow-y: auto; padding: 12px 14px; display: flex; flex-direction: column; gap: 10px; }
.mascot-body > * { flex: none; margin: 0; }
.bubble { align-self: flex-start; max-width: 92%; padding: 9px 12px; border-radius: 4px 12px 12px; background: var(--subtle); color: var(--ink); font-size: 14px; line-height: 1.65; white-space: pre-wrap; overflow-wrap: anywhere; }
.bubble.mine { align-self: flex-end; border-radius: 12px 4px 12px 12px; background: var(--brand-wash); }
.bubble-file { display: block; color: var(--ink-4); font-size: 13px; }
.mascot-card { padding: 11px 12px; border: 1px solid var(--brand-line); border-radius: 10px; }
.mascot-card.info { border-color: var(--line); }
.mascot-card h4 { margin: 0 0 4px; font-size: 14px; }
.mascot-card p { margin: 0 0 9px; color: var(--ink-3); font-size: 13px; line-height: 1.6; white-space: pre-wrap; overflow-wrap: anywhere; }
.mascot-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 13px; }
.mascot-actions .el-button { margin: 0; }
.mascot-ideas { display: flex; gap: 6px; padding: 8px 14px 0; overflow-x: auto; scrollbar-width: thin; }
.mascot-ideas button { flex: none; padding: 5px 10px; border: 1px solid var(--field-line); border-radius: 14px; background: none; color: var(--ink-2); font-size: 13px; cursor: pointer; }
.mascot-error { margin: 8px 14px 0; color: #dc2626; font-size: 13px; }
.mascot-panel form { padding: 8px 14px 0; }
.mascot-picked { display: inline-flex; align-items: center; gap: 4px; max-width: 100%; margin-bottom: 6px; color: var(--ink-3); font-size: 13px; overflow-wrap: anywhere; }
.mascot-picked button { border: 0; background: none; color: inherit; font-size: 16px; cursor: pointer; }
.mascot-input { display: flex; align-items: flex-end; gap: 8px; }
.mascot-input .el-button { margin: 0; }
.mascot-input textarea { flex: 1; min-width: 0; padding: 8px 10px; border: 1px solid var(--field-line); border-radius: 8px; background: var(--panel); color: var(--ink); font: inherit; font-size: 14px; resize: none; }
.mascot-foot { margin: 6px 14px 10px; color: var(--ink-5); font-size: 12px; }
@media (max-width: 600px) {
  .mascot-face { right: 12px; bottom: 12px; width: 52px; height: 52px; }
  .mascot-panel { right: 0; bottom: 0; width: 100vw; height: min(86dvh, 720px); border-radius: 14px 14px 0 0; }
  .mascot-input textarea { font-size: 16px; }
}
@media (prefers-reduced-motion: reduce) { .eyes { animation: none; } .mascot-face { transition: none; } }
@media print { .mascot-root { display: none; } }
</style>
