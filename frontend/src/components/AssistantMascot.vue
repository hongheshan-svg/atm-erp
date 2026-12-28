<script setup lang="ts">
import { computed, defineAsyncComponent, inject, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { routerKey } from 'vue-router'
import { read, saveBlob, write } from '../api'
import type { Command, Row } from '../types'
import type { Choice, Step } from '../doing'
import { dropped, MOST, READABLE, sort } from '../utils/dropped'
import { message, requestKey } from '../utils/request'

// 表单和各模块的操作定义用到时才加载，不拖慢每个页面。
const ActionDialog = defineAsyncComponent(() => import('./ActionDialog.vue'))
// 右下角的岗位助手“小岗”：和企业微信里的助手是同一个。说话、发文件、点卡片都用本人的权限办理；问操作时按使用手册回答。
type Line = { id: string; mine: boolean; text: string; file?: string; failed?: boolean }
const CHECK_EVERY = 3 * 60_000
const open = ref(false)
const waiting = ref(0)
const command = ref<Command | null>(null)
const choices = ref<Choice[]>([])
const router = inject(routerKey, undefined)
const intro = ref('')
const ideas = ref<string[]>([])
const cards = ref<Row[]>([])
const lines = ref<Line[]>([])
const draft = ref('')
const picked = ref<File[]>([])
const progress = ref('')
const dragging = ref(false)
const skills = ref<Row | null>(null)
const listed = ref(false)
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
  // 从企业微信点过来的：话放进输入框，由本人按发送。
  const asked = router?.currentRoute.value.query.ask
  if (typeof asked === 'string' && asked) {
    const { ask: _ask, ...query } = router!.currentRoute.value.query
    void router!.replace({ query })
    draft.value = asked.slice(0, 200)
    void show()
  }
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
// 卡片排在对话下面，滚到底会把刚回的话顶出去：停在最后一句回话上。
async function toReply() {
  await nextTick()
  const last = [...(body.value?.querySelectorAll<HTMLElement>('.bubble:not(.mine)') || [])].at(-1)
  if (body.value && last) body.value.scrollTop = last.offsetTop - body.value.offsetTop - 8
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
async function toggleSkills() {
  listed.value = !listed.value
  if (!listed.value || skills.value) return
  try {
    const found = await read('/business/assistant/skills/')
    if (alive) skills.value = found
  } catch (e) {
    if (alive) { listed.value = false; error.value = message(e) }
  }
}
function askSkill(title: string) {
  listed.value = false
  void say(`怎么${title}`)
}
function close() {
  open.value = false
  void nextTick(() => face.value?.focus())
}
function receive(state: Row, head = '') {
  apply(state)
  add(false, head + state.reply)
  if (state.file) {
    const bytes = Uint8Array.from(atob(state.file.data), char => char.charCodeAt(0))
    saveBlob(new Blob([bytes]), state.file.name)
    add(false, `已下载“${state.file.name}”。`)
  }
}
// 有现成表单的事：打开表单并填好，由本人核对提交；说不准是哪一条时列出来选。
async function handle(next: () => Promise<Step>) {
  busy.value = true
  choices.value = []
  void toEnd()
  try {
    const step = await next()
    if (!alive) return
    add(false, step.text)
    choices.value = step.choices || []
    if (step.to) await router?.push(step.to)
    if (step.command) { command.value = step.command; open.value = false }
  } catch (e) {
    if (alive) error.value = message(e)
  } finally {
    busy.value = false
  }
  if (open.value) await toReply()
}
function pickChoice(choice: Choice) {
  if (busy.value) return
  add(true, choice.label)
  void handle(choice.run)
}
async function formSaved(result: Row) {
  const done = command.value
  const said = lines.value
  // 当前页面的列表不知道有改动，提醒它重新读取。
  window.dispatchEvent(new Event('erp-changed'))
  command.value = null
  await show()
  lines.value = said
  add(false, `办好了：${done?.title || '已保存'}${result?.code ? ` · ${result.code}` : done?.subject ? ` · ${done.subject}` : ''}。`)
  await toReply()
}
// 一批文件逐份识别：能办的出卡片，认不出的来问，没成的留下来重发。同一份重发沿用同一个标识，不会办两次。
const keys = new WeakMap<File, string>()
const later = (seconds: number) => new Promise(resolve => setTimeout(resolve, seconds * 1000))
async function sendOne(file: File, words: string): Promise<Row> {
  if (!keys.has(file)) keys.set(file, requestKey())
  const payload = new FormData()
  payload.append('text', words)
  payload.append('file', file)
  for (let turn = 0; ; turn++) {
    try { return await write('/business/assistant/say/', payload, keys.get(file)!) } catch (e) {
      // 发得太快被限流：等一会儿接着发，不算失败。
      if ((e as { response?: { status?: number } }).response?.status !== 429 || turn >= 6) throw e
      await later(15)
    }
  }
}
async function sendAll(files: File[], words: string) {
  busy.value = true
  listed.value = false
  error.value = ''
  choices.value = []
  draft.value = ''
  picked.value = []
  add(true, words, { file: `${files.length} 个文件` })
  const failed: File[] = []
  for (const [index, file] of files.entries()) {
    progress.value = `正在识别第 ${index + 1} / ${files.length} 份：${file.name}`
    void toEnd()
    try {
      const state = await sendOne(file, words)
      if (!alive) return
      receive(state, `**${file.name}**\n`)
    } catch (e) {
      if (!alive) return
      failed.push(file)
      add(false, `**${file.name}**\n没有办成：${message(e)}`)
    }
  }
  progress.value = ''
  busy.value = false
  picked.value = failed
  if (failed.length) draft.value = words
  add(false, `${files.length} 份都看过了${failed.length ? `，${failed.length} 份没有办成，已放回下面，按发送可以重试` : ''}。${waiting.value ? `有 ${waiting.value} 张卡片等你核对，点了才会存进系统。` : ''}`)
  await toReply()
}
function take(found: File[]) {
  const { files, skipped } = sort([...picked.value, ...found])
  picked.value = files
  error.value = skipped.length ? `${skipped.length} 个文件没有放进来（类型不支持，或超过一次 ${MOST} 个）：${skipped.slice(0, 5).join('、')}${skipped.length > 5 ? ' 等' : ''}` : ''
}
async function drop(event: DragEvent) {
  dragging.value = false
  if (busy.value) return
  try { take(await dropped(event.dataTransfer)) } catch { error.value = '文件夹没有读出来，请改为选择文件。' }
}
async function dropOnFace(event: DragEvent) {
  const files = await dropped(event.dataTransfer).catch(() => [] as File[])
  await show()
  if (files.length) take(files)
}
async function say(text = draft.value) {
  const words = text.trim()
  if (picked.value.length > 1 && !busy.value) return sendAll(picked.value, words)
  const file = picked.value[0] || null
  if ((!words && !file) || busy.value) return
  if (!attempt || attempt.text !== words || attempt.file !== file) attempt = { key: requestKey(), text: words, file }
  busy.value = true
  listed.value = false
  error.value = ''
  choices.value = []
  add(true, words, { file: file?.name })
  draft.value = ''
  picked.value = []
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
    if (alive && state.form) { const words = state.form; await handle(async () => (await import('../doing')).begin(words)); return }
  } catch (e) {
    if (!alive) return
    // 没发出去：放回输入框，改不改都能再发。
    lines.value.pop()
    draft.value = words
    picked.value = file ? [file] : []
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
  take([...(target.files || [])])
  target.value = ''
  input.value?.focus()
}
function enter(event: KeyboardEvent) {
  // 中文输入法选字时的回车不发送。
  if (event.shiftKey || event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  void say()
}
// 只认 **加粗** 和站内链接 [名称](/页面)，其余按文字显示，不渲染 HTML。
const parts = (text: string) => String(text || '').split(/(\*\*.+?\*\*|\[[^\]\n]+\]\(\/(?!\/)[^)\s]*\))/g).filter(Boolean).map(value => {
  const link = /^\[([^\]\n]+)\]\((\/[^)\s]*)\)$/.exec(value)
  return link ? { value: link[1]!, bold: false, to: link[2]! } : { value: value.replace(/^\*\*(.+)\*\*$/, '$1'), bold: /^\*\*.+\*\*$/.test(value), to: '' }
})
</script>

