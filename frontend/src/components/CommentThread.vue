<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { all, read, write } from '../api'
import { dateTimeText } from '../utils/datetime'
import { message, requestKey } from '../utils/request'
import { user } from '../session'
import type { Row } from '../types'

// 单据评论：在单据上直接沟通，@同事会推送企业微信并出现在对方工作台「提到我的」；15 分钟内可撤回自己的评论。
const props = defineProps<{ resource: string }>()
const rows = ref<Row[]>([])
const people = ref<Row[]>([])
const body = ref('')
const mentions = ref<number[]>([])
const loading = ref(false), sending = ref(false), error = ref('')
let key = requestKey(), signature = ''
async function load() {
  loading.value = true; error.value = ''
  try { rows.value = (await read('/core/comments/', { resource: props.resource })).results }
  catch (e) { error.value = message(e) }
  finally { loading.value = false }
}
async function loadPeople() {
  if (people.value.length) return
  try { people.value = (await all('/auth/directory/')).filter((p: Row) => p.id !== user.value?.id) } catch { people.value = [] }
}
async function send() {
  const text = body.value.trim()
  if (!text || sending.value) return
  const next = JSON.stringify([text, mentions.value])
  if (signature && signature !== next) key = requestKey()
  signature = next
  sending.value = true
  try {
    const row = await write('/core/comments/', { resource: props.resource, body: text, mentions: mentions.value }, key)
    rows.value = [...rows.value.filter(item => item.id !== row.id), row]
    body.value = ''; mentions.value = []; key = requestKey(); signature = ''
    if (row.mentions?.length) ElMessage.success(`已通知 ${row.mentions.map((m: Row) => m.name).join('、')}`)
  } catch (e) { ElMessage.error(message(e)) }
  finally { sending.value = false }
}
async function recall(row: Row) {
  try { await write(`/core/comments/${row.id}/recall/`, {}, requestKey()); rows.value = rows.value.filter(item => item.id !== row.id) }
  catch (e) { ElMessage.error(message(e)) }
}
function keydown(event: KeyboardEvent) {
  if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') { event.preventDefault(); void send() }
}
const initial = (name: string) => (name || '?').slice(0, 1).toUpperCase()
const options = computed(() => people.value.map(p => ({ value: p.id, label: String(p.display_name || p.username) })))
watch(() => props.resource, load, { immediate: true })
</script>

<template>
  <section class="comment-thread" aria-label="评论">
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <p v-if="!loading && !rows.length && !error" class="muted">还没有评论。有问题直接在这里说，@同事会推送企业微信。</p>
    <ol class="comment-list">
      <li v-for="row in rows" :key="row.id">
        <span class="comment-avatar" aria-hidden="true">{{ initial(row.author_name) }}</span>
        <div>
          <header><strong>{{ row.author_name }}</strong><time>{{ dateTimeText(row.created_at) }}</time><el-button v-if="row.can_recall" text size="small" @click="recall(row)">撤回</el-button></header>
          <p>{{ row.body }}</p>
          <small v-if="row.mentions.length" class="comment-mentions">提到了 {{ row.mentions.map((m: Row) => '@' + m.name).join(' ') }}</small>
        </div>
      </li>
    </ol>
    <form class="comment-form" @submit.prevent="send">
      <textarea v-model="body" rows="3" maxlength="2000" aria-label="评论内容" placeholder="写评论…（⌘Enter / Ctrl+Enter 发送）" @keydown="keydown" />
      <div class="comment-actions">
        <el-select v-model="mentions" multiple filterable collapse-tags collapse-tags-tooltip :max-collapse-tags="3" placeholder="@ 提醒同事（企业微信通知）" aria-label="提醒同事" @visible-change="(open: boolean) => open && loadPeople()">
          <el-option v-for="option in options" :key="option.value" :value="option.value" :label="option.label" />
        </el-select>
        <el-button type="primary" native-type="submit" :loading="sending" :disabled="!body.trim()">发送</el-button>
      </div>
    </form>
  </section>
</template>

<style scoped>
.comment-list { list-style: none; margin: 0 0 12px; padding: 0; display: grid; gap: 14px; }
.comment-list li { display: grid; grid-template-columns: 32px minmax(0, 1fr); gap: 10px; }
.comment-avatar { display: grid; place-items: center; width: 32px; height: 32px; border-radius: 50%; background: var(--brand-wash); color: var(--brand-ink); font-weight: 600; font-size: 13px; }
.comment-list header { display: flex; align-items: center; gap: 10px; }
.comment-list header strong { font-size: 13px; color: var(--ink); }
.comment-list time { font-size: 12px; color: var(--ink-5); }
.comment-list p { margin: 4px 0 0; white-space: pre-wrap; overflow-wrap: anywhere; color: var(--ink-2); font-size: 14px; line-height: 1.6; }
.comment-mentions { display: block; margin-top: 4px; color: var(--brand-ink); font-size: 12px; }
.comment-form textarea { width: 100%; resize: vertical; }
.comment-actions { display: flex; gap: 10px; margin-top: 8px; }
.comment-actions .el-select { flex: 1; }
</style>
