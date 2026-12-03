<script setup lang="ts">
import { ref, watch } from 'vue'
import BusinessTable from './BusinessTable.vue'
import ActionDialog from './ActionDialog.vue'
import { read } from '../api'
import { money } from '../utils/money'
import { message } from '../utils/request'
import type { Command, Row } from '../types'

// BOM 单元材料预算：按装配单元对照已采购、待批和缺料估算，只提示不拦截。
const props = defineProps<{ projectId: number; revision: number; canEdit?: boolean }>()
const report = ref<Row | null>(null)
const error = ref('')
const command = ref<Command | null>(null)
async function load() {
  error.value = ''
  try { report.value = await read(`/business/projects/${props.projectId}/unit-budgets/`) }
  catch (e) { error.value = message(e) }
}
function edit() {
  const data = report.value
  if (!data) return
  command.value = {
    title: '设置单元预算', path: `/business/projects/${props.projectId}/unit-budgets/`, submitLabel: '保存单元预算',
    notice: { type: 'info', text: `按 BOM 装配单元分配材料预算，合计不能超过项目材料预算${data.materials_budget ? ` ¥${money(data.materials_budget)}` : ''}。留空表示该单元不设预算。` },
    fields: [
      { key: 'lines', label: '单元预算', type: 'rows', readonly: true, fields: [{ key: 'unit', label: '单元', readonly: true, displayOnly: true }, { key: 'budget', label: '预算（元）', optional: true, numeric: { scale: 2, min: 0 } }] },
      { key: 'reason', label: '调整原因', type: 'textarea', optional: true },
    ],
    initial: { lines: (data.rows as Row[]).map(row => ({ unit: row.unit, budget: row.budget ?? '' })) },
    prepare: form => ({ expected: data.expected, budgets: Object.fromEntries(((form.lines || []) as Row[]).filter(row => row.budget !== '' && row.budget != null).map(row => [row.unit, row.budget])), ...(form.reason ? { reason: form.reason } : {}) }),
  }
}
watch(() => [props.projectId, props.revision], load, { immediate: true })
</script>

<template>
  <section class="unit-budgets" aria-label="BOM 单元预算">
    <div class="heading"><h3>BOM 单元预算</h3><el-button v-if="canEdit" size="small" @click="edit" :disabled="!report">设置单元预算</el-button></div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <template v-if="report">
      <el-alert v-if="report.warnings.length" :title="report.warnings.join('；')" type="warning" :closable="false" show-icon role="alert" />
      <BusinessTable label="单元预算对照" :data="report.rows" stripe>
        <el-table-column prop="unit" label="单元" min-width="110" />
        <el-table-column label="单元预算" min-width="110" align="right"><template #default="{ row }">{{ money(row.budget, { placeholder: '未设置' }) }}</template></el-table-column>
        <el-table-column label="已采购" min-width="110" align="right"><template #default="{ row }">{{ money(row.purchased) }}</template></el-table-column>
        <el-table-column label="待批采购" min-width="100" align="right"><template #default="{ row }">{{ money(row.pending) }}</template></el-table-column>
        <el-table-column label="缺料估算" min-width="110" align="right"><template #default="{ row }">{{ money(row.estimate) }}<small v-if="row.unpriced" class="muted">（{{ row.unpriced }} 行无参考价）</small></template></el-table-column>
        <el-table-column label="预计合计" min-width="110" align="right"><template #default="{ row }"><strong :class="{ over: row.over }">{{ money(row.projected) }}</strong></template></el-table-column>
        <el-table-column label="余量" min-width="100" align="right"><template #default="{ row }"><span :class="{ over: row.remaining != null && Number(row.remaining) < 0 }">{{ money(row.remaining, { placeholder: '—' }) }}</span></template></el-table-column>
      </BusinessTable>
      <p class="muted note">已采购按关联本单元 BOM 行的已批准采购计算；缺料估算 = 缺料数量 × 参考价（有效协议价优先，否则最近成交价）。从共享库存直接领用的物料不计入单元。只作对照提示，采购审批仍按项目材料预算检查。</p>
    </template>
    <ActionDialog :command="command" @close="command = null" @saved="command = null; load()" />
  </section>
</template>

<style scoped>
.unit-budgets { margin-top: 22px; }
.heading { display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; }
.heading h3 { margin: 0; font-size: 15px; }
.over { color: var(--risk, #c0392b); font-weight: 600; }
.note { font-size: 12px; }
</style>
