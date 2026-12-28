<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { can } from '../session'
import { quantityText } from '../utils/quantity'
import { message, requestKey } from '../utils/request'
import type { Command, Row } from '../types'
import { moveDate } from '../modules/inventory'
import ActionDialog from './ActionDialog.vue'
import BusinessTable from './BusinessTable.vue'
import QRLabelDialog from './QRLabelDialog.vue'

const props = defineProps<{ revision?: number }>()
const emit = defineEmits<{ changed: [] }>()

const canWarehouse = computed(() => can(['admin', 'warehouse']))
const canApprove = computed(() => can(['warehouse', 'general_manager', 'manager']))
const canSetZeroGainCost = computed(() => can(['general_manager', 'manager']))

// 1. 扫码定位 & 库位调拨 & 二维码打印
const scanInput = ref('')
const scanResults = ref<Row[]>([])
const scanBusy = ref(false)
const scanError = ref('')
const qrOpen = ref(false)
const qrStocks = ref<Row[]>([])
const command = ref<Command | null>(null)

// 2. 批量盘点单
const batches = ref<Row[]>([])
const batchesLoading = ref(false)
const batchError = ref('')
const activeBatch = ref<Row | null>(null)
const countedDraft = ref<Record<number, string>>({})
const lineNotes = ref<Record<number, string>>({})
const unitCosts = ref<Record<number, string>>({})
const submitBusy = ref(false)
const approveBusy = ref(false)
let generation = 0

function parseScanQuery(raw: string) {
  const cleaned = raw.trim()
  if (cleaned.startsWith('ERP|')) {
    const parts = cleaned.split('|')
    return { code: parts[1] || '', location: parts[2] || '' }
  }
  return { code: cleaned, location: '' }
}

async function runScanLookup() {
  const parsed = parseScanQuery(scanInput.value)
  if (!parsed.code) return
  scanBusy.value = true
  scanError.value = ''
  try {
    const params: Record<string, string | number> = { search: parsed.code, page_size: 20 }
    if (parsed.location) params.location = parsed.location
    const res = await read('/business/stocks/', params)
    scanResults.value = res?.results || []
    if (!scanResults.value.length) ElMessage.info(`未找到匹配「${parsed.code}」的库存记录。`)
  } catch (e) {
    scanError.value = message(e)
  } finally {
    scanBusy.value = false
  }
}

async function openTransfer(stockRow?: Row) {
  scanError.value = ''
  try {
    const [stockRes, locs] = await Promise.all([
      stockRow ? Promise.resolve({ results: [stockRow] }) : read('/business/stocks/', { page_size: 100 }),
      read('/business/stocks/locations/'),
    ])
    const rows = (stockRes?.results || []).filter((s: Row) => Number(s.quantity) > 0)
    if (!rows.length) {
      ElMessage.info('当前没有可用库存可调拨。')
      return
    }
    const existingLocs: string[] = Array.isArray(locs) ? locs : []
    command.value = {
      title: '库位间调拨（保持成本与总量不变）',
      path: '/business/stocks/transfer/',
      fields: [
        {
          key: 'stock',
          label: '源库位库存行',
          type: 'select',
          initial: stockRow ? stockRow.id : rows[0].id,
          options: rows.map((s: Row) => ({
            value: s.id,
            label: `${s.item_code} ${s.item_name} · ${s.location || '默认库位'}（可用 ${quantityText(s.quantity)}）`,
          })),
        },
        { key: 'quantity', label: '调拨数量', initial: stockRow ? String(stockRow.quantity) : '1' },
        moveDate('调拨日期'),
        {
          key: 'target_location',
          label: '目标库位',
          placeholder: existingLocs.length ? `已有库位：${existingLocs.slice(0, 6).join('、')}` : '如：B-02-01',
        },
        { key: 'new_location', label: '允许新建目标库位', type: 'boolean', initial: true },
        { key: 'reason', label: '调拨原因（选填）', optional: true, placeholder: '如：整理货架移库' },
      ],
    }
  } catch (e) {
    scanError.value = message(e)
  }
}

async function openPrintLabels(rows?: Row[]) {
  try {
    if (rows && rows.length) {
      qrStocks.value = rows
    } else {
      const res = await read('/business/stocks/', { page_size: 36 })
      qrStocks.value = (res?.results || []).filter((s: Row) => Number(s.quantity) > 0)
    }
    if (!qrStocks.value.length) {
      ElMessage.info('当前没有库存行可打印标签。')
      return
    }
    qrOpen.value = true
  } catch (e) {
    scanError.value = message(e)
  }
}

