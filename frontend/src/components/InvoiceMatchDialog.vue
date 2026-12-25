<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'

const opened = defineModel<boolean>({ required: true })
const emit = defineEmits<{ saved: [] }>()
const rows = ref<Row[]>([])
const unmatched = ref<Row[]>([])
const chosen = ref<number[]>([])
const busy = ref(false)
const error = ref('')
let generation = 0
let confirmationKey = ''
const allChosen = computed(() => !!rows.value.length && chosen.value.length === rows.value.length)

watch(opened, async value => {
  const id = ++generation
  if (!value) return
  rows.value = []
  unmatched.value = []
  chosen.value = []
  error.value = ''
  busy.value = true
  confirmationKey = requestKey()
  try {
    const data = await read('/business/invoices/match/')
    if (id !== generation) return
    rows.value = data.results || []
    unmatched.value = data.unmatched || []
    chosen.value = rows.value.map(row => row.invoice)
  } catch (e) { if (id === generation) error.value = message(e) } finally { if (id === generation) busy.value = false }
}, { immediate: true })
// 勾选变化后是另一次提交，换新的幂等键；同一选择因网络问题重试仍沿用原键。
watch(chosen, () => { confirmationKey = requestKey() })

function toggleAll() {
  chosen.value = allChosen.value ? [] : rows.value.map(row => row.invoice)
}

async function submit() {
  if (busy.value || !chosen.value.length) return
  busy.value = true
  error.value = ''
  const links = rows.value.filter(row => chosen.value.includes(row.invoice)).map(row => ({
    invoice: row.invoice,
    ...(row.allocations ? { allocations: row.allocations } : { [row.direction === 'output' ? 'sale' : 'purchase']: row.target }),
    ...(row.entry ? { entry: row.entry } : {}),
  }))
  try {
    const data = await write('/business/invoices/match/', { links }, confirmationKey)
    ElMessage.success(`已关联 ${data.count} 张发票。`)
    opened.value = false
    emit('saved')
  } catch (e) { error.value = message(e) } finally { busy.value = false }
}
</script>

<template>
  <el-dialog v-model="opened" title="自动匹配关联单据" width="min(1000px, 94vw)" :close-on-click-modal="false">
    <p>检查所有未关联单据的有效发票，供应商发票按已对账未开票的金额和备注单号匹配，客户发票按备注单号、金额、仅剩的未开完票合同匹配。请核对匹配依据，取消勾选不正确的行，再确认关联。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <p v-if="busy && !rows.length" role="status">正在匹配…</p>
    <p v-else-if="!rows.length && !error" role="status">没有可以自动匹配的发票。</p>
    <template v-if="rows.length">
      <label class="match-all"><input type="checkbox" :checked="allChosen" :disabled="busy" @change="toggleAll" />全选（已选 {{ chosen.length }} / {{ rows.length }} 张）</label>
      <BusinessTable label="自动匹配结果" :data="rows" max-height="420">
        <el-table-column label="选" width="46">
          <template #default="{ row }"><input v-model="chosen" type="checkbox" :value="row.invoice" :disabled="busy" :aria-label="`选择发票 ${row.invoice_number}`" /></template>
        </el-table-column>
        <el-table-column label="发票" min-width="190">
          <template #default="{ row }">{{ row.invoice_number }}<small class="record-secondary">{{ row.direction_label }} · {{ row.invoice_date }}</small></template>
        </el-table-column>
        <el-table-column prop="partner_name" label="往来单位" min-width="150" />
        <el-table-column label="含税金额" width="120" align="right"><template #default="{ row }">{{ money(row.amount) }}</template></el-table-column>
        <el-table-column label="匹配到" min-width="180">
          <template #default="{ row }">{{ row.target_code }} · {{ row.target_name }}<small v-if="row.entry_title" class="record-secondary">节点 {{ row.entry_title }}</small></template>
        </el-table-column>
        <el-table-column prop="basis" label="匹配依据" min-width="170" />
      </BusinessTable>
    </template>
    <details v-if="unmatched.length" class="match-rest">
      <summary>另有 {{ unmatched.length }} 张无法唯一确定，请在发票台账逐张点「关联单据」</summary>
      <p v-for="row in unmatched" :key="row.invoice">{{ row.invoice_number }} · {{ row.partner_name }} · ¥ {{ money(row.amount) }}<template v-if="row.reason">：{{ row.reason }}</template></p>
    </details>
    <template #footer>
      <el-button :disabled="busy" @click="opened = false">关闭</el-button>
      <el-button type="primary" :loading="busy" :disabled="!chosen.length" @click="submit">关联所选 {{ chosen.length }} 张</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.match-all { display: inline-flex; align-items: center; gap: 6px; margin-bottom: 8px; }
.match-rest { margin-top: 12px; }
.match-rest p { margin: 4px 0; }
</style>
