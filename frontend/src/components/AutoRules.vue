<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'
import SettingRow from './SettingRow.vue'

// 管理员决定哪些事在什么限额内不经人直接办，以及以谁的名义办；默认全部停用。
type Form = { enabled: boolean; actor: number | ''; options: Record<string, string | boolean> }
const rules = ref<Row[]>([])
const forms = ref<Record<string, Form>>({})
const gaps = ref<Row[]>([])
const error = ref('')
const saving = ref('')
const opened = ref('')

const fresh = (row: Row): Form => ({
  enabled: row.enabled, actor: row.actor ?? row.suggested ?? '',
  options: Object.fromEntries(row.options.map((option: Row) => [option.name, option.value])),
})
// 展开或收起都从已保存的值开始，没保存的改动不留着。
function open(rule: Row, show: boolean) {
  forms.value[rule.name] = fresh(rule)
  opened.value = show ? rule.name : ''
}
async function load() {
  error.value = ''
  try {
    const result = await read('/business/auto-rules/')
    rules.value = result.rules
    gaps.value = result.gaps || []
    forms.value = Object.fromEntries(result.rules.map((row: Row) => [row.name, fresh(row)]))
  } catch (e) { error.value = message(e) }
}

// 打开时先选以谁的名义、核对限额，再点“启用”；关掉即时生效。
function flip(rule: Row, event: Event) {
  const box = event.target as HTMLInputElement
  box.checked = rule.enabled
  if (saving.value) return
  open(rule, !rule.enabled)
  if (rule.enabled) void save(rule, false)
}
async function save(rule: Row, enabled = true) {
  if (saving.value) return
  const form = forms.value[rule.name]!
  form.enabled = enabled
  saving.value = rule.name
  error.value = ''
  try {
    await write(`/business/auto-rules/${rule.name}/`, { enabled: form.enabled, actor: form.actor || null, options: form.options }, requestKey())
    ElMessage.success(form.enabled ? `${rule.label}已启用，从现在起新来的才自动办。` : `${rule.label}已停用。`)
    opened.value = ''
    await load()
  } catch (e) { error.value = message(e) } finally { saving.value = '' }
}

// 除管理员外只有一个人符合岗位的规则可以一次全开；有几个人可选的要管理员自己定。
const quick = computed(() => rules.value.filter(rule => !rule.enabled && rule.suggested))
async function enableAll() {
  const list = quick.value
  const lines = list.map(rule => `${rule.label}：${rule.candidates.find((person: Row) => person.id === rule.suggested)?.name}${rule.options.filter((o: Row) => o.kind !== 'bool').map((o: Row) => `，${o.label} ${o.value}`).join('')}`)
  try {
    await ElMessageBox.confirm(`将按默认限额启用：\n\n${lines.join('\n')}\n\n从现在起新来的才自动办。`, '一次启用', { customStyle: { whiteSpace: 'pre-line' }, confirmButtonText: '全部启用', cancelButtonText: '取消' })
  } catch { return }
  saving.value = 'all'
  error.value = ''
  try {
    for (const rule of list) {
      const options = Object.fromEntries(rule.options.map((option: Row) => [option.name, option.value]))
      await write(`/business/auto-rules/${rule.name}/`, { enabled: true, actor: rule.suggested, options }, requestKey())
    }
    ElMessage.success(`已启用 ${list.length} 条。`)
    await load()
  } catch (e) { const reason = message(e); await load(); error.value = reason } finally { saving.value = '' }
}

const on = computed(() => rules.value.filter(rule => rule.enabled).length)
function state(rule: Row) {
  if (!rule.enabled) return rule.brief
  const who = rule.candidates.find((person: Row) => person.id === rule.actor)?.name
  const limits = rule.options.filter((option: Row) => option.kind !== 'bool').map((option: Row) => `${option.label.replace('（元）', '')} ${option.value}${option.label.includes('（元）') ? ' 元' : ''}`)
  return [who, ...limits, rule.done || rule.left ? `已自动办 ${rule.done} 件 · 留给人 ${rule.left} 件` : ''].filter(Boolean).join(' · ')
}
function trouble(rule: Row) {
  if (rule.problem) return `没有运行：${rule.problem}。`
  return rule.candidates.length ? '' : '没有岗位符合的在职账号，请先到“用户管理”设置岗位。'
}
onMounted(load)
</script>

