<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { can, salesAdmin, user } from '../session'
import type { Row } from '../types'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'
import { shrinkPhoto } from '../utils/photo'

// 客户技术要求整理 + 类似项目。AI 只整理文字；人确认后走“编辑销售 / 修改需求说明”原接口保存。
const LIMIT = 20000
const props = defineProps<{ sale: Row }>()
const emit = defineEmits<{ saved: [] }>()
const allowed = computed(() => props.sale.status !== 'cancelled' && (salesAdmin() || (can(['sales_manager']) && props.sale.manager === user.value?.id)))
const open = ref(false)
const status = ref<Row | null>(null)
const text = ref('')
const file = ref<File | null>(null)
const result = ref<Row | null>(null)
const draft = ref('')
const acknowledged = ref(false)
const keywords = ref('')
const similar = ref<Row | null>(null)
const busy = ref(false)
const error = ref('')
let generation = 0
let saveAttempt: { body: string; key: string } | null = null
onBeforeUnmount(() => { generation++ })
const base = () => `/business/sales/${props.sale.id}/`

function toggle() {
  open.value = !open.value
  if (open.value && !status.value) read(`${base()}read-requirements/`).then(value => { status.value = value }).catch(e => { error.value = message(e) })
}
async function run(work: (current: number) => Promise<void>) {
  if (busy.value) return
  const current = ++generation
  busy.value = true
  error.value = ''
  try { await work(current) } catch (e) { if (current === generation) error.value = message(e) } finally { if (current === generation) busy.value = false }
}
function chooseFile(event: Event) {
  file.value = (event.target as HTMLInputElement).files?.[0] || null
}
const organise = () => run(async current => {
  const body = new FormData()
  if (file.value) body.append('file', await shrinkPhoto(file.value))
  else body.append('text', text.value.trim())
  const value = await write(`${base()}read-requirements/`, body, requestKey())
  if (current !== generation) return
  result.value = {
    ...value,
    items: value.items.map((item: Row) => ({ ...item, keep: !item.warning })),
    questions: value.questions.map((item: Row) => ({ ...item, keep: true })),
  }
  draft.value = ''
  similar.value = null
  keywords.value = value.keywords.join(' ')
})
function compose() {
  const items = result.value!.items.filter((item: Row) => item.keep)
  const questions = result.value!.questions.filter((item: Row) => item.keep)
  draft.value = [
    items.length ? `【客户技术要求】\n${items.map((item: Row) => `- ${item.label}：${item.requirement}${item.quote ? `（原文：${item.quote}）` : ''}`).join('\n')}` : '',
    questions.length ? `【要问客户的问题】\n${questions.map((item: Row) => `- ${item.question}`).join('\n')}` : '',
  ].filter(Boolean).join('\n\n')
}
async function copy() {
  try { await navigator.clipboard.writeText(draft.value); ElMessage.success('已复制') }
  catch { error.value = '复制不了，请长按文字框手动全选复制。' }
}
const store = (replace: boolean) => run(async () => {
  // 按服务器上最新的内容追加，避免盖掉别人刚改的说明。
  const sale = await read(base())
  // 上次其实已经存上（例如超时后再点一次）时，不再追加第二遍。
  if (!replace && sale.requirements?.includes(draft.value.trim())) {
    ElMessage.info('这段内容已经在需求说明里了。')
    draft.value = ''
    emit('saved')
    return
  }
  const requirements = (replace || !sale.requirements ? draft.value : `${sale.requirements}\n\n${draft.value}`).trim()
  if (requirements.length > LIMIT) throw new Error(`需求说明最多 ${LIMIT} 字，现在有 ${requirements.length} 字，请删减后再保存。`)
  const signed = sale.status === 'signed'
  if (sale.status === 'quoted' && !acknowledged.value) throw new Error('这张单已经报价，请先勾选“知道报价会清空”。')
  const data = { requirements, reason: '整理客户技术要求', ...(signed ? {} : { expected_updated_at: sale.updated_at }) }
  const body = JSON.stringify(data)
  if (saveAttempt?.body !== body) saveAttempt = { body, key: requestKey() }
  await write(`${base()}${signed ? 'info' : 'edit'}/`, data, saveAttempt.key)
  ElMessage.success('已存到需求说明。')
  draft.value = ''
  emit('saved')
})
const search = () => run(async current => {
  const value = await read(`${base()}similar-projects/`, { keywords: keywords.value })
  if (current === generation) similar.value = value
})
</script>

