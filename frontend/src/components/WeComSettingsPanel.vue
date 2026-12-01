<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'

const loading = ref(false)
const saving = ref(false)
const testing = ref(false)
const error = ref('')
const statusNote = ref('')

const form = ref({
  enabled: false,
  corp_id: '',
  agent_id: '',
  secret: '',
  base_url: '',
  secret_configured: false,
})

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await read('/core/wecom/settings/')
    form.value = {
      enabled: Boolean(data.enabled),
      corp_id: String(data.corp_id || ''),
      agent_id: String(data.agent_id || ''),
      secret: '',
      base_url: String(data.base_url || ''),
      secret_configured: Boolean(data.secret_configured),
    }
  } catch (e) {
    error.value = message(e)
  } finally {
    loading.value = false
  }
}

async function save(clearSecret = false) {
  saving.value = true
  error.value = ''
  statusNote.value = ''
  try {
    const body: Record<string, unknown> = {
      enabled: form.value.enabled,
      corp_id: form.value.corp_id.trim(),
      agent_id: form.value.agent_id.trim(),
      base_url: form.value.base_url.trim(),
    }
    if (clearSecret) {
      body.clear_secret = true
      body.enabled = false
    } else if (form.value.secret.trim()) {
      body.secret = form.value.secret.trim()
    }
    const res = await write('/core/wecom/settings/', body, requestKey())
    form.value.enabled = Boolean(res.enabled)
    form.value.corp_id = String(res.corp_id || '')
    form.value.agent_id = String(res.agent_id || '')
    form.value.base_url = String(res.base_url || '')
    form.value.secret_configured = Boolean(res.secret_configured)
    form.value.secret = ''
    ElMessage.success(clearSecret ? '已清除企业微信密钥并关闭集成。' : '企业微信集成配置已保存。')
  } catch (e) {
    error.value = message(e)
  } finally {
    saving.value = false
  }
}

async function sendTest() {
  testing.value = true
  error.value = ''
  statusNote.value = ''
  try {
    const res = await write('/core/wecom/test/', {}, requestKey())
    if (res.sent > 0) {
      statusNote.value = `测试卡片已发送至当前管理员的企业微信账号（共 ${res.sent} 人）。`
    } else if (res.reason === 'disabled') {
      statusNote.value = '尚未启用企业微信集成，请先完整配置并保存。'
    } else if (res.reason === 'no_targets') {
      statusNote.value = '当前管理员尚未在「用户管理」中绑定企业微信 UserId。'
    } else {
      error.value = `推送失败：${res.error || '未知错误'}`
    }
  } catch (e) {
    error.value = message(e)
  } finally {
    testing.value = false
  }
}

onMounted(load)
</script>

<template>
  <section class="panel wecom-panel" aria-label="企业微信集成配置">
    <header class="panel-heading">
      <div>
        <h2>企业微信集成（扫码登录与主动卡片推送）</h2>
        <p class="muted">
          配置企业微信自建应用后，员工可通过企业微信扫码免密登录 ERP，并在采购审批、换版改单、报销流转及工资发放时收到企微待办卡片。应用密钥加密存储，任何接口不回显明文。
        </p>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <el-alert v-if="statusNote" :title="statusNote" type="info" :closable="false" role="status" />
    <form class="wecom-form" @submit.prevent="save(false)">
      <label class="inline-check">
        <input v-model="form.enabled" type="checkbox" :disabled="loading || saving" />
        <span>启用企业微信扫码登录与消息推送</span>
      </label>
      <div class="wecom-grid">
        <label class="field">
          <span>企业 ID（CorpID）</span>
          <input v-model="form.corp_id" placeholder="如 ww1234567890abcdef" :disabled="loading || saving" />
        </label>
        <label class="field">
          <span>应用 AgentId</span>
          <input v-model="form.agent_id" placeholder="如 1000002" :disabled="loading || saving" />
        </label>
        <label class="field">
          <span>应用 Secret {{ form.secret_configured ? '（已加密保存，留空不修改）' : '' }}</span>
          <input
            v-model="form.secret"
            type="password"
            autocomplete="new-password"
            :placeholder="form.secret_configured ? '••••••••（留空保留现有密钥）' : '填写自建应用 Secret'"
            :disabled="loading || saving"
          />
        </label>
        <label class="field">
          <span>ERP 外部访问地址（用于企微卡片跳转与扫码回调）</span>
          <input v-model="form.base_url" placeholder="如 https://erp.example.com/erp" :disabled="loading || saving" />
        </label>
      </div>
      <div class="toolbar">
        <el-button type="primary" native-type="submit" :loading="saving">保存企业微信配置</el-button>
        <el-button :loading="testing" :disabled="!form.enabled || saving" @click="sendTest">发送测试卡片</el-button>
        <el-button v-if="form.secret_configured" text type="danger" :disabled="saving" @click="save(true)">清除密钥</el-button>
      </div>
    </form>
  </section>
</template>

<style scoped>
.wecom-panel { margin-top: 16px; }
.wecom-form { display: grid; gap: 14px; margin-top: 12px; }
.wecom-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
.field { display: grid; gap: 6px; font-size: 13px; }
</style>