<template>
  <div class="mascot-root" @keydown.esc.stop="open && close()">
    <button v-if="!open" ref="face" type="button" class="mascot-face" :aria-label="label" title="小岗：说一句话或直接拖入图纸/发票/送货单/BOM 就能办事" @click="show" @dragover.prevent @drop.prevent="dropOnFace">
      <!-- 自动化小机器人：胸口齿轮、左手握拳、右手机械夹爪。 -->
      <svg viewBox="0 0 72 72" aria-hidden="true">
        <path d="M36 9V4" class="joint" /><circle cx="36" cy="4" r="2.6" class="lamp" />
        <path d="M20 46q-9 1-10 10" class="joint" /><circle cx="10" cy="57" r="3.4" class="dark" />
        <g class="claw"><path d="M52 46q8-2 10-11" class="joint" /><circle cx="62" cy="34" r="2.8" class="dark" /><path d="M62 32q-6-3-4-10M62 32q6-3 4-10" class="grip" /></g>
        <rect x="26" y="62" width="7" height="7" rx="2" class="dark" /><rect x="39" y="62" width="7" height="7" rx="2" class="dark" />
        <rect x="20" y="40" width="32" height="24" rx="8" class="hull" />
        <g class="gear"><path v-for="turn in 4" :key="turn" d="M36 45.2v13.6" :transform="`rotate(${turn * 45} 36 52)`" /><circle cx="36" cy="52" r="4.8" /><circle cx="36" cy="52" r="1.9" class="hole" /></g>
        <rect x="13" y="18" width="5" height="11" rx="2.5" class="dark" /><rect x="54" y="18" width="5" height="11" rx="2.5" class="dark" />
        <rect x="16" y="9" width="40" height="29" rx="11" class="hull" /><rect x="21" y="14.5" width="30" height="18" rx="8" class="screen" />
        <g class="eyes"><rect x="27" y="19.5" width="5" height="7" rx="2.5" /><rect x="40" y="19.5" width="5" height="7" rx="2.5" /></g><path d="M33 28.6q3 2 6 0" class="smile" />
      </svg>
      <span v-if="waiting" class="mascot-badge" aria-hidden="true">{{ waiting > 99 ? '99+' : waiting }}</span>
    </button>
    <section v-else class="mascot-panel" role="dialog" aria-label="小岗 · 岗位助手" :class="{ dragging }" @dragover.prevent="dragging = true" @dragleave.self="dragging = false" @drop.prevent="drop">
      <header><div><strong>小岗</strong><small>岗位助手 · 办事、查数据、问操作</small></div><el-button size="small" text :aria-expanded="listed" @click="toggleSkills">{{ listed ? '回到对话' : '技能' }}</el-button><button type="button" class="mascot-close" aria-label="收起小岗" @click="close">×</button></header>
      <div v-if="listed" class="mascot-body mascot-skills" aria-label="助手的技能">
        <p v-if="!skills" class="muted">正在读取…</p>
        <template v-else>
          <p class="muted">点一条，小岗告诉你怎么办；带引号的话可以直接对小岗说。</p>
          <button v-for="skill in (skills.company as Row[]).filter(row => row.enabled)" :key="`c${skill.id}`" type="button" :disabled="busy" @click="askSkill(skill.title)"><strong>{{ skill.title }}</strong><em>本公司</em><small v-if="skill.when">{{ skill.when }}</small></button>
          <button v-for="skill in skills.built_in" :key="skill.title" type="button" :disabled="busy" @click="askSkill(skill.title)"><strong>{{ skill.title }}</strong><small>{{ skill.say ? `“${skill.say}”` : skill.when }}</small></button>
        </template>
      </div>
      <div v-show="!listed" ref="body" class="mascot-body" aria-live="polite">
        <p v-if="loading && !intro" class="muted">正在看看有没有等你办的事…</p>
        <div v-if="intro" class="bubble"><template v-for="(part, index) in parts(intro)" :key="index"><b v-if="part.bold">{{ part.value }}</b><router-link v-else-if="part.to" :to="part.to" @click="close">{{ part.value }}</router-link><template v-else>{{ part.value }}</template></template></div>
        <div v-for="line in lines" :key="line.id" class="bubble" :class="{ mine: line.mine }"><span v-if="line.file" class="bubble-file">附件：{{ line.file }}</span><template v-for="(part, index) in parts(line.text)" :key="index"><b v-if="part.bold">{{ part.value }}</b><router-link v-else-if="part.to" :to="part.to" @click="close">{{ part.value }}</router-link><template v-else>{{ part.value }}</template></template></div>
        <div v-if="choices.length" class="mascot-choices"><button v-for="choice in choices" :key="choice.label" type="button" :disabled="busy" @click="pickChoice(choice)">{{ choice.label }}</button></div>
        <article v-for="card in cards" :key="`${card.id}-${card.round}`" class="mascot-card" :class="{ info: card.info }">
          <h4>{{ card.title }}</h4>
          <p v-if="card.detail"><template v-for="(part, index) in parts(card.detail)" :key="index"><b v-if="part.bold">{{ part.value }}</b><router-link v-else-if="part.to" :to="part.to" @click="close">{{ part.value }}</router-link><template v-else>{{ part.value }}</template></template></p>
          <div class="mascot-actions">
            <el-button v-for="button in card.buttons" :key="button.key" size="small" :type="button.main ? 'primary' : undefined" :disabled="busy" :loading="pressing === `${card.id}:${button.key}`" @click="press(card, button)">{{ button.text }}</el-button>
            <router-link v-if="card.link" :to="card.link" @click="close">去看单据</router-link>
          </div>
        </article>
        <p v-if="busy && !pressing" class="muted">{{ progress || '正在处理…' }}</p>
      </div>
      <div v-if="ideas.length && !listed" class="mascot-ideas"><button v-for="text in ideas" :key="text" type="button" :disabled="busy" @click="say(text)">{{ text }}</button></div>
      <p v-if="error" class="mascot-error" role="alert">{{ error }}</p>
      <form @submit.prevent="say()">
        <span v-if="picked.length" class="mascot-picked">{{ picked.length > 1 ? `${picked.length} 个文件：${picked.slice(0, 3).map(file => file.name).join('、')}${picked.length > 3 ? '…' : ''}` : picked[0]!.name }}<button type="button" aria-label="去掉文件" @click="picked = []">×</button></span>
        <input ref="chooser" type="file" hidden multiple :accept="READABLE.join(',')" aria-label="选择文件" @change="choose" />
        <div class="mascot-input">
          <el-button aria-label="发照片或文件" title="发照片或文件，可以一次选很多；也可以把文件或文件夹拖进来" :disabled="busy" @click="chooser?.click()">＋</el-button>
          <textarea ref="input" v-model="draft" rows="2" maxlength="5000" aria-label="跟小岗说" placeholder="例如：发货日期填错了怎么改" @keydown.enter="enter" />
          <el-button type="primary" native-type="submit" :loading="busy && !pressing" :disabled="!draft.trim() && !picked.length">发送</el-button>
        </div>
      </form>
      <p class="mascot-foot">点了卡片上的按钮才会办理，用的是你自己的权限。</p>
    </section>
    <ActionDialog v-if="command" :command="command" @replace="command = $event" @close="command = null" @saved="formSaved" />
  </div>
