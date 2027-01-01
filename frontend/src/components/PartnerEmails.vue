<script setup lang="ts">
import { ref } from 'vue'
import type { Command } from '../types'
import { download, write } from '../api'
import { supplierWriter } from '../session'
import { message, requestKey } from '../utils/request'
import { ElMessage } from 'element-plus'
import ActionDialog from './ActionDialog.vue'

// 从表格里复制“名称或编码、邮箱”两列，一次填好；有一行不对就都不保存。
const emit = defineEmits<{ changed: [] }>()
const command = ref<Command | null>(null)
function open() {
  command.value = {
    title: '批量填写邮箱',
    submitLabel: '保存邮箱',
    path: '/business/partners/emails/',
    notice: { type: 'info', text: '在 Excel 里选中“名称或编码”和“邮箱”两列，复制后粘贴到下面，一行一家。原来有邮箱的会换成新的；有一行不对就都不保存。' },
    fields: [{ key: 'rows', label: '名称或编码、邮箱', type: 'textarea', placeholder: '示例供应商\tsales@example.com' }],
    successNote: result => `改了 ${result.changed} 家${result.same ? `，${result.same} 家本来就是这个邮箱` : ''}。`,
  }
}
const opened = ref(false)
const busy = ref(false)
const error = ref('')
const plan = ref<{ changes: { code: string; name: string; values: Record<string, string> }[]; errors: string[]; total: number; token: string }>()
let key = ''
const base = '/business/partners/supplement-'
async function template(fmt: string) {
  try { await download(base + 'template/', '供应商缺项.' + fmt, { file_format: fmt }) }
  catch (e) { error.value = message(e) }
}
async function preview(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file || busy.value) return
  const data = new FormData()
  data.append('file', file)
  busy.value = true
  input.value = ''
  plan.value = undefined
  error.value = ''
  key = requestKey()
  try { plan.value = await write(base + 'preview/', data, requestKey()) }
  catch (e) { error.value = message(e) }
  finally { busy.value = false }
}
async function confirmFill() {
  if (!plan.value?.token || busy.value) return
  busy.value = true
  error.value = ''
  try {
    const result = await write(base + 'confirm/', { token: plan.value.token }, key)
    ElMessage.success('已补齐 ' + result.changed + ' 家供应商的缺项。')
    opened.value = false
    emit('changed')
  } catch (e) { error.value = message(e) }
  finally { busy.value = false }
}
</script>

<template>
  <div class="partner-emails">
    <el-button @click="open">批量填写邮箱</el-button>
    <el-button v-if="supplierWriter()" type="primary" plain @click="plan = undefined; error = ''; opened = true">批量补齐供应商资料</el-button>
    <el-dialog v-model="opened" title="批量补齐供应商资料" width="min(720px, 96vw)" :close-on-click-modal="false" :show-close="!busy" :close-on-press-escape="!busy" append-to-body>
      <p>下载可维护的在用供应商缺项，保留编码和单位名称，按文本补填电话、邮箱、税号。每次最多 1000 家。只填空白，不新增单位。</p>
      <el-button @click="template('xlsx')">下载缺项 Excel</el-button>
      <el-button @click="template('csv')">下载 CSV</el-button>
      <p><input type="file" :disabled="busy" aria-label="上传供应商补齐文件" accept=".xlsx,.csv" @change="preview"></p>
      <el-alert v-if="error" type="error" :closable="false" :title="error" />
      <template v-if="plan">
        <p>共 {{ plan.total }} 行，拟补齐 {{ plan.changes.length }} 家。补邮箱后，已开启的定时催票等规则可能在下次运行时发信。请核实收件人。</p>
        <div class="supplement-preview">
          <p v-for="problem in plan.errors" :key="problem" class="danger">{{ problem }}</p>
          <p v-for="row in plan.changes" :key="row.code">
            <strong>{{ row.code }} · {{ row.name }}</strong>
            <span v-for="(value, name) in row.values" :key="name"> · {{ name }} {{ value }}</span>
          </p>
        </div>
      </template>
      <template #footer>
        <el-button :disabled="busy" @click="opened = false">取消</el-button>
        <el-button type="primary" :disabled="!plan?.token" :loading="busy" @click="confirmFill">确认补齐</el-button>
      </template>
    </el-dialog>
    <ActionDialog :command="command" @close="command = null" @saved="emit('changed')" />
  </div>
</template>

<style scoped>
.partner-emails { margin-bottom: 10px; }
.supplement-preview { max-height: 38vh; overflow: auto; overflow-wrap: anywhere; }
.supplement-preview .danger { color: var(--el-color-danger); }
</style>
