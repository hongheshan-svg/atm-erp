<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessageBox } from 'element-plus'
import { read, write } from '../api'
import type { Row } from '../types'
import { fromScaled, toScaled } from '../utils/decimal'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'

// 等我审批的日常单据：勾选后一起批准，或一次全部批准。每张单仍按各自的审批规则办，办不成的留下并写明原因。
const props = defineProps<{ revision: unknown }>()
const emit = defineEmits<{ changed: [] }>()
const rows = ref<Row[]>([])
const picked = ref<string[]>([])
const results = ref<Row[]>([])
const approved = ref(0)
const busy = ref(false), error = ref('')
let sequence = 0
// 断网重试沿用同一个操作标识和同一批单据，已批过的不会重复批。
let attempt: { signature: string; key: string } | undefined
const id = (row: Row) => `${row.type}:${row.id}`
const free = computed(() => rows.value.filter(row => !row.blocked))
const plain = computed(() => free.value.filter(row => !row.warnings?.length))
const chosen = computed(() => free.value.filter(row => picked.value.includes(id(row))))
const total = (list: Row[]) => fromScaled(list.reduce((sum, row) => sum + (toScaled(String(row.amount || '0'), 2) ?? 0n), 0n), 2)
const skipped = computed(() => rows.value.length - plain.value.length)

async function load() {
  const current = ++sequence
  try {
    const data = await read('/business/batch-approvals/')
    if (current !== sequence) return
    rows.value = Array.isArray(data?.results) ? data.results : []
    const known = new Set(free.value.map(id))
    picked.value = picked.value.filter(key => known.has(key))
  } catch (e) { if (current === sequence) error.value = message(e) }
}
watch(() => props.revision, load, { immediate: true })
onBeforeUnmount(() => { sequence++ })

async function approve(list: Row[], all: boolean) {
  if (busy.value || !list.length) return
  // 只批确认框里数过的这一批；确认期间新来的单据不会带进去。
  const batch = [...list]
  const left = all && skipped.value ? `另有 ${skipped.value} 张要单独看，不在这次里面。` : ''
  try {
    await ElMessageBox.confirm(`共 ${batch.length} 张，合计 ${money(total(batch), { currency: true })}。${left}批准后按各单据原来的流程继续。`, all ? '全部批准' : '批准选中的单据',
      { confirmButtonText: `批准 ${batch.length} 张`, cancelButtonText: '再看看' })
  } catch { return }
  if (busy.value) return
  const items = batch.map(row => ({ type: row.type, id: row.id, version: row.version }))
  const signature = JSON.stringify(items)
  if (attempt?.signature !== signature) attempt = { signature, key: requestKey() }
  busy.value = true; error.value = ''; results.value = []; approved.value = 0
  try {
    const result = await write('/business/batch-approvals/', { items }, attempt.key)
    attempt = undefined
    approved.value = result.approved
    results.value = (result.results as Row[]).filter(row => !row.ok || row.message !== '已批准')
      .map(row => ({ ...batch.find(item => id(item) === id(row)), ...row }))
    picked.value = []
    emit('changed')
  } catch (e) { error.value = message(e) }
  finally { busy.value = false; await load() }
}
</script>

<template>
  <section v-if="rows.length || approved || results.length || error" class="panel batch" aria-label="等我审批的单据">
    <header>
      <h2>等我审批的单据（{{ rows.length }}）</h2>
      <div v-if="free.length" class="batch-actions">
        <el-button :disabled="busy || !chosen.length" @click="approve(chosen, false)">批准选中（{{ chosen.length }}）</el-button>
        <el-button type="primary" :loading="busy" :disabled="!plain.length" @click="approve(plain, true)">全部批准（{{ plain.length }}）</el-button>
      </div>
    </header>
    <p v-if="rows.length" class="muted">采购、报销、预付款和总经理审批可以一起批。超预算、高于协议价等要写原因的，以及调薪、删除等重要改动和工资发放，仍要逐条办理。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <div v-if="approved || results.length" class="batch-result" role="status">
      <strong>已办理 {{ approved }} 张{{ results.some(row => !row.ok) ? `，${results.filter(row => !row.ok).length} 张没有批` : '' }}</strong>
      <p v-if="approved" class="muted">批错了可以改：采购单用“反审”，报销请财务“退回修改”，预付款请财务作废对账单，总经理审批在“收付款 → 总经理审批 → 已批准”撤回。</p>
      <ul v-if="results.length"><li v-for="row in results" :key="id(row)" :class="{ 'batch-late': !row.ok }">{{ [row.code, row.title].filter(Boolean).join(' ') }}：{{ row.message }}</li></ul>
    </div>
    <ul v-if="rows.length" class="batch-list">
      <li v-for="row in rows" :key="id(row)">
        <input v-model="picked" type="checkbox" :value="id(row)" :disabled="busy || Boolean(row.blocked)" :aria-label="`选择 ${row.code || ''} ${row.title}`" />
        <div class="batch-main">
          <router-link :to="row.link">{{ [row.code, row.title].filter(Boolean).join(' · ') }}</router-link>
          <small>{{ [row.type_label, row.applicant && `${row.applicant} 提交`, row.note].filter(Boolean).join(' · ') }}</small>
          <small v-if="row.blocked" class="batch-late">要单独办理：{{ row.blocked }}</small>
          <small v-for="warning in row.warnings" :key="warning" class="batch-warn">请先核对：{{ warning }}</small>
        </div>
        <b>{{ Number(row.amount) ? money(row.amount, { currency: true }) : '—' }}</b>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.batch header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 16px; }
.batch h2 { margin: 0; font-size: 18px; }
.batch-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.batch-actions .el-button { margin: 0; }
.batch-result { margin: 8px 0; padding: 10px 14px; border: 1px solid var(--surface-border); border-radius: 8px; font-size: 13px; }
.batch-result ul { margin: 6px 0 0; padding-left: 18px; }
.batch-list { max-height: 420px; margin: 8px 0 0; padding: 0; overflow-y: auto; list-style: none; }
.batch-list li { display: grid; grid-template-columns: 20px minmax(0, 1fr) auto; align-items: start; gap: 10px; padding: 10px 4px; border-top: 1px solid var(--line-3); }
.batch-list input { width: 16px; height: 16px; margin-top: 2px; }
.batch-main { display: grid; gap: 3px; overflow-wrap: anywhere; }
.batch-main small { color: var(--ink-4); font-size: 12px; }
.batch-list b { font-variant-numeric: tabular-nums; white-space: nowrap; }
.batch-late, .batch-main small.batch-late { color: var(--risk); }
.batch-main small.batch-warn { color: var(--warn); }
</style>