<template>
  <section v-if="allowed" class="requirement-reader" aria-label="客户技术要求与类似项目">
    <el-button :aria-expanded="open" @click="toggle">整理客户技术要求 / 找类似项目</el-button>
    <template v-if="open">
      <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
      <form v-if="status?.ready" class="req-form" @submit.prevent="organise">
        <label v-if="status.documents">上传客户资料（PDF 或照片，最多 10 页）<input type="file" accept="image/*,.pdf,.docx,.ofd" aria-label="客户资料文件" :disabled="busy" @change="chooseFile" /></label>
        <textarea v-if="!file" v-model="text" rows="4" :maxlength="LIMIT" aria-label="客户要求文字" placeholder="或把客户发来的文字粘贴到这里" :disabled="busy" />
        <el-button type="primary" native-type="submit" :loading="busy" :disabled="!file && !text.trim()">整理要求</el-button>
        <p class="muted">文件或文字会整份发给 {{ file ? status.document_name || status.name : status.name }}（含其中写的客户名称和金额）；历史项目不发送。</p>
      </form>
      <p v-else-if="status" class="muted">还没有启用 AI，请联系管理员。下面仍可按关键词找类似项目。</p>

      <template v-if="result">
        <p v-for="notice in result.notices" :key="notice" class="req-warn">{{ notice }}</p>
        <h3>客户要求（勾选要留下的，可改字）</h3>
        <ul class="req-list">
          <li v-for="(item, index) in (result.items as Row[])" :key="index">
            <label><input v-model="item.keep" type="checkbox" :aria-label="`保留要求 ${index + 1}`" /> {{ item.label }}</label>
            <input v-model="item.requirement" type="text" :aria-label="`要求 ${index + 1}`" />
            <small class="muted">原文：{{ item.quote || '没有给出' }}</small>
            <small v-if="item.warning" class="req-warn">{{ item.warning }}（默认不勾选）</small>
          </li>
        </ul>
        <h3>要问客户的问题</h3>
        <ul class="req-list">
          <li v-for="(item, index) in result.questions" :key="index">
            <label><input v-model="item.keep" type="checkbox" /> {{ item.question }}</label>
            <small class="muted">{{ item.reason }}<template v-if="item.quotes.length">；原文：{{ item.quotes.join(' / ') }}</template></small>
            <small v-if="item.warning" class="req-warn">{{ item.warning }}</small>
          </li>
        </ul>
        <el-button @click="compose">生成需求说明草稿</el-button>
        <template v-if="draft">
          <textarea v-model="draft" rows="10" class="req-draft" aria-label="需求说明草稿" />
          <label v-if="sale.status === 'quoted'" class="req-warn"><input v-model="acknowledged" type="checkbox" aria-label="知道报价会清空" /> 这张单已经报价。存进需求说明后报价会清空，需要重新报价。</label>
          <div class="req-actions">
            <el-button @click="copy">复制</el-button>
            <el-button type="primary" :loading="busy" :disabled="sale.status === 'quoted' && !acknowledged" @click="store(false)">追加到需求说明</el-button>
            <el-button :disabled="busy || (sale.status === 'quoted' && !acknowledged)" @click="store(true)">替换需求说明</el-button>
          </div>
        </template>
      </template>

      <h3>类似项目</h3>
      <form class="req-search" @submit.prevent="search">
        <input v-model="keywords" maxlength="200" aria-label="类似项目关键词" placeholder="关键词用空格分开，例如：拧紧 装配线" />
        <el-button native-type="submit" :loading="busy" :disabled="!keywords.trim()">查找类似项目</el-button>
      </form>
      <p class="muted">系统在你能看到的项目和销售单里查找，不经过 AI；不给报价建议。</p>
      <template v-if="similar">
        <p v-if="!similar.results.length">没有找到，换个关键词试试。</p>
        <ul class="req-list">
          <li v-for="row in similar.results" :key="`${row.kind}-${row.id}`">
            <router-link :to="row.kind === 'project' ? `/projects/${row.id}` : `/sales/${row.id}`">{{ row.code }} {{ row.name }}</router-link>
            <small class="muted">{{ row.customer }} · {{ row.status }}<template v-if="row.days != null"> {{ row.days }} 天</template> · 匹配：{{ row.keywords.join('、') }}</small>
            <small v-if="row.contract_amount || row.actual_cost">
              <template v-if="row.contract_amount">合同额 ¥{{ money(row.contract_amount) }}</template>
              <template v-if="row.actual_cost"> 实际成本 ¥{{ money(row.actual_cost) }}</template>
            </small>
          </li>
        </ul>
      </template>
    </template>
  </section>
</template>

<style scoped>
.requirement-reader { margin-bottom: 14px; }
.req-form { display: grid; gap: 8px; margin-top: 10px; }
.req-form textarea, .req-draft { width: 100%; box-sizing: border-box; }
.req-form input { display: block; max-width: 100%; }
.req-form p { margin: 0; font-size: 12px; }
.req-list { list-style: none; margin: 8px 0; padding: 0; display: grid; gap: 8px; }
.req-list li { display: grid; gap: 4px; padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; min-width: 0; overflow-wrap: anywhere; }
.req-list input[type="text"] { width: 100%; min-width: 0; min-height: 32px; box-sizing: border-box; }
.req-search { display: flex; flex-wrap: wrap; gap: 8px; }
.req-search input { flex: 1; min-width: 200px; }
.req-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.req-warn { color: #a85d00; }
</style>
