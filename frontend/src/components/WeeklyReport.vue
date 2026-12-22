<script setup lang="ts">
import { nextTick, ref } from 'vue'
import { read, write } from '../api'
import type { Row } from '../types'
import { message, requestKey } from '../utils/request'

// 周报：数字由系统计算，随时可复制；AI 只在管理员开启后改措辞。
const props = defineProps<{ scope: 'business' | 'project'; projectId?: number }>()
const title = props.scope === 'business' ? '经营周报' : '项目周报'
const open = ref(false)
const report = ref<Row | null>(null)
const busy = ref('')
const error = ref('')
const copied = ref('')
const text = ref<HTMLTextAreaElement>()
const params = () => ({ scope: props.scope, ...(props.projectId ? { project: props.projectId } : {}) })

async function run(name: string, work: () => Promise<Row>) {
  if (busy.value) return
  busy.value = name
  error.value = copied.value = ''
  try { report.value = await work() } catch (e) { error.value = message(e) } finally { busy.value = '' }
}
const load = () => run('load', () => read('/business/reports/weekly/', params()))
const polish = () => run('polish', () => write('/business/reports/weekly/', params(), requestKey()))
function show() {
  open.value = true
  report.value = null
  void load()
}
async function copy() {
  try {
    await navigator.clipboard.writeText(report.value!.text)
    copied.value = '已复制，可直接粘贴发送。'
  } catch {
    // 内网 http 访问时浏览器不给剪贴板权限：选中全文，让人手动复制。
    await nextTick()
    text.value?.select()
    copied.value = '没能自动复制，全文已选中，请按复制键或长按复制。'
  }
}
</script>

<template>
  <el-button @click="show">{{ title }}</el-button>
  <el-dialog v-model="open" :title="title" width="min(680px, 94vw)" append-to-body>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <p v-if="busy === 'load'" role="status">正在汇总…</p>
    <template v-if="report">
      <el-alert v-if="report.ai.note" :title="report.ai.note" :type="report.ai.used ? 'success' : 'warning'" :closable="false" role="status" />
      <textarea ref="text" class="weekly-text" readonly :value="report.text" :aria-label="`${title}全文`" rows="18" />
      <p v-if="report.ai.available" class="muted">AI 润色会把周报内容（项目名称、客户名称、金额、日期）发给{{ report.ai.provider }}；名称先换成代号再发送，金额和日期照原样发送。</p>
      <p v-if="copied" role="status">{{ copied }}</p>
    </template>
    <template #footer>
      <div class="weekly-actions">
        <el-button v-if="report?.ai.available" :loading="busy === 'polish'" :disabled="!!busy" @click="polish">AI 润色</el-button>
        <el-button v-if="report?.ai.used" :disabled="!!busy" @click="load">看原稿</el-button>
        <el-button type="primary" :disabled="!report || !!busy" @click="copy">复制全文</el-button>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.weekly-text { width: 100%; box-sizing: border-box; margin: 8px 0; padding: 10px 12px; border: 1px solid var(--field-line); border-radius: 8px; font: inherit; line-height: 1.7; resize: vertical; max-height: 55vh; }
.weekly-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; }
.weekly-actions :deep(.el-button) { margin: 0; }
</style>
