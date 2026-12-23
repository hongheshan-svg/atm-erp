<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'

// 公司发件邮箱：岗位助手发催货、确认验收邮件时用；授权码只写不读。
const busy = ref('')
const error = ref('')
const note = ref('')
const form = ref({ enabled: false, host: '', port: 465, security: 'ssl', address: '', sender: '', password: '', receive: false, imap_host: '', imap_port: 993 })
const configured = ref(false)

function show(data: Record<string, any>) {
  form.value = {
    enabled: Boolean(data.enabled), host: data.host || '', port: Number(data.port) || 465, security: data.security || 'ssl',
    address: data.address || '', sender: data.sender || '', password: '',
    receive: Boolean(data.receive), imap_host: data.imap_host || '', imap_port: Number(data.imap_port) || 993,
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
  ElMessage.success('公司邮箱已保存。')
})
const test = () => act('test', async () => {
  const result = await write('/core/mail/test/', {}, requestKey())
  if (result.sent) note.value = result.detail
  else error.value = result.detail
})

onMounted(load)
</script>

<template>
  <section class="panel mail-panel" aria-label="公司邮箱">
    <h2>公司邮箱</h2>
    <p class="muted">岗位助手用它给供应商发催货邮件、给客户发确认验收邮件，收件人取“基础资料 → 客户与供应商”里的邮箱。邮件不涉及付款和账号。授权码加密保存，不会显示。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <el-alert v-if="note" :title="note" type="success" :closable="false" role="status" />
    <form @submit.prevent="save">
      <label class="inline-check"><input v-model="form.enabled" type="checkbox" /><span>用它发信</span></label>
      <div class="mail-grid">
        <label><span>发件服务器（SMTP）</span><input v-model="form.host" placeholder="如 smtp.exmail.qq.com" /></label>
        <label><span>加密方式</span><select v-model="form.security"><option value="ssl">SSL（常用端口 465）</option><option value="starttls">STARTTLS（常用端口 587）</option></select></label>
        <label><span>端口</span><input v-model.number="form.port" type="number" min="1" max="65535" /></label>
        <label><span>发件邮箱</span><input v-model="form.address" type="email" autocomplete="off" /></label>
        <label><span>发件人名称</span><input v-model="form.sender" placeholder="如 公司名称采购部" /></label>
        <label><span>授权码{{ configured ? '（已保存，留空不修改）' : '' }}</span><input v-model="form.password" type="password" autocomplete="new-password" /></label>
      </div>
      <label class="inline-check"><input v-model="form.receive" type="checkbox" /><span>收客户和供应商的来信</span></label>
      <div v-if="form.receive" class="mail-grid">
        <label><span>收信服务器（IMAP，SSL）</span><input v-model="form.imap_host" placeholder="如 imap.exmail.qq.com" /></label>
        <label><span>端口</span><input v-model.number="form.imap_port" type="number" min="1" max="65535" /></label>
      </div>
      <p v-if="form.receive" class="muted">用上面同一个邮箱和授权码，要先在邮箱设置里开启 IMAP。从开启时起收新信，每 5 分钟一次；只保存回复系统的信和档案里往来单位的来信，其他信只看信头、不保存。邮箱里的信不会改动。来信列在工作台，由采购或销售看过再处理，系统不按来信内容自动办事。</p>
      <div class="toolbar">
        <el-button type="primary" native-type="submit" :loading="busy === 'save'" :disabled="Boolean(busy)">保存</el-button>
        <el-button :loading="busy === 'test'" :disabled="Boolean(busy) || !configured" @click="test">测试收发</el-button>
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
