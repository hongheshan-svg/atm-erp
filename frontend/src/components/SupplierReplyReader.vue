<script setup lang="ts">
import { ref, watch } from 'vue'
import { write } from '../api'
import { message, requestKey } from '../utils/request'
import { quantityText as qty } from '../utils/quantity'
import type { Row } from '../types'

// 粘贴供应商回复 → AI 抄录交期 → 程序对应到未到货明细 → 预填原来的跟进表单，由人保存。
const props = defineProps<{ supplier: Row | null; saved: number[]; initial?: string }>()
const emit = defineEmits<{ close: []; follow: [row: Row] }>()

const text = ref('')
const result = ref<Row | null>(null)
const busy = ref(false)
const error = ref('')
let generation = 0

watch(() => props.supplier?.supplier, () => {
  generation++
  text.value = props.initial || ''
  result.value = null
  error.value = ''
  busy.value = false
})

async function recognise() {
  if (busy.value || !props.supplier) return
  if (!text.value.trim()) { error.value = '请先粘贴供应商回复的文字。'; return }
  const current = ++generation
  busy.value = true
  error.value = ''
  result.value = null
  try {
    const data = await write('/business/purchases/read-reply/', { supplier: props.supplier.supplier, text: text.value.trim() }, requestKey())
    if (current === generation) result.value = data
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}
</script>

<template>
  <el-dialog :model-value="Boolean(supplier)" :title="`供应商回复 · ${supplier?.supplier_name || ''}`" width="min(640px, 94vw)" @close="emit('close')">
    <p class="muted reply-note">回复原文会发给 AI 服务商识别（长串号码先隐去），采购明细不会发出去。识别结果只用来预填，需要你逐条保存。</p>
    <textarea v-model="text" rows="6" maxlength="4000" aria-label="供应商回复内容" placeholder="把供应商在微信或邮件里回复的文字粘贴到这里" :disabled="busy" />
    <el-button type="primary" :loading="busy" @click="recognise">识别</el-button>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <div v-if="result" role="status">
      <el-alert v-for="alert in result.alerts" :key="alert" :title="alert" type="error" :closable="false" show-icon />
      <p v-if="!result.rows.length">没有对应上任何未到货明细，请在列表里手工登记。</p>
      <ul class="reply-rows">
        <li v-for="row in result.rows" :key="row.id">
          <strong>{{ row.purchase_code }} · {{ row.item_name }}</strong>
          <small>未到 {{ qty(row.open_quantity) }} {{ row.unit }} · 原交期 {{ row.due_date || '未设置' }}</small>
          <p>
            <template v-if="row.cannot_supply">供应商说无法供货</template>
            <template v-else-if="row.new_date">新交期 {{ row.new_date }}</template>
            <template v-else>没有确定的新交期</template>
          </p>
          <p class="reply-project">影响项目 {{ row.project_code }} · {{ row.project_name }}
            <template v-if="row.required_date">（需求日期 {{ row.required_date }}<span v-if="row.late" class="reply-risk">，赶不上</span>）</template>
          </p>
          <ul v-if="row.milestones.length">
            <li v-for="node in row.milestones" :key="`${node.title}-${node.due_date}`" :class="{ 'reply-risk': node.at_risk }">里程碑 {{ node.title }} {{ node.due_date }}{{ node.at_risk ? '，早于新交期' : '' }}</li>
          </ul>
          <ul v-if="row.warnings.length" class="reply-warn"><li v-for="warning in row.warnings" :key="warning">{{ warning }}</li></ul>
          <span v-if="saved.includes(row.id)">已保存</span>
          <el-button v-else size="small" @click="emit('follow', row)">填入跟进</el-button>
        </li>
      </ul>
      <template v-if="result.unmatched.length">
        <p>没对上的 {{ result.unmatched.length }} 条，请人工核对：</p>
        <ul class="reply-warn"><li v-for="(row, index) in result.unmatched" :key="index">{{ row.text }}：{{ row.reason }}</li></ul>
      </template>
    </div>
  </el-dialog>
</template>

<style scoped>
.reply-note { margin-top: 0; font-size: 13px; }
textarea { width: 100%; box-sizing: border-box; margin-bottom: 8px; }
.reply-rows { list-style: none; padding: 0; display: grid; gap: 10px; }
.reply-rows > li { border: 1px solid var(--surface-border); border-radius: 8px; padding: 10px 12px; overflow-wrap: anywhere; }
.reply-rows small { display: block; color: var(--ink-4); }
.reply-rows p { margin: 4px 0; font-size: 13px; }
.reply-rows ul { margin: 4px 0; padding-left: 18px; font-size: 13px; }
.reply-warn { color: var(--warn); }
.reply-risk { color: var(--risk); }
</style>
