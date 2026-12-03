<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

// 采购管控规则：二级审批金额线、付款前发票校验、长周期件预留。管理员修改，采购和财务可查看。
const form = ref<Row | null>(null)
const saving = ref(false)
const error = ref('')
async function load() {
  error.value = ''
  try {
    const data = await read('/business/procurement-rules/')
    form.value = { ...data, second_approval_amount: data.second_approval_amount ?? '' }
  } catch (e) { error.value = message(e) }
}
async function save() {
  if (!form.value) return
  saving.value = true
  try {
    const { second_approval_amount, invoice_match, invoice_tolerance, reserve_lead_days } = form.value
    const saved = await write('/business/procurement-rules/', { second_approval_amount, invoice_match, invoice_tolerance, reserve_lead_days }, requestKey())
    form.value = { ...saved, second_approval_amount: saved.second_approval_amount ?? '' }
    ElMessage.success('采购管控规则已保存。')
  } catch (e) { ElMessage.error(message(e)) }
  finally { saving.value = false }
}
onMounted(load)
</script>

<template>
  <section class="panel" aria-label="采购管控规则">
    <header class="panel-heading"><div><h2>采购管控规则</h2><p class="muted">保存后对之后的审批、付款和领料生效，修改留审计。{{ form && !form.editable ? '仅管理员可修改。' : '' }}</p></div></header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <form v-if="form" class="rules" @submit.prevent="save">
      <label><span>二级审批金额线（元）</span><input v-model="form.second_approval_amount" :disabled="!form.editable" inputmode="decimal" placeholder="留空为不启用" aria-label="二级审批金额线" /><small>采购单含税合计达到该金额：第一位审批人批准后仍待批准，须另一位经理（或管理员）终审。</small></label>
      <label><span>付款前发票校验</span><select v-model="form.invoice_match" :disabled="!form.editable" aria-label="付款前发票校验"><option v-for="(label, value) in form.match_modes" :key="value" :value="value">{{ label }}</option></select><small>结算付款对账时对照采购、收货、发票、已付（三单匹配）。「拦截」时付款不超过已开票金额加容差，预付款不受限。</small></label>
      <label><span>发票容差（元）</span><input v-model="form.invoice_tolerance" :disabled="!form.editable" inputmode="decimal" aria-label="发票容差" /><small>尾差、四舍五入允许的差额。</small></label>
      <label><span>长周期件预留（天）</span><input v-model.number="form.reserve_lead_days" :disabled="!form.editable" inputmode="numeric" aria-label="长周期件预留天数" /><small>物料采购周期不少于该天数时，其他项目已到货的部分只能由采购经理或经理挪用；0 为不启用。</small></label>
      <div v-if="form.editable"><el-button type="primary" native-type="submit" :loading="saving">保存规则</el-button></div>
    </form>
  </section>
</template>

<style scoped>
.rules { display: grid; gap: 14px; max-width: 720px; }
.rules label { display: grid; grid-template-columns: 180px minmax(0, 260px); gap: 4px 12px; align-items: center; }
.rules small { grid-column: 2 / span 1; color: var(--mute, #6b7280); font-size: 12px; }
@media (max-width: 600px) { .rules label { grid-template-columns: 1fr; } .rules small { grid-column: 1; } }
</style>
