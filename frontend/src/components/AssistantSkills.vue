<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { read, write } from '../api'
import { DOING, NEW } from '../doing'
import { roleLabels } from '../session'
import type { Row } from '../types'
import { message, requestKey } from '../utils/request'

// 小岗的技能：内置的引用使用手册，只能看；公司自己的规定和做法在这里加，助手回答时优先用。
type Form = { id?: number; title: string; when: string; body: string; roles: string[]; enabled: boolean; updated_at?: string }
const blank = (extra: Partial<Form> = {}): Form => ({ title: '', when: '', body: '', roles: [], enabled: true, ...extra })
const data = ref<Row | null>(null)
const error = ref('')
const form = ref<Form | null>(null)
const formError = ref('')
const saving = ref(false)
const drafting = ref(false)
const source = ref<string | null>(null)
const paper = ref<File | null>(null)
const operations = Object.values(DOING).reduce((sum, entry) => sum + entry.names.length, 0) + Object.values(NEW).flat().length
const drafts = ref<Row[]>([])
const filter = ref('')
let key = requestKey()
// 从草稿打开的，保存后从草稿里去掉。
let from: Row | null = null

async function load() {
  error.value = ''
  try { data.value = await read('/business/assistant/skills/') } catch (e) { error.value = message(e) }
}
onMounted(load)
const builtIn = computed<Row[]>(() => (data.value?.built_in || []).filter((row: Row) => `${row.title}${row.when}${row.say}`.includes(filter.value.trim())))

function edit(value: Form, draft: Row | null = null) {
  form.value = value
  formError.value = ''
  from = draft
  key = requestKey()
}
const change = (row: Row) => edit(blank({ id: row.id, title: row.title, when: row.when, body: row.body, roles: [...row.roles], enabled: row.enabled, updated_at: row.updated_at }))
async function save() {
  if (!form.value || saving.value) return
  const { id, ...values } = form.value
  saving.value = true
  formError.value = ''
  try {
    await write(id ? `/business/assistant/skills/${id}/` : '/business/assistant/skills/', values, key)
    ElMessage.success(`已保存“${values.title}”。`)
    drafts.value = drafts.value.filter(row => row !== from)
    form.value = null
    await load()
  } catch (e) {
    formError.value = message(e)
    key = requestKey()
  } finally { saving.value = false }
}
async function remove(row: Row) {
  try {
    await ElMessageBox.confirm(`删除“${row.title}”后，助手不再按它回答。`, '删除技能', { confirmButtonText: '删除', cancelButtonText: '取消' })
  } catch { return }
  try {
    await write(`/business/assistant/skills/${row.id}/delete/`, {}, requestKey())
    await load()
  } catch (e) { error.value = message(e) }
}
async function split() {
  if ((!source.value?.trim() && !paper.value) || drafting.value) return
  drafting.value = true
  formError.value = ''
  try {
    let payload: Row | FormData = { text: source.value }
    if (paper.value) { payload = new FormData(); payload.append('file', paper.value) }
    const result = await write('/business/assistant/skills/draft/', payload, requestKey())
    paper.value = null
    drafts.value = result.skills
    source.value = null
    if (!result.skills.length) ElMessage.warning('没有整理出具体的做法，请换一段写得更具体的内容。')
  } catch (e) { formError.value = message(e) } finally { drafting.value = false }
}
async function forget(row: Row) {
  try {
    await write(`/business/assistant/terms/${row.id}/delete/`, {}, requestKey())
    await load()
  } catch (e) { error.value = message(e) }
}
const audience = (roles: string[]) => roles.length ? roles.map(role => roleLabels[role] || role).join('、') : '所有岗位'
</script>

