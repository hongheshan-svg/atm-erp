<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

const loading = ref(true)
const saving = ref(false)
const error = ref('')
const enabled = ref(false)
const botId = ref('')
const reports = ref(false)
const secret = ref('')
const saved = ref({ enabled: false, bot_id: '', secret_configured: false, connected: false, message: '', unbound: [] as string[] })
const waiting = ref<Row[]>([])
const unbound = ref<Row[]>([])
const chosen = ref<Record<string, number | ''>>({})
const binding = ref('')
let timer: ReturnType<typeof setInterval> | undefined

const status = computed(() => {
  if (!saved.value.enabled) return '未启用'
  if (saved.value.connected) return '已连上'
  return saved.value.message || '正在连接，最多等一分钟'
})
const people = computed(() => {
  const names = saved.value.unbound
  return names.length > 8 ? `${names.slice(0, 8).join('、')} 等 ${names.length} 人` : names.join('、')
})

function fill(data: Record<string, any>) {
  saved.value = { ...saved.value, ...data }
  enabled.value = Boolean(data.enabled)
  reports.value = Boolean(data.reports)
  botId.value = String(data.bot_id || '')
  secret.value = ''
}

async function load() {
  try {
    fill(await read('/core/wecom/bot/'))
    await loadWaiting()
  } catch (e) {
    error.value = message(e)
  } finally {
    loading.value = false
  }
}

/** 给机器人发过话、还没绑定的人；已经选好的不冲掉。 */
async function loadWaiting() {
  if (!saved.value.enabled) return
  try {
    const result = await read('/business/chat/bindings/')
    waiting.value = result.waiting
    unbound.value = result.people
    chosen.value = Object.fromEntries(result.waiting.map((row: Row) => [row.account, chosen.value[row.account] || row.suggested || '']))
  } catch { /* 下次再看 */ }
}

async function bind(row: Row) {
  if (binding.value) return
  binding.value = row.account
  error.value = ''
  try {
    await write('/business/chat/bindings/', { account: row.account, user: chosen.value[row.account] }, requestKey())
    ElMessage.success('已绑定，会在企业微信里通知本人。')
    await refresh()
  } catch (e) { error.value = message(e) } finally { binding.value = '' }
}

/** 只更新连接状态，不动正在填写的内容。 */
async function refresh() {
  if (!saved.value.enabled) return
  try {
    saved.value = { ...saved.value, ...await read('/core/wecom/bot/') }
  } catch { /* 下次再看 */ }
  await loadWaiting()
}

async function save() {
  saving.value = true
  error.value = ''
  try {
    const body: Record<string, unknown> = { enabled: enabled.value, bot_id: botId.value.trim(), reports: reports.value }
    if (secret.value.trim()) body.secret = secret.value.trim()
    fill(await write('/core/wecom/bot/', body, requestKey()))
    ElMessage.success('聊天助手设置已保存。')
  } catch (e) {
    error.value = message(e)
  } finally {
    saving.value = false
  }
}

onMounted(() => { void load(); timer = setInterval(refresh, 10_000) })
onBeforeUnmount(() => clearInterval(timer))
</script>

<template>
  <section class="panel bot-panel" aria-label="企业微信聊天助手">
    <header class="panel-heading">
      <div>
        <h2>企业微信聊天助手</h2>
        <p class="muted">
          员工在企业微信里说一句话、拍张照片或点一下按钮，就能记工时、报完成、请假、领料、报销、收货和审批，不用登录系统。付款、改收款账号和工资不在聊天里办。
        </p>
      </div>
      <span class="status" role="status">{{ status }}</span>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <ol class="muted steps">
      <li>在企业微信客户端打开“工作台 → 智能机器人”，新建一个机器人，选“API 模式”里的“使用长连接”。</li>
      <li>把机器人 ID 和密钥（Secret）填在下面，勾选启用并保存。</li>
      <li>让每个人给机器人发自己的姓名，再在这里逐个核对、点“绑定”。绑定后对方也能扫码登录，请认准是本人。</li>
    </ol>
    <section v-if="waiting.length" class="waiting" aria-label="等待绑定">
      <h3>等待绑定（{{ waiting.length }}）</h3>
      <div v-for="row in waiting" :key="row.account" class="waiting-row">
        <span>对方自称“{{ row.said || '没有写姓名' }}”，账号 {{ row.account }}</span>
        <select v-model="chosen[row.account]" :aria-label="`${row.account} 是谁`">
          <option value="">请选择</option>
          <option v-for="person in unbound" :key="person.id" :value="person.id">{{ person.name }}</option>
        </select>
        <el-button :disabled="!chosen[row.account]" :loading="binding === row.account" @click="bind(row)">绑定</el-button>
      </div>
    </section>
    <form class="bot-form" @submit.prevent="save">
      <label class="inline-check">
        <input v-model="enabled" type="checkbox" :disabled="loading || saving" />
        <span>启用聊天助手</span>
      </label>
      <label class="inline-check">
        <input v-model="reports" type="checkbox" :disabled="loading || saving" />
        <span>自动发日报、周报、月报（含签约、回款、付款金额，会留在个人聊天记录里，发出后收不回来）</span>
      </label>
      <div class="bot-grid">
        <label class="field">
          <span>机器人 ID</span>
          <input v-model="botId" :disabled="loading || saving" />
        </label>
        <label class="field">
          <span>机器人密钥{{ saved.secret_configured ? '（已保存，留空不修改）' : '' }}</span>
          <input v-model="secret" type="password" autocomplete="new-password" :disabled="loading || saving" />
        </label>
      </div>
      <p v-if="people" class="muted">还没绑定企业微信：{{ people }}</p>
      <div class="toolbar">
        <el-button type="primary" native-type="submit" :disabled="loading" :loading="saving">保存聊天助手设置</el-button>
      </div>
    </form>
  </section>
</template>

<style scoped>
.bot-panel { margin-top: 16px; }
.bot-form { display: grid; gap: 14px; margin-top: 12px; }
.bot-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
.field { display: grid; gap: 6px; font-size: 13px; }
.waiting h3 { margin: 14px 0 6px; font-size: 15px; }
.waiting-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; padding: 6px 0; font-size: 13px; overflow-wrap: anywhere; }
.waiting-row > select { flex: 0 1 180px; width: 180px; }
.steps { margin: 12px 0 0; padding-left: 20px; display: grid; gap: 4px; }
.status { flex: none; font-size: 13px; }
</style>
