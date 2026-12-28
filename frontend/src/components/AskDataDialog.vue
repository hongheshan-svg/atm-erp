<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { read, write } from '../api'
import { can } from '../session'
import type { Row } from '../types'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'

// 用一句话查数据：AI 只写查询条件，数字由系统查出来；条件和结果一起显示，便于核对。
const emit = defineEmits<{ close: [] }>()
const EXAMPLES = [
  '逾期没收的款有哪些，一共多少',
  '各项目四流缺口（供应商欠票、已发未开票）有哪些',
  '哪些项目总成本超预算或超报价测算',
  '最近采购单价高于历史均价的物料有哪些',
  '上个月每个项目登记了多少工时',
]
const status = ref<Row | null>(null)
const question = ref('')
const asked = ref('')
const answer = ref<Row | null>(null)
const busy = ref(false)
const insightBusy = ref(false)
const error = ref('')
let generation = 0
onBeforeUnmount(() => { generation++ })
read('/business/ask/').then(value => { status.value = value }).catch(e => { error.value = message(e) })

async function ask(text = question.value) {
  const wanted = text.trim()
  if (!wanted || busy.value) return
  const current = ++generation
  const previous = answer.value?.plan
  question.value = wanted
  busy.value = true
  error.value = ''
  try {
    const result = await write('/business/ask/', { question: wanted, ...(previous ? { previous } : {}) }, requestKey())
    if (current !== generation) return
    answer.value = result
    asked.value = wanted
    question.value = ''
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}
function restart() { answer.value = null; question.value = ''; error.value = '' }
async function summarizeInsight() {
  if (!answer.value?.answered || !answer.value?.matched || insightBusy.value || busy.value) return
  const current = ++generation
  insightBusy.value = true
  error.value = ''
  try {
    const result = await write(
      '/business/ask/',
      { question: asked.value, ...(answer.value.plan ? { previous: answer.value.plan } : {}), summarize: true },
      requestKey(),
    )
    if (current === generation && result?.answered) answer.value = result
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) insightBusy.value = false
  }
}
const show = (value: unknown, kind: string) => value == null || value === '' ? '—' : kind === 'm' ? money(value as string) : String(value)
const numeric = (kind: string) => kind === 'm' || kind === 'n'
</script>