<template>
  <section class="panel assistant-skills" aria-label="助手技能">
    <header><h2>知识库和技能</h2><div><el-button @click="source = ''; paper = null; formError = ''">让 AI 学公司文件</el-button><el-button type="primary" @click="edit(blank())">新增技能</el-button></div></header>
    <p class="muted">小岗回答“怎么办”时先查这里。把公司自己的规定写成技能，例如“出差住宿标准”“急料找谁”，助手就按公司的说法回答。技能只用来回答，不会替人办理，也不会多给任何权限。</p>
    <dl v-if="data" class="known" aria-label="小岗现在懂的"><div><dt>使用手册</dt><dd>{{ data.chapters }} 节</dd></div><div><dt>能打开填好的操作</dt><dd>{{ operations }} 种</dd></div><div><dt>内置技能</dt><dd>{{ data.built_in.length }} 条</dd></div><div><dt>公司技能</dt><dd>{{ data.company.length }} 条</dd></div><div><dt>公司叫法</dt><dd>{{ data.terms.length }} 个</dd></div></dl>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />

    <template v-if="drafts.length">
      <h3>待核对的草稿（{{ drafts.length }}）</h3>
      <p class="muted">AI 按原文整理，还没有保存。逐条核对数字和人名后再存。</p>
      <article v-for="row in drafts" :key="row.title"><div><strong>{{ row.title }}</strong><span v-if="row.exists" class="muted">（已有同名技能）</span><p class="muted">{{ row.body }}</p></div><span class="skill-actions"><el-button size="small" type="primary" @click="edit(blank({ title: row.title, when: row.when, body: row.body }), row)">核对并保存</el-button><el-button size="small" @click="drafts = drafts.filter(item => item !== row)">不要</el-button></span></article>
    </template>

    <template v-if="data">
      <template v-if="data.unanswered.length">
        <h3>助手答不上来的问题</h3>
        <p class="muted">最近 90 天。写成技能后，下次就能回答。</p>
        <article v-for="row in data.unanswered" :key="row.text"><div>{{ row.text }}<span v-if="row.count > 1" class="muted">（问了 {{ row.count }} 次）</span></div><span class="skill-actions"><el-button size="small" @click="edit(blank({ when: row.text }))">写成技能</el-button></span></article>
      </template>
      <h3>公司技能（{{ data.company.length }}）</h3>
      <p v-if="!data.company.length" class="muted">还没有。可以上传现成的制度，让 AI 拆成几条再核对。</p>
      <article v-for="row in data.company" :key="row.id"><div><strong>{{ row.title }}</strong><span v-if="!row.enabled" class="muted">（已停用）</span><p class="muted">{{ audience(row.roles) }}{{ row.when ? ` · ${row.when}` : '' }}</p></div><span class="skill-actions"><el-button size="small" @click="change(row)">修改</el-button><el-button size="small" @click="remove(row)">删除</el-button></span></article>
      <details>
        <summary>公司叫法（{{ data.terms.length }}）</summary>
        <p class="muted">员工说的简称、俗名没对上时，在表单里选定并保存一次，小岗就记住了。记错的删掉。</p>
        <article v-for="row in data.terms" :key="row.id"><div>“{{ row.phrase }}” → {{ row.label }}<span class="muted">（{{ row.kind }}）</span></div><span class="skill-actions"><el-button size="small" @click="forget(row)">删除</el-button></span></article>
      </details>
      <details>
        <summary>内置技能（{{ data.built_in.length }}）</summary>
        <input v-model="filter" class="skill-filter" placeholder="筛选" aria-label="筛选内置技能" />
        <ul><li v-for="row in builtIn" :key="row.title"><strong>{{ row.title }}</strong><span v-if="row.say">：“{{ row.say }}”</span><small class="muted">依据：{{ row.manual.join('、') }}</small></li></ul>
      </details>
    </template>

    <el-dialog v-if="form" :model-value="true" :title="form.id ? '修改技能' : '新增技能'" width="min(640px, 94vw)" append-to-body :close-on-click-modal="false" @close="form = null">
      <form id="skill-form" class="skill-form" @submit.prevent="save">
        <label>名称<input v-model="form.title" maxlength="60" required placeholder="例如：出差住宿标准" /></label>
        <label>员工会怎么问（选填）<input v-model="form.when" maxlength="300" placeholder="例如：住宿能报多少、酒店标准、出差补贴" /></label>
        <label>怎么办<textarea v-model="form.body" rows="9" maxlength="5000" required placeholder="一步一行，写清楚规定和找谁" /></label>
        <fieldset class="role-checks"><legend>哪些岗位可用（不选为所有岗位）</legend><label v-for="(label, role) in roleLabels" :key="role"><input v-model="form.roles" type="checkbox" :value="role" />{{ label }}</label></fieldset>
        <label class="skill-switch"><input v-model="form.enabled" type="checkbox" />启用</label>
        <el-alert v-if="formError" :title="formError" type="error" :closable="false" role="alert" />
      </form>
      <template #footer><el-button @click="form = null">取消</el-button><el-button type="primary" native-type="submit" form="skill-form" :loading="saving">保存</el-button></template>
    </el-dialog>
    <el-dialog v-if="source !== null" :model-value="true" title="让 AI 学公司文件" width="min(640px, 94vw)" append-to-body :close-on-click-modal="false" @close="source = null">
      <p class="muted">上传制度、作业指导、流程说明（PDF、Word、表格或照片），或把文字粘贴进来，AI 拆成几条草稿，核对后才保存。内容会发给你们选的 AI 服务商，工资、账号密码等不要放进来。</p>
      <input type="file" accept=".pdf,.docx,.xlsx,.xls,.csv,.txt,.jpg,.jpeg,.png" aria-label="选择公司文件" @change="paper = ($event.target as HTMLInputElement).files?.[0] || null" />
      <textarea v-model="source" class="skill-source" :disabled="Boolean(paper)" placeholder="或在这里粘贴文字" rows="10" maxlength="20000" aria-label="制度或流程原文" />
      <el-alert v-if="formError" :title="formError" type="error" :closable="false" role="alert" />
      <template #footer><el-button @click="source = null">取消</el-button><el-button type="primary" :loading="drafting" :disabled="!source.trim() && !paper" @click="split">整理</el-button></template>
    </el-dialog>
  </section>
