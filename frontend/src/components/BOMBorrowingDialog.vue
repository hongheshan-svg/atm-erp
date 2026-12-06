<script setup lang="ts">
import { ref, watch } from 'vue'
import { read } from '../api'
import { warehouse } from '../modules/shared'
import { quantityText as qty } from '../utils/quantity'
import { message } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'

const props = defineProps<{
  projectId: number
  itemId: number | null
}>()

const emit = defineEmits<{ close: [] }>()

const data = ref<Row | null>(null)
const loading = ref(false)
const error = ref('')
let generation = 0

async function load() {
  if (!props.itemId) {
    data.value = null
    return
  }
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const res = await read(`/business/projects/${props.projectId}/bom-borrowing/`, { item: props.itemId })
    if (current === generation) data.value = res
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

watch(() => [props.projectId, props.itemId], load, { immediate: true })
</script>
<template>
  <el-dialog :model-value="Boolean(itemId)" title="跨项目同料借调与在库替代料" width="min(840px, 94vw)" @close="emit('close')">
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <div v-else-if="data" class="borrow-body" :aria-busy="loading">
      <p class="borrow-summary">
        <strong>{{ data.item.name }}</strong>（{{ [data.item.code, data.item.specification, data.item.drawing_number ? `图号 ${data.item.drawing_number}` : ''].filter(Boolean).join(' · ') }}）
        · 本项目最早需求：<strong>{{ data.my_required_date || '未设置' }}</strong> · 全库现有总量：<strong>{{ qty(data.total_stock) }} {{ data.item.unit }}</strong>
      </p>

      <h4>1. 其他项目已到货待领池（可协商借调）</h4>
      <BusinessTable label="可协商借调项目" :data="data.borrowable_projects || []" empty-text="暂无其他项目持有该物料的已到货未领库存">
        <el-table-column label="持有项目" min-width="180">
          <template #default="{ row }"><strong>{{ row.project_name }}</strong> <small class="muted">{{ row.project_code }}</small></template>
        </el-table-column>
        <el-table-column label="对方需求 / 交期" width="140">
          <template #default="{ row }">{{ row.their_required_date || row.project_due_date || '未设置' }}</template>
        </el-table-column>
        <el-table-column label="已到未领量" width="115" align="right">
          <template #default="{ row }"><strong>{{ qty(row.claimed_quantity) }} {{ data.item.unit }}</strong></template>
        </el-table-column>
        <el-table-column label="借调建议" min-width="150">
          <template #default="{ row }">
            <el-tag v-if="row.later_than_mine" size="small" type="success">晚于本项目 {{ row.days_slack }} 天 · 可优先借调</el-tag>
            <el-tag v-else size="small" type="warning">对方交期较紧 · 需协商确认</el-tag>
          </template>
        </el-table-column>
      </BusinessTable>
      <p v-if="data.borrowable_projects?.length" class="muted borrow-tip">
        协商同意后，仓管可直接「按 BOM 领料」借用（系统会自动提示并留痕跨项目占用），被借项目 BOM 缺口会自动回升以提醒采购补单。
        <router-link v-if="warehouse()" :to="{ path: '/inventory', query: { project: String(projectId), issue: 'bom' } }" @click="emit('close')">前往按 BOM 领料 →</router-link>
      </p>

      <h4>2. 同规格 / 同图号在库可替代物料</h4>
      <BusinessTable label="在库可替代物料" :data="data.substitute_stocks || []" empty-text="库房暂无同图号、同规格或同品牌同类的其他在库物料">
        <el-table-column label="在库物料" min-width="190">
          <template #default="{ row }">
            <strong>{{ row.item_name }}</strong>
            <small class="b-sub">{{ [row.item_code, row.specification, row.brand].filter(Boolean).join(' · ') }}</small>
          </template>
        </el-table-column>
        <el-table-column label="匹配依据" width="130">
          <template #default="{ row }"><el-tag size="small" type="info">{{ row.match_reason }}</el-tag></template>
        </el-table-column>
        <el-table-column label="在库量 / 库位" width="150" align="right">
          <template #default="{ row }">
            <strong>{{ qty(row.stock_quantity) }} {{ row.unit }}</strong>
            <small v-if="row.locations?.length" class="b-sub">{{ row.locations.join('、') }}</small>
          </template>
        </el-table-column>
        <el-table-column label="库龄提示" width="120">
          <template #default="{ row }">
            <el-tag v-if="row.idle_days >= 90" size="small" type="warning">呆滞 {{ row.idle_days }} 天</el-tag>
            <span v-else class="muted">正常在库</span>
          </template>
        </el-table-column>
      </BusinessTable>
    </div>
    <template #footer><el-button @click="emit('close')">关闭</el-button></template>
  </el-dialog>
</template>
<style scoped>
.borrow-body { display: grid; gap: 10px; }
.borrow-body h4 { margin: 8px 0 0; font-size: 14px; }
.borrow-summary { margin: 0; padding: 8px 12px; border: 1px solid var(--surface-border); border-radius: 6px; background: var(--surface); font-size: 13px; }
.borrow-tip { margin: 0; font-size: 12px; }
.b-sub { display: block; color: var(--mute); font-size: 12px; }
</style>
