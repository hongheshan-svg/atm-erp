<script setup lang="ts">
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import type { Row } from '../types'
import { dateTimeText } from '../utils/datetime'
import { message, requestKey } from '../utils/request'

// 供应商收款账号改动：要另一位财务或管理员打档案里的电话核实后确认，之前一直用原账号。
const props = defineProps<{ revision: number }>()
const emit = defineEmits<{ changed: [] }>()
const rows = ref<Row[]>([])
const notes = ref<Record<number, string>>({})
const busy = ref(false)
const error = ref('')
let sequence = 0
async function load() {
  const current = ++sequence
  try {
    const data = await read('/business/partner-bank-changes/')
    if (current === sequence) rows.value = data.results
  } catch (e) { if (current === sequence) error.value = message(e) }
}
watch(() => props.revision, load, { immediate: true })
const account = (row: Row, side: string) => [row[`${side}_bank_name`], row[`${side}_bank_account`]].filter(Boolean).join(' ') || '（空）'
async function decide(row: Row, name: string, done: string) {
  if (busy.value) return
  const note = (notes.value[row.id] || '').trim()
  if (name !== 'cancel' && !note) { error.value = name === 'confirm' ? '请写明核实情况：打给谁、哪个号码、什么时候。' : '请写明驳回原因。'; return }
  busy.value = true
  error.value = ''
  try {
    await write(`/business/partner-bank-changes/${row.id}/${name}/`, note ? { note } : {}, requestKey())
    ElMessage.success(done)
    emit('changed')
  } catch (e) { error.value = message(e) }
  finally { busy.value = false; await load() }
}
</script>

<template>
  <section v-if="rows.length || error" class="panel bank-changes" aria-label="待核实的收款账号改动">
    <h2>待核实的供应商收款账号（{{ rows.length }}）</h2>
    <p class="muted">确认前系统仍使用原账号。请拨打档案里的电话核实，不要拨打通知、邮件或微信里写的号码。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <article v-for="row in rows" :key="row.id">
      <h3>{{ row.partner_name }}（{{ row.partner_code }}）</h3>
      <dl>
        <div><dt>原账号</dt><dd>{{ account(row, 'old') }}</dd></div>
        <div><dt>新账号</dt><dd><strong>{{ account(row, 'new') }}</strong></dd></div>
        <div><dt>档案电话</dt><dd>{{ [row.contact, row.phone].filter(Boolean).join(' ') || '档案里没有电话，请从合同或以往往来中找号码' }}</dd></div>
        <div><dt>登记</dt><dd>{{ row.requested_by }} · {{ dateTimeText(row.requested_at) }}</dd></div>
      </dl>
      <p v-if="row.first_account" class="bank-changes-warn">这是第一次填写账号，电话和账号是同一个人填的。请用合同、发票或以往单据上的号码核实。</p>
      <p v-if="row.phone_changed" class="bank-changes-warn">这个供应商的电话近 90 天内改过，请另找合同或以往单据上的号码核实。</p>
      <template v-if="row.can_decide">
        <label>核实情况或驳回原因<input v-model="notes[row.id]" maxlength="500" placeholder="如：7月3日打 0755-… 找财务王经理核实无误" :disabled="busy" /></label>
        <div class="toolbar"><el-button type="primary" :loading="busy" @click="decide(row, 'confirm', '新账号已生效。')">已核实，启用新账号</el-button><el-button :disabled="busy" @click="decide(row, 'reject', '已驳回，继续使用原账号。')">驳回</el-button></div>
      </template>
      <div v-else-if="row.can_cancel" class="toolbar"><span class="muted">等待另一位财务或管理员核实。</span><el-button :disabled="busy" @click="decide(row, 'cancel', '已撤回。')">撤回</el-button></div>
      <p v-else class="muted">等待财务或管理员核实。</p>
    </article>
  </section>
</template>

<style scoped>
.bank-changes { margin-bottom: 12px; }
.bank-changes article { padding: 12px 0; border-top: 1px solid var(--brand-line); }
.bank-changes h3 { margin: 0 0 6px; font-size: 15px; }
.bank-changes dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 6px 16px; margin: 0; }
.bank-changes dl div { display: flex; gap: 8px; }
.bank-changes dt { flex: none; color: #64748b; }
.bank-changes dd { margin: 0; overflow-wrap: anywhere; }
.bank-changes label { display: grid; gap: 4px; margin: 8px 0; font-size: 13px; }
.bank-changes-warn { color: #a85d00; }
@media (max-width: 600px) { .bank-changes .el-button { min-height: 40px; } }
</style>