</template>

<style scoped>
.known { display: flex; flex-wrap: wrap; gap: 8px 24px; margin: 12px 0 0; }
.known dt { color: var(--ink-4); font-size: 13px; }
.known dd { margin: 0; font-size: 18px; font-weight: 600; }
.skill-source { margin-top: 10px; }
.assistant-skills header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; }
.assistant-skills h2 { margin: 0; }
.assistant-skills h3 { margin: 20px 0 4px; font-size: 15px; }
.assistant-skills p { margin: 4px 0; font-size: 13px; }
.assistant-skills article { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; padding: 10px 0; border-top: 1px solid var(--surface-border); font-size: 14px; }
.assistant-skills article > div { min-width: 0; overflow-wrap: anywhere; }
.assistant-skills article p { white-space: pre-wrap; }
.skill-actions { display: flex; flex: none; flex-wrap: wrap; gap: 6px; }
.skill-actions .el-button { margin: 0; }
.assistant-skills details { margin-top: 20px; font-size: 14px; }
.assistant-skills summary { cursor: pointer; font-weight: 600; }
.assistant-skills li { margin: 8px 0; }
.assistant-skills li small { display: block; }
.skill-form { display: grid; gap: 12px; }
.skill-form > label:not(.skill-switch) { display: grid; gap: 5px; font-size: 14px; }
.skill-form input:not([type='checkbox']), .skill-form textarea, .skill-source, .skill-filter { width: 100%; padding: 8px 10px; border: 1px solid var(--field-line); border-radius: 8px; background: var(--panel); color: var(--ink); font: inherit; font-size: 14px; }
.skill-filter { max-width: 260px; margin-top: 8px; }
.skill-form fieldset { margin: 0; }
.skill-switch { display: inline-flex; align-items: center; gap: 8px; }
@media (max-width: 600px) { .assistant-skills article { flex-direction: column; } }
</style>
