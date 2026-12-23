<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { download, read, write } from '../api'
import { buyer } from '../modules/shared'
import { dateTimeText } from '../utils/datetime'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

// 客户和供应商来信：只列和 ERP 有关的。系统不按来信内容自动办事，由负责的人看过再处理。
const data = ref<Row | null>(null)
const folders = ref<Row[]>([])
const target = ref<Record<string, string>>({})
const handled = ref(false)
const busy = ref('')
const error = ref('')
let generation = 0
onBeforeUnmount(() => { generation++ })
const letters = computed<Row[]>(() => data.value?.results || [])

async function load() {
  const current = ++generation
  try {
    const found = await read('/business/mail/', handled.value ? { handled: 1 } : {})
    if (current === generation) data.value = found
  } catch (e) { if (current === generation && data.value) error.value = message(e) }
}
async function run(name: string, work: () => Promise<unknown>) {
  if (busy.value) return
  busy.value = name
  error.value = ''
  try { await work(); await load() } catch (e) { error.value = message(e) } finally { busy.value = '' }
}
const fetchNow = () => run('fetch', () => write('/business/mail/fetch/', {}, requestKey()))
const done = (row: Row) => run(`done:${row.id}`, () => write(`/business/mail/${row.id}/done/`, {}, requestKey()))
const save = (row: Row, index: number, name: string) => run('file', () => download(`/business/mail/${row.id}/attachments/${index}/`, name))
const place = (row: Row, index: number) => run('file', async () => {
  const folder = folders.value.find(item => String(item.id) === target.value[`${row.id}:${index}`])
  if (!folder) throw new Error('请先选择放进哪个目录。')
  const file = await write(`/business/mail/${row.id}/file/`, { folder: folder.id, attachment: index }, requestKey())
  ElMessage.success(`已放进“${folder.name}”：${file.message || file.status_label}`)
})
function toggle() { handled.value = !handled.value; void load() }

onMounted(async () => {
  await load()
  if (letters.value.some(row => row.attachments.length)) {
    const found = await read('/business/inbox/folders/').catch(() => null)
    folders.value = (found?.folders || []).filter((row: Row) => row.is_active)
  }
})
</script>

<template>
  <section v-if="data && (data.ready || data.count)" class="panel mail-box" aria-labelledby="mail-heading">
    <header>
      <h2 id="mail-heading">客户和供应商来信<template v-if="!handled && data.count">（{{ data.count }} 封要看）</template></h2>
      <div class="toolbar"><el-button text @click="toggle">{{ handled ? '看未处理的' : '看已处理的' }}</el-button><el-button v-if="data.ready" :loading="busy === 'fetch'" :disabled="!!busy" @click="fetchNow">现在收信</el-button></div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <p v-if="!letters.length" class="muted">{{ handled ? '还没有处理过的来信。' : '没有要看的来信。' }}</p>
    <ul>
      <li v-for="row in letters" :key="row.id">
        <p><strong>{{ row.partner_name }}</strong> · {{ row.subject || '（无标题）' }}<small>{{ row.sender }} · {{ dateTimeText(row.received_at) }}{{ row.automatic ? ' · 自动回复或退信' : '' }}{{ row.handled_by ? ` · ${row.handled_by}已处理` : '' }}</small></p>
        <p v-if="row.about" class="muted">回复的是：<router-link v-if="row.link" :to="row.link">{{ row.about }}</router-link><template v-else>{{ row.about }}</template></p>
        <p v-if="row.account_warning" class="mail-warn">信里提到更换收款账号。冒充供应商改账号很常见，请按档案里原来的电话打过去核实，再走收款账号变更。</p>
        <pre>{{ row.text || '（没有正文）' }}</pre>
        <details v-if="row.full !== row.text"><summary>查看包括往来原文的全文</summary><pre>{{ row.full }}</pre></details>
        <ul v-if="row.attachments.length" class="mail-files" aria-label="附件">
          <li v-for="(file, index) in row.attachments" :key="index">
            <el-button link type="primary" :disabled="!!busy" @click="save(row, Number(index), file.name)">{{ file.name }}</el-button>
            <template v-if="folders.length && !handled">
              <select v-model="target[`${row.id}:${index}`]" :aria-label="`${file.name} 放进哪个目录`"><option :value="undefined">选择收件目录</option><option v-for="item in folders" :key="item.id" :value="String(item.id)">{{ item.name }}</option></select>
              <el-button size="small" :disabled="!!busy || !target[`${row.id}:${index}`]" @click="place(row, Number(index))">放进去识别</el-button>
            </template>
          </li>
        </ul>
        <div v-if="!handled" class="toolbar">
          <router-link v-if="row.supplier && buyer()" class="el-button el-button--small" :to="{ path: '/purchases', query: { section: 'expedite', mail: String(row.id) } }">识别交期回复</router-link>
          <el-button size="small" :loading="busy === `done:${row.id}`" :disabled="!!busy" @click="done(row)">标为已处理</el-button>
        </div>
      </li>
    </ul>
    <p v-if="data.count > letters.length" class="muted">只列出最近 {{ letters.length }} 封。</p>
  </section>
</template>

<style scoped>
.mail-box { display: grid; gap: 10px; }
.mail-box header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
.mail-box h2, .mail-box p { margin: 0; }
.mail-box ul { display: grid; gap: 12px; margin: 0; padding: 0; list-style: none; }
.mail-box > ul > li { display: grid; gap: 6px; min-width: 0; padding-top: 12px; border-top: 1px solid var(--surface-border); }
.mail-box small { display: block; color: #64748b; overflow-wrap: anywhere; }
.mail-box pre { max-height: 240px; margin: 0; overflow: auto; font: inherit; white-space: pre-wrap; overflow-wrap: anywhere; }
.mail-files li { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-width: 0; }
.mail-files select { width: auto; max-width: 100%; }
.mail-warn { color: #a85d00; }
@media (max-width: 600px) { .mail-box .el-button { min-height: 40px; } }
</style>
