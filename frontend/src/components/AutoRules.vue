<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

// 管理员决定哪些事在什么限额内不经人直接办，以及以谁的名义办；默认全部停用。
type Form = { enabled: boolean; actor: number | ''; options: Record<string, string | boolean> }
const rules = ref<Row[]>([])
const forms = ref<Record<string, Form>>({})
const gaps = ref<Row[]>([])
const error = ref('')
const saving = ref('')

async function load() {
  error.value = ''
  try {
    const result = await read('/business/auto-rules/')
    rules.value = result.rules
    gaps.value = result.gaps || []
    forms.value = Object.fromEntries(result.rules.map((row: Row) => [row.name, {
      enabled: row.enabled, actor: row.actor ?? '',
      options: Object.fromEntries(row.options.map((option: Row) => [option.name, option.value])),
    }]))
  } catch (e) { error.value = message(e) }
}

async function save(rule: Row) {
  if (saving.value) return
  const form = forms.value[rule.name]!
  saving.value = rule.name
  error.value = ''
  try {
    await write(`/business/auto-rules/${rule.name}/`, { enabled: form.enabled, actor: form.actor || null, options: form.options }, requestKey())
    ElMessage.success(form.enabled ? `${rule.label}已启用，从现在起新来的才自动办。` : `${rule.label}已停用。`)
    await load()
  } catch (e) { error.value = message(e) } finally { saving.value = '' }
}

// 除管理员外只有一个人符合岗位的规则可以一次全开；有几个人可选的要管理员自己定。
const quick = computed(() => rules.value.filter(rule => !rule.enabled && rule.suggested))
async function enableAll() {
  const list = quick.value
  const lines = list.map(rule => `${rule.label}：${rule.candidates.find((person: Row) => person.id === rule.suggested)?.name}${rule.options.filter((o: Row) => o.kind !== 'bool').map((o: Row) => `，${o.label} ${o.value}`).join('')}`)
  try {
    await ElMessageBox.confirm(`将按默认限额启用：${lines.join('；')}。从现在起新来的才自动办。`, '一次启用', { confirmButtonText: '全部启用', cancelButtonText: '取消' })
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

onMounted(load)
</script>

<template>
  <section class="panel auto-rules" aria-label="自动办理规则">
    <h2>自动办理规则</h2>
    <p class="muted">条件都满足的不经人直接办，差一条就留给人，并写明原因。每 5 分钟查一次，只办启用以后新来的。办的事记在所选人的名下，本人在工作台能看到。默认停用。付款、改收款账号、选供应商、签约、收发货和验收不在这里，都要人办。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <section v-if="gaps.length" class="gaps" aria-label="还差什么">
      <h3>还差这些，补上就能再少用人</h3>
      <ul>
        <li v-for="gap in gaps" :key="gap.title">
          <router-link v-if="gap.link" :to="gap.link">{{ gap.title }}</router-link><span v-else>{{ gap.title }}</span>
          <span class="muted">（{{ gap.effect }}）</span>
        </li>
      </ul>
    </section>
    <p v-if="quick.length > 1"><el-button :loading="saving === 'all'" @click="enableAll">一次启用 {{ quick.length }} 条</el-button> <span class="muted">只含除管理员外只有一个人符合岗位的规则，点了先给你看清单。</span></p>
    <article v-for="rule in rules" :key="rule.name">
      <h3>{{ rule.label }}</h3>
      <p class="muted">{{ rule.about }}</p>
      <el-alert v-if="rule.problem" :title="`没有运行：${rule.problem}。`" type="warning" :closable="false" show-icon />
      <form v-if="forms[rule.name]" @submit.prevent="save(rule)">
        <label><input v-model="forms[rule.name]!.enabled" type="checkbox" :aria-label="`启用${rule.label}`" />启用</label>
        <label>{{ rule.actor_label }}
          <select v-model="forms[rule.name]!.actor" :aria-label="`${rule.label}：${rule.actor_label}`">
            <option value="">请选择</option>
            <option v-for="person in rule.candidates" :key="person.id" :value="person.id">{{ person.name }}</option>
          </select>
        </label>
        <template v-for="option in rule.options" :key="option.name">
          <label v-if="option.kind === 'bool'"><input v-model="forms[rule.name]!.options[option.name]" type="checkbox" />{{ option.label }}</label>
          <label v-else>{{ option.label }}<input v-model="forms[rule.name]!.options[option.name]" class="auto-amount" type="text" inputmode="decimal" /></label>
        </template>
        <el-button native-type="submit" type="primary" :loading="saving === rule.name">保存</el-button>
      </form>
      <p v-if="!rule.candidates.length" class="muted">没有岗位符合的在职账号，请先到“用户管理”设置岗位。</p>
      <p v-if="rule.done || rule.left" class="muted">已自动办 {{ rule.done }} 件 · 留给人 {{ rule.left }} 件</p>
    </article>
  </section>
</template>

<style scoped>
.auto-rules article { border-top: 1px solid var(--surface-border); padding: 12px 0; }
.gaps ul { margin: 4px 0 12px; padding-left: 20px; display: grid; gap: 4px; font-size: 13px; }
.auto-rules h3 { margin: 0 0 4px; font-size: 15px; }
.auto-rules p { margin: 4px 0; font-size: 13px; }
.auto-rules form { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 20px; margin: 8px 0; }
.auto-rules label { display: inline-flex; align-items: center; gap: 8px; min-width: 0; }
.auto-rules label > select { flex: 0 1 180px; width: 180px; }
.auto-rules label > .auto-amount { flex: 0 0 110px; width: 110px; }
@media (min-width: 601px) { .auto-rules label { white-space: nowrap; } }
</style>
