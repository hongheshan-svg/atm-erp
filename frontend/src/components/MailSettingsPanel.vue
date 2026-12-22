<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'

// 公司发件邮箱：岗位助手发催货、确认验收邮件时用；授权码只写不读。
const busy = ref('')
const error = ref('')
const note = ref('')
const form = ref({ enabled: false, host: '', port: 465, security: 'ssl', address: '', sender: '', password: '' })
const configured = ref(false)

function show(data: Record<string, any>) {
  form.value = {
    enabled: Boolean(data.enabled), host: data.host || '', port: Number(data.port) || 465, security: data.security || 'ssl',
    address: data.address || '', sender: data.sender || '', password: '',
  }
  configured.value = Boolean(data.password_configured)
}

async function act(name: string, run: () => Promise<void>) {
  busy.value = name
  error.value = note.value = ''
  try { await run() } catch (e) { error.value = message(e) } finally { busy.value = '' }
}

const load = () => act('load', async () => show(await read('/core/mail/settings/')))
const save = () => act('save', async () => {
  const { password, ...body } = form.value
  show(await write('/core/mail/settings/', password.trim() ? { ...body, password: password.trim() } : body, requestKey()))
  ElMessage.success('发件邮箱已保存。')
})
const test = () => act('test', async () => {
  const result = await write('/core/mail/test/', {}, requestKey())
  if (result.sent) note.value = result.detail
  else error.value = result.detail
})

onMounted(load)
</script>

<template>
  <section class="panel mail-panel" aria-label="公司发件邮箱">
    <h2>公司发件邮箱</h2>
    <p class="muted">岗位助手用它给供应商发催货邮件、给客户发确认验收邮件，收件人取“基础资料 → 客户与供应商”里的邮箱。邮件不涉及付款和账号。授权码加密保存，不会显示。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <el-alert v-if="note" :title="note" type="success" :closable="false" role="status" />
    <form @submit.prevent="save">
      <label class="inline-check"><input v-model="form.enabled" type="checkbox" /><span>启用</span></label>
      <div class="mail-grid">
        <label><span>发件服务器（SMTP）</span><input v-model="form.host" placeholder="如 smtp.exmail.qq.com" /></label>
        <label><span>加密方式</span><select v-model="form.security"><option value="ssl">SSL（常用端口 465）</option><option value="starttls">STARTTLS（常用端口 587）</option></select></label>
        <label><span>端口</span><input v-model.number="form.port" type="number" min="1" max="65535" /></label>
        <label><span>发件邮箱</span><input v-model="form.address" type="email" autocomplete="off" /></label>
        <label><span>发件人名称</span><input v-model="form.sender" placeholder="如 公司名称采购部" /></label>
        <label><span>授权码{{ configured ? '（已保存，留空不修改）' : '' }}</span><input v-model="form.password" type="password" autocomplete="new-password" /></label>
      </div>
      <div class="toolbar">
        <el-button type="primary" native-type="submit" :loading="busy === 'save'" :disabled="Boolean(busy)">保存</el-button>
        <el-button :loading="busy === 'test'" :disabled="Boolean(busy) || !configured" @click="test">发测试邮件给自己</el-button>
      </div>
    </form>
  </section>
</template>

<style scoped>
.mail-panel { margin-top: 16px; }
.mail-panel form { display: grid; gap: 14px; margin-top: 12px; }
.mail-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(240px, 100%), 1fr)); gap: 12px; }
.mail-grid label { display: grid; gap: 6px; font-size: 13px; min-width: 0; }
</style>
