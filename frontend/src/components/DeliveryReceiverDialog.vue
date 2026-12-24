<script setup lang="ts">
import { reactive, ref } from 'vue'
import { write } from '../api'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

const props = defineProps<{ note: Row }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const items = [
  { key: 'receiver_company', label: '收货单位', limit: 150, required: true },
  { key: 'receiver_name', label: '收货人', limit: 80, required: true },
  { key: 'receiver_phone', label: '联系电话', limit: 50, required: false },
  { key: 'receiver_address', label: '收货地址', limit: 250, required: true },
]
const form = reactive<Record<string, string>>(Object.fromEntries(items.map(item => [item.key, String(props.note.receiver?.[item.key] || '')])))
const busy = ref(false)
const error = ref('')
let key = requestKey()

async function submit() {
  if (busy.value) return
  const missing = items.filter(item => item.required && !form[item.key]!.trim())
  if (missing.length) { error.value = `请填写${missing.map(item => item.label).join('、')}。`; return }
  busy.value = true; error.value = ''
  try {
    await write(`/business/delivery-notes/${props.note.id}/`, { ...form, expected_updated_at: props.note.updated_at }, key)
    emit('saved')
  } catch (e) {
    error.value = message(e)
    key = requestKey()
  } finally { busy.value = false }
}
</script>
<template>
  <el-dialog :model-value="true" :title="`收货信息 · ${note.code}`" width="min(560px, 94vw)" :close-on-click-modal="false" append-to-body @close="emit('close')">
    <form id="delivery-receiver" @submit.prevent="submit">
      <label v-for="item in items" :key="item.key" class="receiver-field">
        <span>{{ item.label }}<template v-if="!item.required">（选填）</template></span>
        <textarea v-if="item.key === 'receiver_address'" v-model="form[item.key]" rows="3" :maxlength="item.limit" :disabled="busy" />
        <input v-else v-model="form[item.key]" :maxlength="item.limit" :disabled="busy" />
      </label>
      <p class="muted">只改这张送货单，客户档案不变。同一项目下一批发货会自动带出这次填的。</p>
    </form>
    <el-alert v-if="error" type="error" :title="error" :closable="false" show-icon role="alert" />
    <template #footer>
      <el-button :disabled="busy" @click="emit('close')">取消</el-button>
      <el-button type="primary" native-type="submit" form="delivery-receiver" :loading="busy">保存</el-button>
    </template>
  </el-dialog>
</template>
<style scoped>
.receiver-field { display: grid; gap: 6px; margin-bottom: 14px; }
.receiver-field input, .receiver-field textarea { box-sizing: border-box; width: 100%; font: inherit; }
</style>