async function loadBatches() {
  const current = ++generation
  batchesLoading.value = true
  batchError.value = ''
  try {
    const res = await read('/business/stocks/stocktakes/')
    if (current === generation) batches.value = res?.results || []
  } catch (e) {
    if (current === generation) batchError.value = message(e)
  } finally {
    if (current === generation) batchesLoading.value = false
  }
}

async function openCreateStocktake() {
  try {
    const locs = await read('/business/stocks/locations/')
    const options = [{ value: '', label: '全仓所有库位' }, ...(Array.isArray(locs) ? locs.map((l: string) => ({ value: l, label: l })) : [])]
    command.value = {
      title: '新建批量盘点单（锁定账面快照）',
      path: '/business/stocks/stocktakes/',
      fields: [
        { key: 'location', label: '盘点库位范围', type: 'select', options, initial: '', optional: true },
        { key: 'include_zero', label: '包含零库存历史库位行', type: 'boolean', initial: false },
        { key: 'note', label: '盘点说明（选填）', optional: true, placeholder: '如：月度常规抽盘' },
      ],
    }
  } catch (e) {
    batchError.value = message(e)
  }
}

async function openBatchDetail(batchId: number) {
  batchError.value = ''
  try {
    const detail = await read(`/business/stocks/stocktakes/${batchId}/`)
    activeBatch.value = detail
    const nextCounted: Record<number, string> = {}
    const nextNotes: Record<number, string> = {}
    for (const line of detail.lines || []) {
      nextCounted[line.id] = String(line.counted_quantity ?? line.book_quantity ?? '0')
      nextNotes[line.id] = String(line.note || '')
    }
    countedDraft.value = nextCounted
    lineNotes.value = nextNotes
    unitCosts.value = {}
  } catch (e) {
    batchError.value = message(e)
  }
}

async function submitBatchCounts() {
  if (!activeBatch.value || submitBusy.value) return
  submitBusy.value = true
  batchError.value = ''
  try {
    const lines = (activeBatch.value.lines || []).map((line: Row) => ({
      line: line.id,
      counted_quantity: countedDraft.value[line.id] ?? line.book_quantity,
      note: lineNotes.value[line.id] || '',
    }))
    await write(`/business/stocks/stocktakes/${activeBatch.value.id}/submit/`, { lines }, requestKey())
    ElMessage.success('实盘数已保存并提交审核过账。')
    await openBatchDetail(activeBatch.value.id)
    await loadBatches()
  } catch (e) {
    batchError.value = message(e)
  } finally {
    submitBusy.value = false
  }
}

async function approveBatch() {
  if (!activeBatch.value || approveBusy.value) return
  approveBusy.value = true
  batchError.value = ''
  try {
    const costs: Record<string, string> = {}
    for (const [k, v] of Object.entries(unitCosts.value)) {
      if (String(v).trim() !== '') costs[k] = String(v).trim()
    }
    const res = await write(
      `/business/stocks/stocktakes/${activeBatch.value.id}/approve/`,
      { reason: `批量盘点过账 ${activeBatch.value.code}`, unit_costs: costs },
      requestKey(),
    )
    ElMessage.success(`盘点单已过账，共调整 ${res.adjusted} 条库存差异。`)
    await openBatchDetail(activeBatch.value.id)
    await loadBatches()
    emit('changed')
  } catch (e) {
    batchError.value = message(e)
  } finally {
    approveBusy.value = false
  }
}

function openCancelBatch(batch: Row) {
  command.value = {
    title: `取消盘点单 · ${batch.code}`,
    path: `/business/stocks/stocktakes/${batch.id}/cancel/`,
    fields: [{ key: 'reason', label: '取消原因', placeholder: '如：盘点期间有紧急领料，需重开快照' }],
  }
}

function onSaved() {
  command.value = null
  void loadBatches()
  if (activeBatch.value) void openBatchDetail(activeBatch.value.id)
  if (scanInput.value.trim()) void runScanLookup()
  emit('changed')
}

watch(() => props.revision, () => { void loadBatches() })
onBeforeUnmount(() => { generation++ })
void loadBatches()
</script>