</template>

<style scoped>
/* 低于弹窗和手机导航（2000 以上），不会盖住正在填的表单。 */
.mascot-face { position: fixed; right: 18px; bottom: 18px; z-index: 1500; width: 66px; height: 66px; padding: 6px; border: 1px solid var(--brand-line); border-radius: 50%; background: var(--panel); box-shadow: 0 6px 20px #0f1f3629; cursor: pointer; transition: transform .16s ease; }
/* 右侧详情面板的按钮就在这个角上：看单据、填表时先让开，关掉就回来。 */
:global(body:has(.resource-workspace.with-detail) .mascot-face) { display: none; }
.mascot-face:hover { transform: translateY(-3px); }
.mascot-face:focus-visible { outline: 3px solid var(--brand); outline-offset: 2px; }
.mascot-face svg { display: block; width: 100%; height: 100%; }
.hull { fill: var(--brand-lift); } .dark, .lamp { fill: var(--brand-ink); } .screen, .hole { fill: #0f1f36; }
.joint, .grip, .smile { fill: none; stroke-linecap: round; } .joint { stroke: var(--brand-ink); stroke-width: 3.4; } .grip { stroke: #f59e0b; stroke-width: 3; } .smile { stroke: #9be7ff; stroke-width: 1.8; }
.lamp { fill: #f59e0b; } .eyes { fill: #9be7ff; transform-origin: 36px 23px; animation: blink 5s infinite; }
.gear { fill: #fff; stroke: #fff; stroke-width: 3; transform-origin: 36px 52px; animation: turn 12s linear infinite; } .gear circle { stroke: none; } .gear .hole { fill: var(--brand-ink); }
.claw { transform-origin: 52px 46px; } .mascot-face:hover .claw { animation: wave .7s ease-in-out 2; }
@keyframes blink { 0%, 94%, 100% { transform: scaleY(1); } 97% { transform: scaleY(.1); } }
@keyframes turn { to { transform: rotate(360deg); } }
@keyframes wave { 50% { transform: rotate(14deg); } }
.mascot-badge { position: absolute; top: -4px; right: -4px; min-width: 20px; height: 20px; padding: 0 5px; border-radius: 10px; background: #dc2626; color: #fff; font-size: 12px; line-height: 20px; }
.mascot-panel { position: fixed; right: 18px; bottom: 18px; z-index: 1500; display: flex; flex-direction: column; width: min(400px, calc(100vw - 24px)); height: min(640px, calc(100dvh - 90px)); border: 1px solid var(--line); border-radius: 14px; background: var(--panel); box-shadow: 0 16px 48px #0f1f3638; overflow: hidden; }
.mascot-panel.dragging { outline: 3px dashed var(--brand); outline-offset: -6px; }
.mascot-panel header { display: flex; justify-content: space-between; align-items: center; padding: 10px 14px; border-bottom: 1px solid var(--line-2); }
.mascot-panel header small { margin-left: 8px; color: var(--ink-4); font-size: 12px; }
.mascot-panel header .el-button { margin-left: auto; }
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
.mascot-choices { display: flex; flex-direction: column; gap: 6px; }
.mascot-skills button, .mascot-choices button { padding: 9px 11px; border: 1px solid var(--line); border-radius: 9px; background: none; color: var(--ink); text-align: left; font: inherit; font-size: 14px; cursor: pointer; }
.mascot-skills button:hover, .mascot-choices button:hover { border-color: var(--brand); }
.mascot-skills em { margin-left: 8px; color: var(--brand-ink); font-size: 12px; font-style: normal; }
.mascot-skills small { display: block; margin-top: 2px; color: var(--ink-4); font-size: 12.5px; line-height: 1.5; }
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
  .mascot-face { right: 12px; bottom: 12px; width: 58px; height: 58px; }
  .mascot-panel { right: 0; bottom: 0; width: 100vw; height: min(86dvh, 720px); border-radius: 14px 14px 0 0; }
  .mascot-input textarea { font-size: 16px; }
}
@media (prefers-reduced-motion: reduce) { .eyes, .gear, .mascot-face:hover .claw { animation: none; } .mascot-face { transition: none; } }
@media print { .mascot-root { display: none; } }
</style>

<style>
/* 手机上页面底部留空，最后一行的按钮不会被小岗挡住。 */
@media (max-width: 600px) { .shell .content { padding-bottom: 96px; } }
</style>
