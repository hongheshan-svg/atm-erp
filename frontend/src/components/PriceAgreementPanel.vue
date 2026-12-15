<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import BusinessTable from './BusinessTable.vue'
import ActionDialog from './ActionDialog.vue'
import { read } from '../api'
import { can } from '../session'
import { money } from '../utils/money'
import { message } from '../utils/request'
import { date, item, price, remote, t } from '../modules/shared'
import type { Command, Row } from '../types'

// 供应商协议价（框架协议 / 年度价格）：下单与审批时作为参考价，高于协议价批准须写原因。采购经理、经理维护。
const props = defineProps<{ revision?: number }>()
const rowsData = ref<Row[]>([])
const search = ref('')
const activeOnly = ref(true)
const loading = ref(false)
const error = ref('')
const command = ref<Command | null>(null)
const editable = () => can(['admin', 'general_manager', 'manager', 'purchase_manager'])
async function load() {
  loading.value = true
  error.value = ''
  try { rowsData.value = await read('/business/price-agreements/', { ...(search.value.trim() ? { search: search.value.trim() } : {}), ...(activeOnly.value ? { active: 'true' } : {}) }) }
  catch (e) { error.value = message(e) }
  finally { loading.value = false }
}
function add() {
  command.value = {
    title: '新增协议价', path: '/business/price-agreements/', submitLabel: '保存协议价',
    notice: { type: 'info', text: '同一供应商同一物料的有效期不能重叠；调价请先删除旧协议再新增。' },
    fields: [
      remote('supplier', '供应商', '/business/partners/', { remoteParams: { is_active: true }, remoteFilter: (p: Row) => p.kind !== 'customer' }),
      item(), { ...price, label: '协议含税单价（元）' }, date('valid_from', '生效日期'), { ...date('valid_to', '截止日期'), optional: true }, { ...t('note', '协议编号 / 说明'), optional: true },
    ],
    prepare: data => ({ supplier: data.supplier, item: data.item, unit_price: data.unit_price, valid_from: data.valid_from, ...(data.valid_to ? { valid_to: data.valid_to } : {}), note: data.note || '' }),
  }
}
function remove(row: Row) {
  command.value = { title: `删除协议价 · ${row.item_code} · ${row.supplier_name}`, path: `/business/price-agreements/${row.id}/remove/`, fields: [{ ...t('reason', '删除原因'), type: 'textarea' }] }
}
watch(() => props.revision, load)
watch(activeOnly, load)
onMounted(load)
</script>

<template>
  <section class="panel" aria-label="供应商协议价">
    <header class="panel-heading">
      <div>
        <h2>供应商协议价</h2>
        <p class="muted">年度价格或框架协议的约定单价。从 BOM 下单时作为参考价显示；采购审批时，明细单价高于同一供应商的有效协议价须写明原因。</p>
      </div>
      <div class="toolbar">
        <input v-model="search" type="search" aria-label="搜索协议价" placeholder="物料编码 / 名称 / 供应商" @keyup.enter="load" />
        <label class="inline-check"><input v-model="activeOnly" type="checkbox" />只看有效期内</label>
        <el-button :loading="loading" @click="load">刷新</el-button>
        <el-button v-if="editable()" type="primary" @click="add">新增协议价</el-button>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <BusinessTable label="协议价列表" :data="rowsData" stripe>
      <el-table-column label="物料" min-width="180"><template #default="{ row }">{{ row.item_code }} · {{ row.item_name }}<span v-if="row.specification" class="muted"> · {{ row.specification }}</span></template></el-table-column>
      <el-table-column prop="supplier_name" label="供应商" min-width="140" show-overflow-tooltip />
      <el-table-column label="协议单价" width="110" align="right"><template #default="{ row }">¥{{ money(row.unit_price) }}</template></el-table-column>
      <el-table-column label="有效期" min-width="170"><template #default="{ row }">{{ row.valid_from }} ~ {{ row.valid_to || '长期' }}<span v-if="!row.active" class="muted">（不在有效期）</span></template></el-table-column>
      <el-table-column prop="note" label="说明" min-width="140" show-overflow-tooltip />
      <el-table-column v-if="editable()" label="操作" width="80" fixed="right"><template #default="{ row }"><el-button text type="danger" size="small" @click="remove(row)">删除</el-button></template></el-table-column>
    </BusinessTable>
    <p v-if="!loading && !rowsData.length" class="muted">没有协议价。</p>
    <ActionDialog :command="command" @close="command = null" @saved="command = null; load()" />
  </section>
</template>
