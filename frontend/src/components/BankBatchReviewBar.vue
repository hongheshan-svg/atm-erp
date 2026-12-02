<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { all, write } from '../api'
import { can } from '../session'
import type { Row } from '../types'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'

const props = defineProps<{ projectId?: number; revision: number }>()
const emit = defineEmits<{ changed: [] }>()

const pending = ref<Row[]>([])
const opened = ref(false)
const busy = ref(false)
const error = ref('')
const result = ref('')
const selectedIds = ref<number[]>([])
const counterparty = ref('')
const reason = ref('')
let requestSeq = 0

const quickNames = ['中国工商银行', '华夏银行', '现金备用金']
const financeAllowed = computed(() => can(['admin', 'finance']))
const selectedSet = computed(() => new Set(selectedIds.value))

async function loadPending() {
  if (!financeAllowed.value) {
    pending.value = []
    return
  }
  const seq = ++requestSeq
  try {
    const rows = await all('/business/bank-records/', {
      needs_review: 'true',
      ...(props.projectId ? { project: props.projectId } : {}),
    })
    if (seq === requestSeq) {
      pending.value = rows.filter(r => !r.void_reason && r.needs_review)
    }
  } catch {
    if (seq === requestSeq) pending.value = []
  }
}

watch([() => props.projectId, () => props.revision, financeAllowed], () => {
  void loadPending()
}, { immediate: true })

function openDialog() {
  error.value = ''
  result.value = ''
  counterparty.value = ''
  reason.value = ''
  selectedIds.value = []
  opened.value = true
}

function toggleRow(id: number) {
  if (selectedSet.value.has(id)) {
    selectedIds.value = selectedIds.value.filter(item => item !== id)
  } else {
    selectedIds.value = [...selectedIds.value, id]
  }
}

function selectByMatcher(matcher: (row: Row) => boolean, suggestedName = '') {
  selectedIds.value = pending.value.filter(matcher).slice(0, 100).map(r => Number(r.id))
  if (suggestedName && !counterparty.value) counterparty.value = suggestedName
}

function selectAll() {
  selectedIds.value = pending.value.slice(0, 100).map(r => Number(r.id))
}

function selectBankFees() {
  selectByMatcher(r => /手续费|工本费|结息|利息/.test(String(r.reason || '')))
}

function selectPettyCash() {
  selectByMatcher(r => /备用金/.test(String(r.reason || '')), '现金备用金')
}

async function submit() {
  if (busy.value) return
  if (!selectedIds.value.length) {
    error.value = '请至少勾选一条待核实户名的银行流水。'
    return
  }
  if (!counterparty.value.trim()) {
    error.value = '请填写核实后的对方户名。'
    return
  }
  busy.value = true
  error.value = ''
  try {
    const data = await write(
      '/business/bank-records/batch-review/',
      {
        ids: selectedIds.value,
        counterparty: counterparty.value.trim(),
        ...(reason.value.trim() ? { reason: reason.value.trim() } : {}),
      },
      requestKey(),
    )
    result.value = `已批量核实 ${data.count} 条银行流水户名为「${data.counterparty}」`
    opened.value = false
    emit('changed')
    await loadPending()
  } catch (e) {
    error.value = message(e)
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <div v-if="pending.length" class="batch-review-bar">
    <div class="batch-review-summary">
      <span>当前有 <strong>{{ pending.length }}</strong> 笔导入流水缺失对方户名（如银行手续费、结息、备用金等），核实户名后才可认领或核销。</span>
      <el-button size="small" type="warning" plain @click="openDialog">批量核实户名</el-button>
    </div>
    <el-alert v-if="result && !opened" :title="result" type="success" :closable="true" @close="result = ''" />
    <el-dialog v-model="opened" title="批量核实银行流水对方户名" width="min(920px, 94vw)" :close-on-click-modal="false" destroy-on-close>
      <p class="muted">勾选同属一方的待核实流水（单次最多 100 条），填写核实后的真实户名；原文件证据保持不变，逐条写入审计日志。</p>
      <div class="batch-review-controls">
        <el-button size="small" @click="selectAll">全选（最多 100 条）</el-button>
        <el-button size="small" @click="selectBankFees">仅选手续费 / 结息</el-button>
        <el-button size="small" @click="selectPettyCash">仅选备用金</el-button>
        <el-button size="small" @click="selectedIds = []">清空勾选</el-button>
        <span class="muted">已选 {{ selectedIds.length }} / {{ pending.length }} 条</span>
      </div>
      <div class="batch-review-table-wrap">
        <table class="batch-review-table">
          <thead>
            <tr>
              <th style="width: 36px;">选</th>
              <th style="width: 105px;">银行日期</th>
              <th style="width: 170px;">账户</th>
              <th style="width: 115px;">金额（元）</th>
              <th>原始摘要 / 说明</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in pending" :key="row.id" @click="toggleRow(Number(row.id))">
              <td><input type="checkbox" :checked="selectedSet.has(Number(row.id))" @click.stop="toggleRow(Number(row.id))" /></td>
              <td>{{ row.date }}</td>
              <td>{{ row.account }}</td>
              <td>{{ money(row.amount) }}</td>
              <td>{{ row.reason }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="batch-review-form">
        <label class="batch-review-field">
          <span>核实后的对方户名：</span>
          <input v-model.trim="counterparty" type="text" placeholder="如：中国工商银行、华夏银行、现金备用金" :disabled="busy" />
        </label>
        <div class="batch-review-chips">
          <span class="muted">快速填入：</span>
          <el-button v-for="name in quickNames" :key="name" size="small" plain :disabled="busy" @click="counterparty = name">{{ name }}</el-button>
        </div>
        <label class="batch-review-field">
          <span>核实依据（选填）：</span>
          <input v-model.trim="reason" type="text" placeholder="选填，如：银行月度手续费回单核实" :disabled="busy" />
        </label>
      </div>
      <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
      <template #footer>
        <el-button :disabled="busy" @click="opened = false">取消</el-button>
        <el-button type="primary" :loading="busy" :disabled="busy || !selectedIds.length || !counterparty.trim()" @click="submit">确认批量核实（{{ selectedIds.length }} 条）</el-button>
      </template>
    </el-dialog>
  </div>
</template>
<style scoped>
.batch-review-bar { display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px; }
.batch-review-summary { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 12px; padding: 10px 14px; border: 1px solid #f3d19e; border-radius: 8px; background: #fdf6ec; font-size: 13px; color: #7c4a03; }
.batch-review-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 10px 0; }
.batch-review-table-wrap { max-height: 280px; overflow: auto; border: 1px solid #e2e8f0; border-radius: 6px; margin-bottom: 12px; }
.batch-review-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.batch-review-table th, .batch-review-table td { padding: 6px 8px; border-bottom: 1px solid #edf2f7; text-align: left; }
.batch-review-table th { position: sticky; top: 0; background: #f8fafc; font-weight: 600; }
.batch-review-table tbody tr { cursor: pointer; }
.batch-review-table tbody tr:hover { background: #f8fafc; }
.batch-review-form { display: flex; flex-direction: column; gap: 8px; margin-bottom: 10px; }
.batch-review-field { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 13px; }
.batch-review-field input { flex: 1; min-width: 240px; padding: 6px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 13px; }
.batch-review-chips { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12px; }
</style>