<template>
  <div class="st-wrap">
    <section class="panel" aria-label="扫码快速定位与库位调拨">
      <div class="st-head">
        <div>
          <h2>扫码快速定位 · 库位调拨 · 二维码标签</h2>
          <p class="muted">支持 USB/蓝牙键盘口扫码枪直接扫入二维码标签（格式 <code>ERP|物料编码|库位</code>）或物料编号，快速定位并移库调拨。</p>
        </div>
        <div class="toolbar">
          <el-button v-if="canWarehouse" type="primary" @click="openTransfer()">库位间调拨</el-button>
          <el-button plain @click="openPrintLabels()">批量打印二维码标签</el-button>
        </div>
      </div>

      <form class="st-scan-bar" @submit.prevent="runScanLookup">
        <input
          v-model="scanInput"
          type="text"
          class="st-scan-input"
          placeholder="扫码枪聚焦此处直接扫码，或输入物料编号/名称后按回车…"
          aria-label="扫码或物料定位输入"
        />
        <el-button type="primary" plain native-type="submit" :loading="scanBusy">定位库存</el-button>
        <el-button v-if="scanResults.length" plain @click="openPrintLabels(scanResults)">打印定位结果标签</el-button>
      </form>
      <el-alert v-if="scanError" :title="scanError" type="error" :closable="false" style="margin-top: 8px" />

      <BusinessTable v-if="scanResults.length" label="扫码定位结果" :data="scanResults" stripe style="margin-top: 10px">
        <el-table-column label="物料" min-width="200">
          <template #default="{ row }">
            <strong>{{ row.item_code }}</strong> · {{ row.item_name }}
            <small v-if="row.item_specification" class="record-secondary">{{ row.item_specification }}</small>
          </template>
        </el-table-column>
        <el-table-column label="库位" prop="location" width="120" />
        <el-table-column label="当前可用数" width="120" align="right">
          <template #default="{ row }">{{ quantityText(row.quantity) }} {{ row.item_unit || '' }}</template>
        </el-table-column>
        <el-table-column label="快捷操作" width="200" fixed="right">
          <template #default="{ row }">
            <div class="toolbar">
              <el-button v-if="canWarehouse && Number(row.quantity) > 0" size="small" type="primary" plain @click="openTransfer(row)">调拨移库</el-button>
              <el-button size="small" plain @click="openPrintLabels([row])">打二维码</el-button>
            </div>
          </template>
        </el-table-column>
      </BusinessTable>
    </section>

    <section class="panel" aria-label="批量库位盘点单">
      <div class="st-head">
        <div>
          <h2>批量库位盘点单</h2>
          <p class="muted">先按库位生成账面快照，逐行录入实盘数查看差异，最后一键审核过账生成盘盈/盘亏流水（期间库存变动会自动防覆盖拦截）。</p>
        </div>
        <div class="toolbar">
          <el-button :loading="batchesLoading" @click="loadBatches">刷新</el-button>
          <el-button v-if="canWarehouse" type="primary" @click="openCreateStocktake">新建批量盘点单</el-button>
        </div>
      </div>

      <el-alert v-if="batchError" :title="batchError" type="error" :closable="false" />
      <p v-if="!batchesLoading && !batches.length" class="muted">暂无批量盘点单。</p>

      <BusinessTable v-if="batches.length" label="盘点单列表" :data="batches" :numbered="true" stripe>
        <el-table-column label="盘点单号" prop="code" width="175" />
        <el-table-column label="盘点范围" width="120">
          <template #default="{ row }">{{ row.location || '全仓' }}</template>
        </el-table-column>
        <el-table-column label="状态" prop="status_label" width="110" />
        <el-table-column label="行数 / 差异行" width="130" align="right">
          <template #default="{ row }">{{ row.line_count }} / <strong>{{ row.variance_count }}</strong></template>
        </el-table-column>
        <el-table-column label="制单 / 过账人" min-width="150">
          <template #default="{ row }">{{ row.created_by_name }}{{ row.approved_by_name ? ` → ${row.approved_by_name}` : '' }}</template>
        </el-table-column>
        <el-table-column label="备注" prop="note" min-width="140" />
        <el-table-column label="操作" width="160" fixed="right">
          <template #default="{ row }">
            <div class="toolbar">
              <el-button size="small" type="primary" plain @click="openBatchDetail(row.id)">
                {{ row.status === 'draft' || row.status === 'submitted' ? '录入/审核' : '查看' }}
              </el-button>
              <el-button v-if="canWarehouse && ['draft', 'submitted'].includes(row.status)" size="small" type="danger" text @click="openCancelBatch(row)">取消</el-button>
            </div>
          </template>
        </el-table-column>
      </BusinessTable>

      <div v-if="activeBatch" class="st-detail">
        <div class="st-head">
          <div>
            <h3>盘点明细 · {{ activeBatch.code }}（{{ activeBatch.status_label }}）</h3>
            <p class="muted">范围：{{ activeBatch.location || '全仓' }} · 共 {{ activeBatch.lines?.length || 0 }} 行</p>
          </div>
          <div class="toolbar">
            <el-button
              v-if="canWarehouse && ['draft', 'submitted'].includes(activeBatch.status)"
              type="primary"
              :loading="submitBusy"
              @click="submitBatchCounts"
            >保存实盘数并提交审核</el-button>
            <el-button
              v-if="canApprove && activeBatch.status === 'submitted'"
              type="success"
              :loading="approveBusy"
              @click="approveBatch"
            >审核过账（生成盘点流水）</el-button>
            <el-button @click="activeBatch = null">收起明细</el-button>
          </div>
        </div>

        <BusinessTable label="盘点明细行" :data="activeBatch.lines || []" :numbered="true" stripe>
          <el-table-column label="物料" min-width="190">
            <template #default="{ row }">
              <strong>{{ row.item_code }}</strong> · {{ row.item_name }}
              <small v-if="row.specification" class="record-secondary">{{ row.specification }}</small>
            </template>
          </el-table-column>
          <el-table-column label="库位" prop="location" width="110" />
          <el-table-column label="账面快照" width="100" align="right">
            <template #default="{ row }">{{ quantityText(row.book_quantity) }}</template>
          </el-table-column>
          <el-table-column label="实盘数" width="130">
            <template #default="{ row }">
              <input
                v-if="canWarehouse && ['draft', 'submitted'].includes(activeBatch.status)"
                v-model="countedDraft[row.id]"
                type="number"
                step="0.001"
                min="0"
                class="st-num-input"
                :aria-label="`实盘数 ${row.item_code}`"
              />
              <span v-else>{{ quantityText(row.counted_quantity) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="差异" width="100" align="right">
            <template #default="{ row }">
              <span
                :class="Number(countedDraft[row.id] ?? row.counted_quantity) - Number(row.book_quantity) !== 0 ? 'st-diff' : ''"
              >
                {{ (Number(countedDraft[row.id] ?? row.counted_quantity) - Number(row.book_quantity)).toFixed(3).replace(/\.?0+$/, '') }}
              </span>
            </template>
          </el-table-column>
          <el-table-column v-if="canSetZeroGainCost && activeBatch.status === 'submitted'" label="零库存盘盈单价" width="130">
            <template #default="{ row }">
              <input
                v-if="Number(row.book_quantity) === 0 && Number(row.counted_quantity) > 0"
                v-model="unitCosts[row.id]"
                type="number"
                step="0.01"
                min="0"
                placeholder="必填"
                class="st-num-input"
                :aria-label="`零库存盘盈单价 ${row.item_code}`"
              />
              <span v-else>—</span>
            </template>
          </el-table-column>
          <el-table-column label="行备注" min-width="140">
            <template #default="{ row }">
              <input
                v-if="canWarehouse && ['draft', 'submitted'].includes(activeBatch.status)"
                v-model="lineNotes[row.id]"
                type="text"
                class="st-note-input"
                placeholder="差异原因"
              />
              <span v-else>{{ row.note || '—' }}</span>
            </template>
          </el-table-column>
        </BusinessTable>
      </div>
    </section>

    <QRLabelDialog :open="qrOpen" :stocks="qrStocks" @close="qrOpen = false" />
    <ActionDialog :command="command" @close="command = null" @saved="onSaved" />
  </div>
</template>

<style scoped>
.st-wrap { display: flex; flex-direction: column; gap: 16px; }
.st-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 10px; margin-bottom: 12px; }
.st-head h2, .st-head h3 { margin: 0 0 4px; font-size: 17px; }
.st-head p { margin: 0; font-size: 13px; }
.st-scan-bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.st-scan-input { flex: 1; min-width: 240px; min-height: 36px; padding: 0 12px; border: 1px solid var(--brand-line); border-radius: 6px; font-size: 14px; }
.st-detail { margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--surface-border); }
.st-num-input { width: 96px; min-height: 30px; padding: 0 8px; border: 1px solid var(--line); border-radius: 5px; font-size: 13px; }
.st-note-input { width: 100%; min-height: 30px; padding: 0 8px; border: 1px solid var(--line); border-radius: 5px; font-size: 13px; }
.st-diff { color: var(--risk); font-weight: 600; }
</style>
