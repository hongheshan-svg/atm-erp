<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { read, write } from '../api'
import { dateTimeText } from '../utils/datetime'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'
import SettingRow from './SettingRow.vue'

// 管理员开关岗位助手，负责人由系统按岗位定；这里看运行情况和采用数量；看不到建议内容，也不能替负责人确认。
const agents = ref<Row[]>([])
const error = ref('')
const saving = ref('')
const opened = ref('')
const MAIL = '从下一个工作日 8:30 起自动查和办，会给客户、供应商发邮件，发出后收不回来。'

async function load() {
  error.value = ''
  try { agents.value = (await read('/business/agents/settings/')).agents } catch (e) { error.value = message(e) }
}
async function agreed(text: string, title: string, button: string) {
  try {
    await ElMessageBox.confirm(text, title, { confirmButtonText: button, cancelButtonText: '取消', customStyle: { whiteSpace: 'pre-line' } })
    return true
  } catch { return false }
}

// 开关即时生效；取消或失败时开关退回原来的位置。
async function change(agent: Row, name: 'enabled' | 'auto', event: Event) {
  const box = event.target as HTMLInputElement
  const values = { enabled: agent.enabled, auto: agent.auto, [name]: box.checked }
  const starts = values.enabled && values.auto && box.checked
  if (saving.value || (starts && !(await agreed(`${agent.people.join('、')}\n\n${MAIL}`, `启用${agent.label}`, '启用')))) { box.checked = agent[name]; return }
  saving.value = agent.name
  error.value = ''
  try {
    await write(`/business/agents/settings/${agent.name}/`, values, requestKey())
    ElMessage.success(!values.enabled ? `${agent.label}已停用。` : name === 'enabled' ? `${agent.label}已启用。` : values.auto ? '改为自动办理。' : '改为只提醒。')
    await load()
  } catch (e) { error.value = message(e); box.checked = agent[name] } finally { saving.value = '' }
}

const ready = computed(() => agents.value.filter(row => !row.enabled && row.owner))
async function enableAll() {
  const lines = ready.value.map(row => `${row.label}：${row.people.join('、')}${row.auto ? '' : '（只提醒）'}`)
  if (!(await agreed(`${lines.join('\n')}\n\n${MAIL}`, `启用 ${lines.length} 个助手`, '全部启用'))) return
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
  if (agent.people.length < 2) return '一个人跟全部'
  return `${agent.name === 'purchasing' ? '各跟自己下的采购单；没有归属的' : ''}同岗位共用，自动办时用${agent.owner_name}的账号`
}
const work = (agent: Row) => String(agent.about || '').split('留给人：').map(part => part.replace('直接办：', '').trim())
function state(agent: Row) {
  if (!agent.enabled) return work(agent)[0]
  return `${agent.people.join('、')} · ${agent.auto ? `自动处理（含提醒）${agent.stats.auto} 件` : '只提醒'}${agent.stats.open ? ` · ${agent.stats.open} 件待处理` : ''}`
}
const trouble = (agent: Row) => agent.problem ? `${agent.enabled ? '已停止运行' : '还不能启用'}：${agent.problem}。请到“用户管理”设置岗位。` : agent.gap

onMounted(load)
</script>

<template>
  <section class="panel agent-settings" aria-label="岗位助手">
    <div class="settings-head"><h2>岗位助手</h2><el-button v-if="ready.length" type="primary" :loading="saving === 'all'" :disabled="Boolean(saving)" @click="enableAll">一键启用 {{ ready.length }} 个助手</el-button></div>
    <p class="settings-lead">每个工作日早上 8:30 替同岗位的人查一遍该办的事，跟钱无关的直接办完。不会发起新的付款、催款、审批、改收款账号、发工资或签合同。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <SettingRow v-for="agent in agents" :key="agent.name" :title="agent.label" :note="state(agent)" :warn="trouble(agent)">
      <el-button text size="small" :aria-expanded="opened === agent.name" @click="opened = opened === agent.name ? '' : agent.name">{{ opened === agent.name ? '收起' : '详情' }}</el-button>
      <input class="switch" type="checkbox" role="switch" :checked="agent.enabled" :disabled="Boolean(saving) || (!agent.enabled && !agent.owner)" :aria-label="`启用${agent.label}`" @change="change(agent, 'enabled', $event)" />
      <template v-if="opened === agent.name" #below>
        <dl class="agent-detail">
          <template v-if="agent.enabled"><dt>直接办</dt><dd>{{ work(agent)[0] }}</dd></template>
          <template v-if="work(agent)[1]"><dt>留给人</dt><dd>{{ work(agent)[1] }}</dd></template>
          <template v-if="agent.owner"><dt>谁来跟</dt><dd>{{ agent.people.join('、') }}，{{ duty(agent) }}</dd></template>
          <dt>自动办理</dt><dd><label><input class="switch" type="checkbox" role="switch" :checked="agent.auto" :disabled="Boolean(saving)" :aria-label="`${agent.label}自动办理`" @change="change(agent, 'auto', $event)" />{{ agent.auto ? '直接办完' : '只提醒，由人办' }}</label></dd>
          <dt>效果</dt><dd>自动处理 {{ agent.stats.auto }}（含提醒） · 已采用 {{ agent.stats.adopted }} · 改后采用 {{ agent.stats.edited }} · 不用处理 {{ agent.stats.dismissed }} · 待处理 {{ agent.stats.open }}<span v-if="agent.blocked">（其中 {{ agent.blocked }} 件自动处理受阻）</span></dd>
          <template v-if="Object.keys(agent.outcomes || {}).length"><dt>自动处理明细</dt><dd><span v-for="(count, name) in agent.outcomes" :key="name">{{ name }} {{ count }} 项 · </span>按处理次数统计，含历史记录。邮件提交不代表已送达。</dd></template>
          <dt>上次运行</dt><dd>{{ agent.last_run ? `${dateTimeText(agent.last_run.finished_at)}，${agent.last_run.error || `查到 ${agent.last_run.count} 条`}` : '还没有运行过' }}</dd>
        </dl>
      </template>
    </SettingRow>
  </section>
</template>

<style scoped>
.agent-detail { display: grid; grid-template-columns: 72px minmax(0, 1fr); gap: 8px 12px; margin: 8px 0 0; padding: 12px 14px; border-radius: 8px; background: var(--brand-wash-2); font-size: 13px; line-height: 1.6; }
.agent-detail dt { color: var(--ink-4); }
.agent-detail dd { margin: 0; }
.agent-detail label { display: inline-flex; align-items: center; gap: 10px; }
</style>