<template>
  <el-dialog :model-value="true" title="问数据" width="min(960px, 96vw)" append-to-body class="ask-dialog" @close="emit('close')">
    <p v-if="status && !status.ai.ready">还没有启用 AI。<router-link v-if="can(['admin'])" to="/settings?section=ai" @click="emit('close')">去设置里选择服务商</router-link><span v-else>请联系管理员在设置里启用。</span></p>
    <template v-else-if="status">
      <form class="ask-form" @submit.prevent="ask()">
        <input v-model="question" maxlength="300" :placeholder="answer?.answered ? '接着问，例如：只看上个月的' : '想查什么？例如：哪些应收款逾期了'" aria-label="要问的问题" :disabled="busy" />
        <el-button type="primary" native-type="submit" :loading="busy" :disabled="!question.trim()">查询</el-button>
      </form>
      <div v-if="!answer" class="ask-examples"><button v-for="text in EXAMPLES" :key="text" type="button" :disabled="busy" @click="ask(text)">{{ text }}</button></div>
      <details v-if="!answer" class="muted"><summary>你能查的数据（{{ status.datasets.length }} 类）</summary><ul><li v-for="item in status.datasets" :key="item.label"><strong>{{ item.label }}</strong>：{{ item.about }}</li></ul></details>
    </template>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <section v-if="answer" class="ask-answer" aria-live="polite">
      <header>
        <h3>{{ answer.answered ? answer.title : asked }}</h3>
        <div class="ask-head-actions">
          <el-button
            v-if="answer.answered && answer.matched && !answer.insight"
            size="small"
            type="primary"
            plain
            :loading="insightBusy"
            :disabled="busy"
            @click="summarizeInsight"
          >
            AI 提炼异动要点
          </el-button>
          <el-button text :disabled="busy || insightBusy" @click="restart">重新问</el-button>
        </div>
      </header>
      <p v-if="!answer.answered">{{ answer.reason }}</p>
      <template v-else>
        <p class="ask-conditions">查的是「{{ answer.dataset }}」{{ answer.conditions.length ? `，条件：${answer.conditions.join('；')}` : '，没有限定条件' }}。符合的共 {{ answer.matched }} 条。</p>
        <div v-if="answer.insight" class="ask-insight" role="status"><strong>AI 脱敏异动归因：</strong>{{ answer.insight }}</div>
        <ul v-if="answer.notices.length" class="ask-warn"><li v-for="text in answer.notices" :key="text">{{ text }}</li></ul>
        <dl v-if="answer.totals.length && answer.matched" class="ask-totals"><div v-for="item in answer.totals" :key="item.label"><dt>{{ item.label }}</dt><dd>{{ show(item.value, item.kind) }}</dd></div></dl>
        <div v-if="answer.rows.length" class="ask-table" tabindex="0" role="region" aria-label="查询结果">
          <table>
            <thead><tr><th v-for="(column, index) in answer.columns" :key="index" :class="{ number: numeric(column.kind) }">{{ column.label }}</th></tr></thead>
            <tbody><tr v-for="(row, line) in answer.rows" :key="line"><td v-for="(value, index) in row" :key="index" :class="{ number: numeric(answer.columns[index].kind) }">{{ show(value, answer.columns[index].kind) }}</td></tr></tbody>
          </table>
        </div>
        <p v-if="answer.count > answer.rows.length" class="muted">只显示前 {{ answer.rows.length }} 行，共 {{ answer.count }} 行；上面的合计按全部计算。</p>
      </template>
    </section>
    <p class="muted ask-foot">AI 只看到你的问题和字段名称，看不到业务数据；数字由系统按你的权限查出。请核对查询条件是不是你要的意思。</p>
  </el-dialog>
</template>

<style scoped>
.ask-form { display: flex; gap: 8px; }
.ask-form input { flex: 1; min-width: 0; }
.ask-examples { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }
.ask-examples button { padding: 6px 12px; border: 1px solid var(--brand-line); border-radius: 16px; background: var(--brand-wash-2); color: inherit; font: inherit; font-size: 13px; cursor: pointer; }
.ask-answer header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 14px; }
.ask-head-actions { display: inline-flex; align-items: center; gap: 8px; }
.ask-answer h3 { margin: 0; }
.ask-conditions { margin: 6px 0; font-size: 13px; }
.ask-insight { margin: 8px 0; padding: 8px 12px; border-left: 3px solid var(--el-color-primary); border-radius: 6px; background: var(--brand-wash-2); font-size: 13px; line-height: 1.6; }
.ask-warn { margin: 6px 0; padding-left: 18px; color: #a85d00; }
.ask-totals { display: flex; flex-wrap: wrap; gap: 12px 32px; margin: 10px 0; }
.ask-totals dt { font-size: 12px; color: var(--ink-4); }
.ask-totals dd { margin: 0; font-size: 22px; font-weight: 600; font-variant-numeric: tabular-nums; }
.ask-table { max-height: 50vh; overflow: auto; border: 1px solid var(--surface-border); border-radius: 8px; }
.ask-table table { width: 100%; border-collapse: collapse; font-size: 13px; }
.ask-table th, .ask-table td { padding: 8px 10px; border-bottom: 1px solid var(--surface-border); text-align: left; white-space: nowrap; }
.ask-table td { max-width: 320px; overflow: hidden; text-overflow: ellipsis; }
.ask-table th { position: sticky; top: 0; background: var(--brand-wash-2); }
.ask-table .number { text-align: right; font-variant-numeric: tabular-nums; }
.ask-foot { margin: 14px 0 0; font-size: 12px; }
</style>
