<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import BusinessTable from './BusinessTable.vue'
import ActionDialog from './ActionDialog.vue'
import { read } from '../api'
import { purchasing } from '../session'
import { quantityText } from '../utils/quantity'
import { partTypeLabel } from '../product-categories'
import { message } from '../utils/request'
import { date, optionalReason, price, qty, remote, rows } from '../modules/shared'
import { termFields, termLabel } from '../modules/payment-terms'
import type { Command, Row } from '../types'

const props = defineProps<{ revision?: number }>()
const emit = defineEmits<{ changed: [] }>()

const items = ref<Row[]>([])
const loading = ref(false)
const error = ref('')
const search = ref('')
const showAll = ref(false)
const selectedIds = ref<number[]>([])
const command = ref<Command | null>(null)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const res = await read('/business/stocks/low-stock/', {
      ...(search.value.trim() ? { search: search.value.trim() } : {}),
      ...(showAll.value ? { all: 'true' } : {}),
    })
    items.value = (res?.results || []) as Row[]
    selectedIds.value = selectedIds.value.filter(id => items.value.some(row => Number(row.item) === id))
  } catch (e) {
    error.value = message(e)
  } finally {
    loading.value = false
  }
}

const deficitCount = computed(() => items.value.filter(r => Number(r.deficit) > 0).length)
const selectedRows = computed(() => items.value.filter(r => selectedIds.value.includes(Number(r.item))))

function toggleRow(itemId: number) {
  if (selectedIds.value.includes(itemId)) {
    selectedIds.value = selectedIds.value.filter(id => id !== itemId)
  } else {
    selectedIds.value = [...selectedIds.value, itemId]
  }
}

function selectAllDeficit() {
  selectedIds.value = items.value.filter(r => Number(r.deficit) > 0).map(r => Number(r.item))
}

function openReplenish(targetRows: Row[]) {
  const picked = targetRows.length ? targetRows : selectedRows.value
  if (!picked.length) return
  const supplierField = remote('supplier', '供应商', '/business/partners/', {
    remoteParams: { is_active: true },
    remoteFilter: p => p.kind !== 'customer',
    remoteLabel: p => `${p.code} · ${p.name} · ${termLabel(p)}`,
  })
  command.value = {
    title: '安全库存补货采购（公共备库）',
    path: '/business/purchases/replenish/',
    submitLabel: '生成补库采购草稿',
    notice: {
      type: 'info',
      text: '补货采购自动归属「公共安全库存备库」，不占用具体客户项目 BOM 或预算；到货后直接进入共享库存供所有项目领用。',
    },
    fields: [
      supplierField,
      date('due_date', '要求交期'),
      ...termFields(true),
      optionalReason('采购备注', '选填；如常规标准件安全库存补库'),
      rows('lines', '补库明细', [
        { key: 'item', label: '物料ID', hidden: true },
        { key: 'item_label', label: '物料', readonly: true, displayOnly: true },
        { ...qty, label: '补库数量', numeric: { scale: 3, min: 0.001 } },
        price,
      ]),
    ],
    initial: {
      lines: picked.map(row => ({
        item: row.item,
        item_label: `${row.item_code} · ${row.item_name}${row.specification ? `（${row.specification}）` : ''}`,
        quantity: Number(row.deficit) > 0 ? String(row.deficit) : String(row.safety_stock),
        unit_price: '',
      })),
    },
    prepare: data => ({
      supplier: data.supplier,
      due_date: data.due_date,
      ...(data.payment_term ? { payment_term: data.payment_term } : {}),
      ...(data.payment_days !== undefined && data.payment_days !== '' ? { payment_days: data.payment_days } : {}),
      note: data.reason || '标准件安全库存补库采购',
      lines: ((data.lines || []) as Row[]).map(l => ({
        item: l.item,
        quantity: l.quantity,
        unit_price: l.unit_price,
      })),
    }),
  }
}

function onSaved(res: Row) {
  command.value = null
  selectedIds.value = []
  ElMessage.success(`备库补货采购草稿 ${res?.code || ''} 已创建，请前往采购页提交审批。`)
  emit('changed')
  void load()
}

watch(() => props.revision, load)
watch(showAll, load)
onMounted(load)
</script>

<template>
  <section class="panel" aria-label="安全库存低位预警与补货">
    <header class="panel-heading">
      <div>
        <h2>安全库存低库存预警（当前 {{ deficitCount }} 项待补货）</h2>
        <p class="muted">
          在「基础资料 → 物料」中为常用标准件/耗材设置安全库存下限后，全仓现存与公共备库在途合计低于下限时自动预警。
        </p>
      </div>
      <div class="toolbar">
        <input v-model="search" type="search" aria-label="搜索安全库存物料" placeholder="编码 / 名称 / 规格 / 品牌" @keyup.enter="load" />
        <label class="inline-check"><input v-model="showAll" type="checkbox" />显示已达标物料</label>
        <el-button :loading="loading" @click="load">刷新列表</el-button>
        <template v-if="purchasing()">
          <el-button v-if="deficitCount" plain @click="selectAllDeficit">全选缺口物料</el-button>
          <el-button type="primary" :disabled="!selectedRows.length" @click="openReplenish(selectedRows)">
            一键生成备库采购单{{ selectedRows.length ? `（${selectedRows.length}）` : '' }}
          </el-button>
        </template>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <BusinessTable label="安全库存预警表" :data="items" stripe>
      <el-table-column v-if="purchasing()" label="选" width="46">
        <template #default="{ row }">
          <input
            type="checkbox"
            :aria-label="`选择补库 ${row.item_code}`"
            :checked="selectedIds.includes(Number(row.item))"
            @change="toggleRow(Number(row.item))"
          />
        </template>
      </el-table-column>
      <el-table-column prop="item_code" label="物料编码" width="130" />
      <el-table-column prop="item_name" label="物料名称" min-width="150" />
      <el-table-column prop="specification" label="规格" min-width="140" />
      <el-table-column prop="brand" label="品牌" width="100" />
      <el-table-column label="类别" width="90">
        <template #default="{ row }">{{ partTypeLabel(row.part_type) }}</template>
      </el-table-column>
      <el-table-column label="安全库存" width="100">
        <template #default="{ row }">{{ quantityText(row.safety_stock) }} {{ row.unit }}</template>
      </el-table-column>
      <el-table-column label="全仓现存" width="100">
        <template #default="{ row }">{{ quantityText(row.on_hand) }} {{ row.unit }}</template>
      </el-table-column>
      <el-table-column label="备库在途" width="100">
        <template #default="{ row }">{{ quantityText(row.incoming) }} {{ row.unit }}</template>
      </el-table-column>
      <el-table-column label="建议补库缺口" width="120">
        <template #default="{ row }">
          <strong :style="Number(row.deficit) > 0 ? 'color: var(--el-color-danger)' : 'color: var(--el-color-success)'">
            {{ Number(row.deficit) > 0 ? `${quantityText(row.deficit)} ${row.unit}` : '充足' }}
          </strong>
        </template>
      </el-table-column>
      <el-table-column v-if="purchasing()" label="操作" width="110" fixed="right">
        <template #default="{ row }">
          <el-button text type="primary" size="small" @click="openReplenish([row])">补库下单</el-button>
        </template>
      </el-table-column>
    </BusinessTable>
    <p v-if="!loading && !items.length" class="muted" style="margin-top: 12px">
      当前没有低于安全库存下限的物料。如需启用某标准件预警，请在基础资料中为其填写「安全库存下限」。
    </p>
    <ActionDialog :command="command" @close="command = null" @saved="onSaved" />
  </section>
</template>
