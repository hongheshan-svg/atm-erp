<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'

const loading = ref(true)
const saving = ref(false)
const error = ref('')
const enabled = ref(false)
const botId = ref('')
const secret = ref('')
const saved = ref({ enabled: false, bot_id: '', secret_configured: false, connected: false, message: '', unbound: [] as string[] })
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
  botId.value = String(data.bot_id || '')
  secret.value = ''
}

async function load() {
  try {
    fill(await read('/core/wecom/bot/'))
  } catch (e) {
    error.value = message(e)
  } finally {
    loading.value = false
  }
}

/** 只更新连接状态，不动正在填写的内容。 */
async function refresh() {
  if (!saved.value.enabled) return
  try {
    saved.value = { ...saved.value, ...await read('/core/wecom/bot/') }
  } catch { /* 下次再看 */ }
}

async function save() {
  saving.value = true
  error.value = ''
  try {
    const body: Record<string, unknown> = { enabled: enabled.value, bot_id: botId.value.trim() }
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
      <li>在“用户管理”里给每个人填“企业微信 UserId”，再让每个人给机器人发一句“你好”。没发过消息的人收不到卡片。</li>
    </ol>
    <form class="bot-form" @submit.prevent="save">
      <label class="inline-check">
        <input v-model="enabled" type="checkbox" :disabled="loading || saving" />
        <span>启用聊天助手</span>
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
.steps { margin: 12px 0 0; padding-left: 20px; display: grid; gap: 4px; }
.status { flex: none; font-size: 13px; }
</style>
