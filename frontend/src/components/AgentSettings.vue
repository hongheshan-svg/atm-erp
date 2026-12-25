<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { read, write } from '../api'
import { dateTimeText } from '../utils/datetime'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

// 管理员启用岗位助手，负责人由系统按岗位定；这里看运行情况和采用数量；看不到建议内容，也不能替负责人确认。
const agents = ref<Row[]>([])
const forms = ref<Record<string, { enabled: boolean; auto: boolean }>>({})
const error = ref('')
const saving = ref('')

async function load() {
  error.value = ''
  try {
    const result = await read('/business/agents/settings/')
    agents.value = result.agents
    forms.value = Object.fromEntries(result.agents.map((row: Row) => [row.name, { enabled: row.enabled, auto: row.auto ?? true }]))
  } catch (e) { error.value = message(e) }
}

async function save(agent: Row) {
  if (saving.value) return
  const form = forms.value[agent.name]!
  saving.value = agent.name
  error.value = ''
  try {
    await write(`/business/agents/settings/${agent.name}/`, { enabled: form.enabled, auto: form.auto }, requestKey())
    ElMessage.success(form.enabled ? `${agent.label}已启用。` : `${agent.label}已停用。`)
    await load()
  } catch (e) { error.value = message(e) } finally { saving.value = '' }
}

const off = computed(() => agents.value.filter(row => !row.enabled))
const ready = computed(() => off.value.filter(row => row.owner))
async function enableAll() {
  const lines = ready.value.map(row => `${row.label}：${row.people.join('、')}${row.auto ? '' : '（只提醒）'}`)
  try {
    await ElMessageBox.confirm(`将启用 ${lines.join('；')}。从下一个工作日 8:30 起自动查和办，会给客户、供应商发邮件，发出后收不回来。`, '一键启用', { confirmButtonText: '全部启用', cancelButtonText: '取消' })
  } catch { return }
  saving.value = 'all'
  error.value = ''
  try {
    const result = await write('/business/agents/settings/', {}, requestKey())
    ElMessage.success(`已启用 ${result.enabled.length} 个助手。`)
    await load()
  } catch (e) { error.value = message(e) } finally { saving.value = '' }
}

// 几个人怎么分：各管各的单据，剩下的归兜底的人或同岗位共用。
function duty(agent: Row) {
  if (agent.split) return `各跟自己负责的单据；负责人不在岗的归${agent.owner_name}`
  if (agent.people.length < 2) return '全部由他跟'
  return `${agent.name === 'purchasing' ? '各跟自己下的采购单；没有归属的' : ''}同岗位共用，自动办时用${agent.owner_name}的账号`
}

onMounted(load)
</script>

<template>
  <section class="panel agent-settings" aria-label="岗位助手">
    <h2>岗位助手</h2>
    <p class="muted">每个助手每天替负责人查一遍该办的事，和钱无关的直接办完，银行已经收付的登记入账，办了什么在负责人的工作台上能看到。工作日早上 8:30 以后自动查，负责人不用打开系统；新启用或改过设置的，从下一个工作日开始。不用选负责人：同岗位的每个人都有助手，谁的单据归谁跟；没有归属的，同岗位的人都能看到，谁先处理算谁的；离职或换岗后自动转给别人。默认停用。助手不会发起新的付款、催款、审批、改收款账号、发工资或签合同；办事时用负责人本人的账号和权限。限额内的小额采购和报销要自动批准，在下面的“自动办理规则”里另外开。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <p v-if="ready.length"><el-button type="primary" :loading="saving === 'all'" :disabled="Boolean(saving)" @click="enableAll">一键启用 {{ ready.length }} 个助手</el-button></p>
    <article v-for="agent in agents" :key="agent.name">
      <h3>{{ agent.label }}</h3>
      <p v-if="agent.about" class="muted">{{ agent.about }}</p>
      <el-alert v-if="agent.problem" :title="`${agent.enabled ? '已停止运行' : '还不能启用'}：${agent.problem}。请到“用户管理”设置岗位${agent.enabled ? '，设好后自动恢复' : ''}。`" type="warning" :closable="false" show-icon />
      <form v-if="forms[agent.name]" @submit.prevent="save(agent)">
        <label class="agent-switch"><input v-model="forms[agent.name]!.enabled" type="checkbox" :aria-label="`启用${agent.label}`" />启用</label>
        <label class="agent-switch"><input v-model="forms[agent.name]!.auto" type="checkbox" :aria-label="`${agent.label}自动办理`" />自动办理（关掉就只提醒）</label>
        <el-button native-type="submit" type="primary" :loading="saving === agent.name">保存</el-button>
      </form>
      <p v-if="agent.owner">{{ agent.people.join('、') }}<span class="muted">，{{ duty(agent) }}</span></p>
      <el-alert v-if="agent.gap" :title="agent.gap" type="warning" :closable="false" show-icon />
      <p class="muted agent-stats">
        <template v-if="agent.last_run">上次运行 {{ dateTimeText(agent.last_run.finished_at) }}，{{ agent.last_run.error || `查到 ${agent.last_run.count} 条` }}。</template>
        <template v-else>还没有运行过。</template>
        自动办了 {{ agent.stats.auto }} · 已采用 {{ agent.stats.adopted }} · 改后采用 {{ agent.stats.edited }} · 不用处理 {{ agent.stats.dismissed }} · 待处理 {{ agent.stats.open }}
      </p>
    </article>
  </section>
</template>

<style scoped>
.agent-settings article { border-top: 1px solid var(--surface-border); padding: 12px 0; }
.agent-settings h3 { margin: 0 0 4px; font-size: 15px; }
.agent-settings p { margin: 4px 0; font-size: 13px; }
.agent-settings form { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 20px; margin: 8px 0; }
.agent-settings label { display: inline-flex; align-items: center; gap: 8px; min-width: 0; }
</style>