<template>
  <section class="panel auto-rules" aria-label="自动办理规则">
    <div class="settings-head"><h2>自动办理规则</h2><span class="muted">已启用 {{ on }} / {{ rules.length }}</span></div>
    <p class="settings-lead">条件都满足的不经人直接办，差一条就留给人并写明原因。付款、改收款账号、选供应商、签约、收发货和验收不在这里，都要人办。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <details v-if="gaps.length" class="settings-fold" aria-label="还差什么">
      <summary>还差 {{ gaps.length }} 项，补上能再少用人</summary>
      <ul>
        <li v-for="gap in gaps" :key="gap.title">
          <router-link v-if="gap.link" :to="gap.link">{{ gap.title }}</router-link><span v-else>{{ gap.title }}</span>
          <span class="muted">（{{ gap.effect }}）</span>
        </li>
      </ul>
    </details>
    <p v-if="quick.length > 1"><el-button :loading="saving === 'all'" @click="enableAll">一次启用 {{ quick.length }} 条</el-button> <span class="muted">只有一个人符合岗位的，先给你看清单</span></p>
    <SettingRow v-for="rule in rules" :key="rule.name" :title="rule.label" :note="state(rule)" :help="rule.about" :warn="trouble(rule)">
      <el-button v-if="rule.enabled" text size="small" :aria-expanded="opened === rule.name" @click="open(rule, opened !== rule.name)">{{ opened === rule.name ? '收起' : '设置' }}</el-button>
      <input class="switch" type="checkbox" role="switch" :checked="rule.enabled" :disabled="Boolean(saving) || (!rule.enabled && !rule.candidates.length)" :aria-label="`启用${rule.label}`" @change="flip(rule, $event)" />
      <template v-if="opened === rule.name && forms[rule.name]" #below>
        <form class="rule-form" @submit.prevent="save(rule)">
          <label><span>{{ rule.actor_label }}</span>
            <select v-model="forms[rule.name]!.actor" required :aria-label="`${rule.label}：${rule.actor_label}`">
              <option value="">请选择</option>
              <option v-for="person in rule.candidates" :key="person.id" :value="person.id">{{ person.name }}</option>
            </select>
          </label>
          <template v-for="option in rule.options" :key="option.name">
            <label v-if="option.kind === 'bool'"><span>{{ option.label }}</span><input v-model="forms[rule.name]!.options[option.name]" class="switch" type="checkbox" role="switch" /></label>
            <label v-else><span>{{ option.label }}</span><input v-model="forms[rule.name]!.options[option.name]" class="auto-amount" type="text" inputmode="decimal" /></label>
          </template>
          <div><el-button size="small" @click="open(rule, false)">取消</el-button><el-button size="small" native-type="submit" type="primary" :loading="saving === rule.name">{{ rule.enabled ? '保存' : '启用' }}</el-button></div>
        </form>
      </template>
    </SettingRow>
  </section>
</template>

<style scoped>
.auto-rules ul { margin: 0 0 12px; padding-left: 20px; display: grid; gap: 4px; font-size: 13px; }
.auto-rules > p { font-size: 13px; }
.rule-form { display: grid; gap: 10px; margin-top: 8px; padding: 14px; border-radius: 8px; background: var(--brand-wash-2); font-size: 13px; }
.rule-form p { margin: 0; }
.rule-form label { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.rule-form label > select { width: 180px; }
.rule-form label > .auto-amount { width: 130px; text-align: right; }
.rule-form > div { display: flex; justify-content: flex-end; }
</style>
