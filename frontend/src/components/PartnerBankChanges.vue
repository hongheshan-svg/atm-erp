<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import type { Row } from '../types'
import { dateTimeText } from '../utils/datetime'
import { message, requestKey } from '../utils/request'

// 供应商收款账号改动：要另一位财务打档案里的电话核实后确认，之前一直用原账号；支持全选与批量确认/驳回。
const props = defineProps<{ revision: number }>()
const emit = defineEmits<{ changed: [] }>()
const rows = ref<Row[]>([])
const notes = ref<Record<number, string>>({})
const keyword = ref('')
const selectedIds = ref<number[]>([])
const batchNote = ref('')
const busy = ref(false)
const error = ref('')
let sequence = 0

const visibleRows = computed(() => {
  const q = keyword.value.trim().toLowerCase()
  if (!q) return rows.value
  return rows.value.filter(row =>
    [row.partner_name, row.partner_code, row.old_bank_name, row.old_bank_account, row.new_bank_name, row.new_bank_account, row.requested_by]
      .some(v => String(v || '').toLowerCase().includes(q)),
  )
})
const allDecidableRows = computed(() => rows.value.filter(r => r.can_decide))
const visibleDecidableIds = computed(() => visibleRows.value.filter(r => r.can_decide).map(r => Number(r.id)))
const visibleSelectedCount = computed(() => visibleDecidableIds.value.filter(id => selectedIds.value.includes(id)).length)
const allVisibleSelected = computed(() => visibleDecidableIds.value.length > 0 && visibleSelectedCount.value === visibleDecidableIds.value.length)
const someVisibleSelected = computed(() => visibleSelectedCount.value > 0 && !allVisibleSelected.value)

async function load() {
  const current = ++sequence
  try {
    const data = await read('/business/partner-bank-changes/')
    if (current === sequence) {
      rows.value = data.results
      const validIds = new Set(rows.value.filter(r => r.can_decide).map(r => Number(r.id)))
      selectedIds.value = selectedIds.value.filter(id => validIds.has(id))
    }
  } catch (e) { if (current === sequence) error.value = message(e) }
}
watch(() => props.revision, load, { immediate: true })
const account = (row: Row, side: string) => [row[`${side}_bank_name`], row[`${side}_bank_account`]].filter(Boolean).join(' ') || '（空）'

function toggleAll(checked: boolean) {
  if (checked) {
    selectedIds.value = [...new Set([...selectedIds.value, ...visibleDecidableIds.value])]
  } else {
    const drop = new Set(visibleDecidableIds.value)
    selectedIds.value = selectedIds.value.filter(id => !drop.has(id))
  }
}

function toggleOne(id: number) {
  selectedIds.value = selectedIds.value.includes(id)
    ? selectedIds.value.filter(v => v !== id)
    : [...selectedIds.value, id]
}

async function decide(row: Row, name: string, done: string) {
  if (busy.value) return
  const note = (notes.value[row.id] || '').trim()
  if (name !== 'cancel' && !note) { error.value = name === 'confirm' ? '请写明核实情况：打给谁、哪个号码、什么时候。' : '请写明驳回原因。'; return }
  busy.value = true
  error.value = ''
  try {
    await write(`/business/partner-bank-changes/${row.id}/${name}/`, note ? { note } : {}, requestKey())
    ElMessage.success(done)
    emit('changed')
  } catch (e) { error.value = message(e) }
  finally { busy.value = false; await load() }
}

async function decideBatch(name: 'confirm' | 'reject') {
  if (busy.value) return
  if (!selectedIds.value.length) { error.value = '请先勾选要处理的供应商收款账号记录。'; return }
  const note = batchNote.value.trim()
  if (!note) {
    error.value = name === 'confirm' ? '请写明批量核实情况（如核对合同、发票或历史回单的依据）。' : '请写明批量驳回原因。'
    return
  }
  busy.value = true
  error.value = ''
  try {
    const res = await write(`/business/partner-bank-changes/batch/${name}/`, { ids: selectedIds.value, note }, requestKey())
    const count = Number(res?.count || selectedIds.value.length)
    selectedIds.value = []
    batchNote.value = ''
    ElMessage.success(name === 'confirm' ? `已批量确认启用 ${count} 条供应商新账号。` : `已批量驳回 ${count} 条供应商账号改动。`)
    emit('changed')
  } catch (e) { error.value = message(e) }
  finally { busy.value = false; await load() }
}
</script>

