<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read } from '../api'
import { can } from '../session'
import { message } from '../utils/request'
import { quantityText } from '../utils/quantity'
import { money } from '../utils/money'
import type { Command, Row } from '../types'
import { moveDate } from '../modules/inventory'
import BusinessTable from './BusinessTable.vue'
import ActionDialog from './ActionDialog.vue'
import RemoteSelect from './RemoteSelect.vue'

const props = defineProps<{ revision?: number }>()
const emit = defineEmits<{ changed: [] }>()

const canOperate = computed(() => can(['admin', 'warehouse']))
const notCustomer = (p: Row) => p.kind !== 'customer'
const partner = ref<string | number>()
const search = ref('')
const includeSettled = ref(false)
const rows = ref<Row[]>([])
const valueVisible = ref(false)
const loading = ref(false)
const error = ref('')
const command = ref<Command | null>(null)
let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const res = await read('/business/stocks/outsource-balance/', {
      ...(partner.value != null && partner.value !== '' ? { partner: partner.value } : {}),
      ...(search.value.trim() ? { search: search.value.trim() } : {}),
      ...(includeSettled.value ? { include_settled: 'true' } : {}),
    })
    if (current !== generation) return
    rows.value = Array.isArray(res?.results) ? res.results : []
    valueVisible.value = Boolean(res?.value_visible)
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

function openIssue() {
  command.value = {
    title: '委外发料',
    path: '/business/stocks/outsource-issue/',
    fields: [
      { key: 'partner', label: '外协加工厂（供应商）', type: 'select', remotePath: '/business/partners/', remoteParams: { is_active: true }, remoteFilter: notCustomer },
      { key: 'stock', label: '发出库存行', type: 'select', remotePath: '/business/stocks/', remoteLabel: (s: Row) => `${s.item_code} · ${s.item_name}（${s.location}，在库 ${quantityText(s.quantity)}）` },
      { key: 'quantity', label: '发料数量', numeric: { scale: 3, min: 0.001 } },
      moveDate('发料日期'),
      { key: 'project', label: '关联项目（选填）', type: 'select', optional: true, remotePath: '/business/projects/', remoteFilter: (p: Row) => !['closed', 'cancelled'].includes(String(p.status)) },
      { key: 'reason', label: '外协工序 / 说明', optional: true, placeholder: '如：喷涂、阳极氧化、热处理' },
      { key: 'remark', label: '备注', optional: true },
    ],
    notice: { type: 'info', text: '委外发料仅扣减本仓在库并记入该外协厂代管余额，不计作项目消耗；加工回厂后点「委外回料」按原成本入库。' },
  }
}

async function openReturn(row?: Row) {
  let locs: string[]
  try { locs = await read('/business/stocks/locations/') } catch { locs = [] }
  command.value = {
    title: '委外回料入库',
    path: '/business/stocks/outsource-return/',
    subject: row ? `${row.partner_name} · ${row.item_code} ${row.item_name}` : undefined,
    fields: [
      ...(row ? [] : [
        { key: 'partner', label: '外协加工厂', type: 'select' as const, remotePath: '/business/partners/', remoteFilter: notCustomer },
        { key: 'item', label: '回料物料', type: 'select' as const, remotePath: '/business/items/' },
      ]),
      { key: 'quantity', label: '回料数量', numeric: { scale: 3, min: 0.001 }, initial: row ? String(row.held) : '' },
      moveDate('回料日期'),
      { key: 'location', label: '入库库位', initial: locs[0] || '主仓', placeholder: locs.length ? `已有库位：${locs.slice(0, 6).join('、')}` : '主仓' },
      { key: 'new_location', label: '确认使用新库位（库位未曾用过时勾选）', type: 'boolean', optional: true, initial: false },
      { key: 'reason', label: '回料说明', optional: true, placeholder: '如：氧化加工完成回厂验收合格' },
      { key: 'remark', label: '备注', optional: true },
    ],
    initial: row ? { quantity: String(row.held), location: locs[0] || '主仓', new_location: false } : { location: locs[0] || '主仓', new_location: false },
    prepare: data => ({
      ...data,
      ...(row ? { partner: row.partner, item: row.item } : {}),
    }),
  }
}

function onSaved() {
  ElMessage.success('委外收发已记录。')
  emit('changed')
  void load()
}

watch(() => props.revision, () => { void load() })
void load()
</script>
<template>
  <section class="panel outsource-panel" aria-label="委外收发与外协代管余额">
    <div class="os-header">
      <div>
        <h2>委外收发与代管余额</h2>
        <p class="muted">发给外协厂进行喷涂、电镀、热处理、机加等工序的物料在此登记发料与回料，实时掌握各外协厂在手代管数量。</p>
      </div>
      <div class="toolbar">
        <el-button v-if="canOperate" type="primary" @click="openIssue">委外发料</el-button>
        <el-button v-if="canOperate" @click="openReturn()">委外回料</el-button>
        <el-button :loading="loading" @click="load">刷新</el-button>
      </div>
    </div>
    <form class="toolbar os-filters" @submit.prevent="load">
      <label class="os-picker"><span>外协厂</span><RemoteSelect v-model="partner" path="/business/partners/" label="筛选外协厂" :accept="notCustomer" commit-on-select @update:model-value="load" /></label>
      <input v-model="search" type="search" aria-label="搜索委外代管物料" placeholder="搜索外协厂、物料编码或名称" />
      <label class="inline-check"><input v-model="includeSettled" type="checkbox" @change="load" />包含已清零记录</label>
      <el-button native-type="submit" :loading="loading">筛选</el-button>
    </form>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <BusinessTable label="外协厂代管物料余额" :data="rows" :aria-busy="loading" stripe>
      <el-table-column prop="partner_name" label="外协厂" min-width="150" />
      <el-table-column prop="item_code" label="物料编码" min-width="110" />
      <el-table-column prop="item_name" label="物料名称" min-width="160" />
      <el-table-column label="累计发料" width="100"><template #default="{ row }">{{ quantityText(row.issued) }}</template></el-table-column>
      <el-table-column label="累计回料" width="100"><template #default="{ row }">{{ quantityText(row.returned) }}</template></el-table-column>
      <el-table-column label="外协在手余额" width="120"><template #default="{ row }"><strong>{{ quantityText(row.held) }}</strong> {{ row.unit }}</template></el-table-column>
      <el-table-column v-if="valueVisible" label="代管成本（元）" width="120"><template #default="{ row }">{{ money(row.value) }}</template></el-table-column>
      <el-table-column v-if="canOperate" label="操作" width="110" fixed="right">
        <template #default="{ row }">
          <el-button v-if="Number(row.held) > 0" size="small" type="primary" plain @click="openReturn(row)">登记回料</el-button>
          <span v-else class="muted">已结清</span>
        </template>
      </el-table-column>
    </BusinessTable>
    <ActionDialog :command="command" @close="command = null" @saved="onSaved" />
  </section>
</template>
<style scoped>
.os-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.os-filters { margin-bottom: 12px; align-items: center; gap: 10px; }
.os-picker { display: flex; align-items: center; gap: 8px; }
.os-picker :deep(.remote-select) { width: min(260px, 70vw); }
</style>