<template>
  <section v-if="rows.length || error" class="panel bank-changes" aria-label="待核实的收款账号改动">
    <div class="bank-changes-head">
      <div>
        <h2>待核实的供应商收款账号（{{ rows.length }}）</h2>
        <p class="muted">确认前系统仍使用原账号。请拨打档案里的电话核实，不要拨打通知、邮件或微信里写的号码。</p>
      </div>
      <input
        v-if="rows.length > 5"
        v-model="keyword"
        type="search"
        class="bank-changes-search"
        placeholder="筛选供应商名称、编号或账号"
        aria-label="筛选待核实供应商"
      />
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />

    <div v-if="allDecidableRows.length" class="bank-changes-batch">
      <div class="bank-changes-batch-top">
        <label class="bank-changes-check">
          <input
            type="checkbox"
            :checked="allVisibleSelected"
            :indeterminate="someVisibleSelected"
            :disabled="busy || !visibleDecidableIds.length"
            aria-label="全选当前可核实供应商"
            @change="toggleAll(($event.target as HTMLInputElement).checked)"
          />
          <span>
            {{ keyword.trim() ? '全选当前筛选可核实' : '全选全部可核实' }}（已选 <strong>{{ selectedIds.length }}</strong> / {{ allDecidableRows.length }} 条）
          </span>
        </label>
        <el-button v-if="selectedIds.length" link size="small" :disabled="busy" @click="selectedIds = []">清空勾选</el-button>
      </div>
      <div class="bank-changes-batch-controls">
        <label class="bank-changes-batch-note">
          批量核实情况或驳回原因
          <input
            v-model="batchNote"
            maxlength="500"
            placeholder="如：已对照历史合同与付款回单核实无误，批量确认启用新账号"
            :disabled="busy"
          />
        </label>
        <div class="toolbar">
          <el-button type="primary" :loading="busy" :disabled="!selectedIds.length" @click="decideBatch('confirm')">
            批量已核实，启用新账号（{{ selectedIds.length }}）
          </el-button>
          <el-button :disabled="busy || !selectedIds.length" @click="decideBatch('reject')">
            批量驳回（{{ selectedIds.length }}）
          </el-button>
        </div>
      </div>
    </div>

    <div class="bank-changes-list" :class="{ 'is-scrollable': visibleRows.length > 6 }">
      <p v-if="keyword.trim() && !visibleRows.length" class="muted" role="status">没有匹配「{{ keyword.trim() }}」的待核实记录。</p>
      <article v-for="row in visibleRows" :key="row.id" :class="{ 'is-picked': selectedIds.includes(Number(row.id)) }">
        <div class="bank-changes-title">
          <label v-if="row.can_decide" class="bank-changes-item-check">
            <input
              type="checkbox"
              :checked="selectedIds.includes(Number(row.id))"
              :aria-label="`选择 ${row.partner_name}`"
              :disabled="busy"
              @change="toggleOne(Number(row.id))"
            />
            <h3>{{ row.partner_name }}（{{ row.partner_code }}）</h3>
          </label>
          <h3 v-else>{{ row.partner_name }}（{{ row.partner_code }}）</h3>
        </div>
        <dl>
          <div><dt>原账号</dt><dd>{{ account(row, 'old') }}</dd></div>
          <div><dt>新账号</dt><dd><strong>{{ account(row, 'new') }}</strong></dd></div>
          <div><dt>档案电话</dt><dd>{{ [row.contact, row.phone].filter(Boolean).join(' ') || '档案里没有电话，请从合同或以往往来中找号码' }}</dd></div>
          <div><dt>登记</dt><dd>{{ row.requested_by }} · {{ dateTimeText(row.requested_at) }}</dd></div>
        </dl>
        <p v-if="row.first_account" class="bank-changes-warn">这是第一次填写账号，电话和账号是同一个人填的。请用合同、发票或以往单据上的号码核实。</p>
        <p v-if="row.phone_changed" class="bank-changes-warn">这个供应商的电话近 90 天内改过，请另找合同或以往单据上的号码核实。</p>
        <template v-if="row.can_decide">
          <label>核实情况或驳回原因<input v-model="notes[row.id]" maxlength="500" placeholder="如：7月3日打 0755-… 找财务王经理核实无误" :disabled="busy" /></label>
          <div class="toolbar"><el-button type="primary" :loading="busy" @click="decide(row, 'confirm', '新账号已生效。')">已核实，启用新账号</el-button><el-button :disabled="busy" @click="decide(row, 'reject', '已驳回，继续使用原账号。')">驳回</el-button></div>
        </template>
        <div v-else-if="row.can_cancel" class="toolbar"><span class="muted">等待另一位财务或管理员核实。</span><el-button :disabled="busy" @click="decide(row, 'cancel', '已撤回。')">撤回</el-button></div>
        <p v-else class="muted">等待财务或管理员核实。</p>
      </article>
    </div>
  </section>
</template>

<style scoped>
.bank-changes { margin-bottom: 12px; }
.bank-changes-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 10px; }
.bank-changes-search { width: 240px; max-width: 100%; }
.bank-changes-batch { margin: 10px 0 12px; padding: 10px 12px; border: 1px solid var(--brand-line); border-radius: 8px; background: var(--brand-wash, #f8fafc); display: grid; gap: 8px; }
.bank-changes-batch-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
.bank-changes-check { display: inline-flex !important; align-items: center; gap: 8px; margin: 0 !important; cursor: pointer; font-size: 13px; }
.bank-changes-batch-controls { display: grid; gap: 8px; }
.bank-changes-batch-note { margin: 0 !important; }
.bank-changes-list.is-scrollable { max-height: 520px; overflow-y: auto; padding-right: 4px; }
.bank-changes article { padding: 12px 8px; border-top: 1px solid var(--brand-line); border-radius: 6px; }
.bank-changes article.is-picked { background: var(--brand-wash, #f0f7ff); }
.bank-changes-title { margin-bottom: 6px; }
.bank-changes-item-check { display: inline-flex !important; align-items: center; gap: 8px; margin: 0 !important; cursor: pointer; }
.bank-changes h3 { margin: 0; font-size: 15px; }
.bank-changes dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 6px 16px; margin: 0; }
.bank-changes dl div { display: flex; gap: 8px; min-width: 0; }
.bank-changes dt { flex: none; color: #64748b; }
.bank-changes dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
.bank-changes label { display: grid; gap: 4px; margin: 8px 0; font-size: 13px; }
.bank-changes input:not([type="checkbox"]) { max-width: 100%; box-sizing: border-box; }
.bank-changes-warn { color: #a85d00; }
@media (max-width: 600px) { .bank-changes .el-button { min-height: 40px; } }
</style>
