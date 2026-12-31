<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { buyer } from '../modules/shared'
import { termLabel, termLabels } from '../modules/payment-terms'
import { partTypes } from '../product-categories'
import { formatPurchaseAmount, purchaseLineCents, quantityValue } from '../bom-purchase'
import { today } from '../forms'
import { quantityText as qty } from '../utils/quantity'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'
import { cancelledText, confirmReorder } from '../cancelled-order'
import RemoteSelect from './RemoteSelect.vue'
import BusinessTable from './BusinessTable.vue'

const props = defineProps<{ projectId?: number; revision?: number }>()
const emit = defineEmits<{ saved: [] }>()

const search = ref('')
const partType = ref('')
const multiOnly = ref(false)
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const data = ref<Row | null>(null)
let generation = 0

// 合单做成可选，默认关闭（分别独立建单）；主动开启合单时仅允许同一供应商，同型号不同供应商禁止合单。
const consolidate = ref(false)

// 选中的 BOM 行：bom_line -> { project, project_code, project_name, item, item_code, item_name, unit, assembly_unit, shortage, quantity, supplier, unit_price, multi_supplier, agreements, history_suppliers, stale_stock }
const selected = ref<Record<number, Row>>({})
// 合单模式下按物料统一谈定的含税单价：item_id -> string
const itemPrice = ref<Record<number, string>>({})

const supplier = ref<number | string | undefined>(undefined)
const supplierInfo = ref<Row | null>(null)
const dueDate = ref(today())
const paymentTerm = ref('')
const paymentDays = ref('')
const paymentDueDate = ref('')
const note = ref('')
const batchResult = ref<Row | null>(null)
let batchKey = requestKey()
let batchSig = ''

const items = computed<Row[]>(() => (data.value?.items || []) as Row[])
const chosenLines = computed<Row[]>(() => Object.values(selected.value))

const groupedDraft = computed(() => {
  const map = new Map<number, { item: number; first: Row; rows: Row[] }>()
  for (const row of chosenLines.value) {
    const id = Number(row.item)
    const g = map.get(id) || { item: id, first: row, rows: [] }
    g.rows.push(row)
    map.set(id, g)
  }
  return [...map.values()]
})

function effectiveSupplier(row: Row): number | string | '' {
  if (row.supplier !== undefined && row.supplier !== null && row.supplier !== '') return row.supplier
  if (supplier.value !== undefined && supplier.value !== null && supplier.value !== '') return supplier.value
  return ''
}

function effectivePrice(row: Row): string {
  return consolidate.value ? (itemPrice.value[Number(row.item)] ?? '') : String(row.unit_price ?? '')
}

function priceForSupplier(itemRow: Row, supplierId: number | string | undefined): string {
  if (!supplierId) return ''
  const target = Number(supplierId)
  const agr = ((itemRow.agreements || []) as Row[]).find(a => Number(a.supplier) === target)
  if (agr?.unit_price) return String(agr.unit_price)
  const hist = ((itemRow.history_suppliers || []) as Row[]).find(h => Number(h.supplier) === target)
  if (hist?.unit_price) return String(hist.unit_price)
  return ''
}

function singleDefaultSupplier(itemRow: Row): { supplier: number | undefined; price: string } {
  const agrs = (itemRow.agreements || []) as Row[]
  if (agrs.length === 1) {
    return { supplier: Number(agrs[0]!.supplier), price: String(agrs[0]!.unit_price || '') }
  }
  if (itemRow.multi_supplier || agrs.length > 1) {
    return { supplier: undefined, price: '' }
  }
  const hists = (itemRow.history_suppliers || []) as Row[]
  if (hists.length === 1) {
    return { supplier: Number(hists[0]!.supplier), price: String(hists[0]!.unit_price || '') }
  }
  if (itemRow.last_supplier_id) {
    return { supplier: Number(itemRow.last_supplier_id), price: itemRow.last_price ? String(itemRow.last_price) : '' }
  }
  return { supplier: undefined, price: itemRow.last_price ? String(itemRow.last_price) : '' }
}

const selectedProjectCount = computed(() => new Set(chosenLines.value.map(r => r.project)).size)

const estimatedOrderCount = computed(() => {
  if (!chosenLines.value.length) return 0
  if (consolidate.value) return selectedProjectCount.value
  return new Set(chosenLines.value.map(r => `${r.project}:${effectiveSupplier(r) || 'pending'}`)).size
})

// 合单模式下校验是否混入了不同供应商（尤其是同型号不同供应商）。
const consolidateConflict = computed(() => {
  if (!consolidate.value || !chosenLines.value.length) return ''
  const byItem = new Map<number, Set<string>>()
  const allSups = new Set<string>()
  for (const row of chosenLines.value) {
    const sup = effectiveSupplier(row)
    if (!sup) continue
    const supKey = String(sup)
    allSups.add(supKey)
    const set = byItem.get(Number(row.item)) || new Set<string>()
    set.add(supKey)
    byItem.set(Number(row.item), set)
  }
  for (const set of byItem.values()) {
    if (set.size > 1) {
      return '同型号物料选择了不同供应商，不能合单；请取消勾选「合并为同一合单」改为分别独立建单，或统一供应商。'
    }
  }
  if (allSups.size > 1) {
    return '合单采购只允许选择同一家供应商，当前明细包含多家供应商；请取消勾选「合并为同一合单」或统一供应商。'
  }
  if (supplier.value && allSups.size === 1 && !allSups.has(String(supplier.value))) {
    return '部分明细指定的供应商与上方合单供应商不一致；请点击「统一套用合单供应商」或取消勾选合单。'
  }
  return ''
})

const grandTotal = computed(() => {
  if (!chosenLines.value.length) return null
  const parts = chosenLines.value.map(row => purchaseLineCents(row.quantity, effectivePrice(row)))
  return parts.some(v => v == null) ? null : parts.reduce<bigint>((acc, v) => acc + v!, 0n)
})

const effectiveTerm = computed(() => paymentTerm.value || String(supplierInfo.value?.payment_term || ''))

watch(supplier, async value => {
  supplierInfo.value = null
  if (!value) return
  try {
    supplierInfo.value = await read(`/business/partners/${value}/`)
  } catch {
    supplierInfo.value = null
  }
})

// 切换进入合单模式时，若某个物料尚未填统一单价，尝试从已填行单价同步一次。
watch(consolidate, on => {
  if (!on) return
  const nextPrices = { ...itemPrice.value }
  for (const group of groupedDraft.value) {
    if (!nextPrices[group.item]) {
      const firstPrice = group.rows.find(r => r.unit_price)?.unit_price
      if (firstPrice) nextPrices[group.item] = String(firstPrice)
    }
  }
  itemPrice.value = nextPrices
  if (!supplier.value) {
    const sups = [...new Set(chosenLines.value.map(r => r.supplier).filter(Boolean))]
    if (sups.length === 1) supplier.value = sups[0]
  }
})

function unifySuppliersToTop() {
  if (!supplier.value) return
  const next: Record<number, Row> = {}
  for (const [k, row] of Object.entries(selected.value)) {
    const matchedPrice = priceForSupplier(row, supplier.value)
    next[Number(k)] = {
      ...row,
      supplier: supplier.value,
      ...(matchedPrice && !row.unit_price ? { unit_price: matchedPrice } : {}),
    }
  }
  selected.value = next
}

function onLineSupplierChange(row: Row, value: number | string | undefined) {
  row.supplier = value || ''
  const matched = priceForSupplier(row, value)
  if (matched) row.unit_price = matched
}

async function load() {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const params: Record<string, unknown> = {}
    if (props.projectId) params.project = props.projectId
    if (partType.value) params.part_type = partType.value
    if (multiOnly.value) params.multi_only = 'true'
    if (search.value.trim()) params.search = search.value.trim()
    const result = await read('/business/purchases/consolidated-demand/', params)
    if (current === generation) data.value = result
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

watch(() => [props.projectId, props.revision, partType.value, multiOnly.value], load, { immediate: true })

function isSelected(bomLine: number) {
  return bomLine in selected.value
}

function isItemAllSelected(itemRow: Row) {
  const allocs = (itemRow.allocations || []) as Row[]
  const usual = allocs.filter(a => !cancelledText(a))
  // 取消过采购的不随整料勾选，全选状态只看其余各行。
  return usual.length > 0 && usual.every(a => isSelected(Number(a.bom_line)))
}

function buildLineEntry(itemRow: Row, alloc: Row): Row {
  const itemId = Number(itemRow.item)
  const def = singleDefaultSupplier(itemRow)
  return {
    bom_line: Number(alloc.bom_line),
    project: alloc.project,
    project_code: alloc.project_code,
    project_name: alloc.project_name,
    assembly_unit: alloc.assembly_unit,
    shortage: alloc.shortage,
    quantity: qty(alloc.shortage, ''),
    item: itemId,
    item_code: itemRow.item_code,
    item_name: itemRow.item_name,
    specification: itemRow.specification,
    unit: itemRow.unit,
    stale_stock: itemRow.stale_stock,
    last_price: itemRow.last_price,
    multi_supplier: Boolean(itemRow.multi_supplier),
    agreements: itemRow.agreements || [],
    history_suppliers: itemRow.history_suppliers || [],
    supplier: def.supplier ?? '',
    unit_price: def.price,
  }
}

async function toggleAllocation(itemRow: Row, alloc: Row, event?: Event) {
  const key = Number(alloc.bom_line)
  if (key in selected.value) {
    const next = { ...selected.value }
    delete next[key]
    selected.value = next
    return
  }
  if (cancelledText(alloc) && !await confirmReorder({ ...itemRow, cancelled_order: alloc.cancelled_order })) {
    if (event?.target) (event.target as HTMLInputElement).checked = false
    return
  }
  const itemId = Number(itemRow.item)
  const entry = buildLineEntry(itemRow, alloc)
  if (!(itemId in itemPrice.value) && !itemRow.multi_supplier && entry.unit_price) {
    itemPrice.value = { ...itemPrice.value, [itemId]: String(entry.unit_price) }
  }
  selected.value = { ...selected.value, [key]: entry }
}

function toggleWholeItem(itemRow: Row) {
  const allocs = (itemRow.allocations || []) as Row[]
  const allOn = isItemAllSelected(itemRow)
  const next = { ...selected.value }
  const itemId = Number(itemRow.item)
  const def = singleDefaultSupplier(itemRow)
  if (!allOn && !(itemId in itemPrice.value) && !itemRow.multi_supplier && def.price) {
    itemPrice.value = { ...itemPrice.value, [itemId]: String(def.price) }
  }
  for (const alloc of allocs) {
    const key = Number(alloc.bom_line)
    if (allOn) delete next[key]
    // 取消过采购的不随整料勾选带入，须逐行确认。
    else if (!(key in next) && !cancelledText(alloc)) {
      next[key] = buildLineEntry(itemRow, alloc)
    }
  }
  selected.value = next
}

function removeLine(bomLine: number) {
  const next = { ...selected.value }
  delete next[bomLine]
  selected.value = next
}

function clearSelection() {
  selected.value = {}
  itemPrice.value = {}
}

async function submitBatch() {
  if (saving.value || !buyer()) return
  error.value = ''
  if (!chosenLines.value.length) {
    error.value = '请先勾选需要采购的缺料明细。'
    return
  }
  if (consolidate.value && consolidateConflict.value) {
    error.value = consolidateConflict.value
    return
  }
  if (consolidate.value && !supplier.value) {
    error.value = '合单模式下请选择合单供应商。'
    return
  }
  if (!dueDate.value) {
    error.value = '请填写统一计划交期。'
    return
  }
  const linesPayload = []
  for (const row of chosenLines.value) {
    const lineSup = consolidate.value ? supplier.value : effectiveSupplier(row)
    if (!lineSup) {
      error.value = `${row.item_name}（${row.project_code}）：请选择供应商。`
      return
    }
    const price = effectivePrice(row)
    if (quantityValue(row.quantity) === 0n) {
      error.value = `${row.item_name}（${row.project_code}）：采购数量必须大于零。`
      return
    }
    if (purchaseLineCents(row.quantity, price) == null) {
      error.value = `${row.item_name}（${row.project_code}）：请填写有效的数量和含税单价。`
      return
    }
    linesPayload.push({
      project: row.project,
      item: row.item,
      bom_line: row.bom_line,
      quantity: row.quantity,
      unit_price: price,
      ...(!consolidate.value ? { supplier: lineSup } : {}),
    })
  }
  const body: Record<string, unknown> = {
    consolidate: consolidate.value,
    due_date: dueDate.value,
    note: note.value.trim(),
    lines: linesPayload,
  }
  if (supplier.value) body.supplier = supplier.value
  if (paymentTerm.value) body.payment_term = paymentTerm.value
  if (effectiveTerm.value === 'custom' && paymentDays.value !== '') body.payment_days = Number(paymentDays.value)
  if (effectiveTerm.value === 'manual' && paymentDueDate.value) body.payment_due_date = paymentDueDate.value

  const sig = JSON.stringify(body)
  if (batchSig && batchSig !== sig) batchKey = requestKey()
  batchSig = sig

  saving.value = true
  try {
    const result = await write('/business/purchases/batch-create/', body, batchKey)
    batchResult.value = result
    clearSelection()
    note.value = ''
    batchKey = requestKey()
    batchSig = ''
    ElMessage.success(
      result.consolidated
        ? `已合单生成 ${result.order_count} 张项目采购草稿（批次 ${result.batch_ref}）。`
        : `已独立生成 ${result.order_count} 张项目采购草稿。`,
    )
    emit('saved')
    await load()
  } catch (e) {
    error.value = message(e)
  } finally {
    saving.value = false
  }
}

async function copyConsolidatedSheet() {
  const res = batchResult.value
  if (!res || !res.consolidated || !res.supplier) return
  const head = `【合并采购发单清单 · ${res.batch_ref}】供应商：${res.supplier.name}｜交期：${res.due_date}｜含税合计：¥ ${res.grand_total}`
  const rows = ((res.consolidated_lines || []) as Row[]).map((line, idx) => {
    const split = ((line.projects || []) as Row[]).map(p => `${p.project_code}/${p.purchase_code}:${qty(p.quantity)}`).join('，')
    return `${idx + 1}. ${line.item_name}（${[line.item_code, line.specification].filter(Boolean).join(' / ')}）｜合计 ${qty(line.total_quantity)} ${line.unit || ''}｜单价 ¥${line.unit_price}｜小计 ¥${line.subtotal}｜分项目：${split}`
  })
  const text = [head, ...rows].join('\n')
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success('已复制合并发单清单，可直接发给供应商核对。')
  } catch {
    ElMessage.info(text)
  }
}
</script>
<template>
  <section v-if="buyer()" class="consolidate-workspace" aria-label="跨项目缺料与合单采购">
    <p class="muted consolidate-intro">
      按物料汇总在执行项目的 BOM 缺口。<strong>默认分别独立建单</strong>（可为同型号不同行分别指定不同供应商）；需要向同一家供应商集中谈价发单时，再主动勾选「合并为同一合单」（不同供应商禁止合单）。
    </p>

    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />

    <div class="consolidate-columns">
      <section class="panel consolidate-demand" aria-label="跨项目共享缺料汇总">
        <header class="consolidate-head">
          <h3>
            跨项目缺料汇总
            <small v-if="data" class="muted">（{{ data.item_count }} 种物料 · 其中 {{ data.multi_project_items }} 种跨项目共用）</small>
          </h3>
          <el-button text :disabled="loading" @click="load">刷新缺料</el-button>
        </header>

        <form class="consolidate-filters" @submit.prevent="load">
          <input v-model="search" aria-label="搜索跨项目缺料" placeholder="编码、名称、规格、图号、品牌、项目" />
          <select v-model="partType" aria-label="筛选物料类别">
            <option value="">全部类别</option>
            <option v-for="(label, value) in partTypes" :key="value" :value="value">{{ label }}</option>
          </select>
          <label class="inline-check"><input v-model="multiOnly" type="checkbox" />仅看跨项目共用</label>
          <el-button native-type="submit" :loading="loading">筛选</el-button>
        </form>

        <p v-if="!loading && !items.length" class="muted consolidate-empty">当前筛选下暂无跨项目待采购缺料。</p>

        <div v-else class="consolidate-list" :aria-busy="loading">
          <article v-for="itemRow in items" :key="itemRow.item" class="consolidate-item">
            <header class="consolidate-item-head">
              <label class="consolidate-item-check">
                <input type="checkbox" :aria-label="`全选物料 ${itemRow.item_code}`" :checked="isItemAllSelected(itemRow)" :disabled="(itemRow.allocations || []).every(cancelledText)" @change="toggleWholeItem(itemRow)" />
                <span>
                  <strong>{{ itemRow.item_name }}</strong>
                  <small class="c-code">{{ [itemRow.item_code, itemRow.specification, itemRow.brand].filter(Boolean).join(' · ') }}</small>
                </span>
              </label>
              <div class="consolidate-item-meta">
                <el-tag v-if="itemRow.multi_supplier" size="small" type="warning">多供应商型号</el-tag>
                <el-tag v-if="itemRow.project_count >= 2" size="small" type="success">跨 {{ itemRow.project_count }} 个项目</el-tag>
                <span class="c-total">汇总缺口 <strong>{{ qty(itemRow.total_shortage) }}</strong> {{ itemRow.unit }}</span>
              </div>
            </header>
            <div class="consolidate-item-hints">
              <span v-if="itemRow.earliest_required_date" class="muted">最早需求 {{ itemRow.earliest_required_date }}</span>
              <template v-if="(itemRow.history_suppliers || []).length > 1">
                <span class="c-multi-sup">
                  多家历史成交：{{ (itemRow.history_suppliers || []).slice(0, 4).map((h: Row) => `${h.supplier_name} ¥${h.unit_price}`).join(' · ') }}
                </span>
              </template>
              <span v-else-if="itemRow.last_price" class="c-price">最近采购价 ¥{{ itemRow.last_price }}{{ itemRow.last_supplier ? `（${itemRow.last_supplier}）` : '' }}</span>
              <span v-for="agr in itemRow.agreements || []" :key="`${itemRow.item}-${agr.supplier}`" class="c-price">协议价 {{ agr.supplier_name }} ¥{{ agr.unit_price }}</span>
              <span v-if="itemRow.stale_stock" class="c-stale">库房呆滞可用 {{ qty(itemRow.stale_stock.quantity) }}（闲置 {{ itemRow.stale_stock.idle_days }} 天）</span>
            </div>
            <ul class="consolidate-allocs">
              <li v-for="alloc in itemRow.allocations" :key="alloc.bom_line">
                <label>
                  <input type="checkbox" :aria-label="`选择 ${alloc.project_code} ${itemRow.item_code}`" :checked="isSelected(alloc.bom_line)" @change="toggleAllocation(itemRow, alloc, $event)" />
                  <span class="c-proj">{{ alloc.project_code }} · {{ alloc.project_name }}</span>
                  <span class="muted">{{ alloc.assembly_unit || '未分单元' }}</span>
                  <strong class="c-short">缺 {{ qty(alloc.shortage) }} {{ itemRow.unit }}</strong>
                  <small v-if="cancelledText(alloc)" class="bom-cancelled-order is-full">{{ cancelledText(alloc) }}</small>
                  <small v-if="alloc.required_date" class="muted">需 {{ alloc.required_date }}</small>
                </label>
              </li>
            </ul>
          </article>
        </div>
      </section>

      <section class="panel consolidate-draft" aria-label="批量下单与合单草稿">
        <header class="consolidate-head">
          <h3>{{ consolidate ? '合单草稿' : '批量采购草稿' }} <small class="muted">已选 {{ chosenLines.length }} 行 · 涉及 {{ selectedProjectCount }} 个项目</small></h3>
          <el-button v-if="chosenLines.length" text :disabled="saving" @click="clearSelection">清空</el-button>
        </header>

        <form class="c-draft-form" @submit.prevent="submitBatch">
          <label class="c-consolidate-toggle">
            <input v-model="consolidate" type="checkbox" aria-label="合并为同一合单" :disabled="saving" />
            <span>
              <strong>合并为同一合单</strong>
              <small class="muted">
                {{
                  consolidate
                    ? '已开启合单：仅限同一供应商，同型号不同供应商不能合单，生成合单批次与合并发单清单。'
                    : '默认不合单：可按行分别指定不同供应商，各自生成独立采购草稿，不打合单标记。'
                }}
              </small>
            </span>
          </label>

          <el-alert v-if="consolidateConflict" :title="consolidateConflict" type="warning" :closable="false" role="alert">
            <template v-if="supplier" #default>
              <el-button link type="primary" size="small" :disabled="saving" @click="unifySuppliersToTop">统一套用上方合单供应商</el-button>
            </template>
          </el-alert>

          <label>
            {{ consolidate ? '合单供应商' : '默认供应商（选填，可在下方逐行单独指定）' }}
            <RemoteSelect
              v-model="supplier"
              path="/business/partners/"
              :params="{ is_active: true }"
              :accept="row => row.kind !== 'customer'"
              :label="consolidate ? '合单供应商' : '默认供应商'"
              :disabled="saving"
              :required="consolidate"
            />
          </label>
          <div class="c-row-2">
            <label>统一计划交期<input v-model="dueDate" type="date" aria-label="统一计划交期" required :disabled="saving" /></label>
            <label>
              结算方式（选填）
              <select v-model="paymentTerm" aria-label="合单结算方式" :disabled="saving">
                <option value="">{{ supplierInfo ? `沿用供应商：${termLabel(supplierInfo)}` : '沿用供应商' }}</option>
                <option v-for="(label, value) in termLabels" :key="value" :value="value">{{ label }}</option>
              </select>
            </label>
          </div>
          <label v-if="effectiveTerm === 'custom'">自定义月结天数<input v-model="paymentDays" inputmode="numeric" placeholder="0～365" :disabled="saving" /></label>
          <label v-if="effectiveTerm === 'manual'">付款到期日<input v-model="paymentDueDate" type="date" :disabled="saving" /></label>
          <label>{{ consolidate ? '合单备注（选填）' : '采购备注（选填）' }}<input v-model="note" maxlength="300" :placeholder="consolidate ? '例如：跨项目集中谈价批次' : '例如：按缺料分别生成草稿'" :disabled="saving" /></label>

          <div class="c-draft-groups">
            <p v-if="!groupedDraft.length" class="muted c-empty-draft">在左侧勾选缺料明细后，在此核对供应商、数量与含税单价。</p>
            <div v-for="group in groupedDraft" :key="group.item" class="c-draft-group">
              <div class="c-draft-group-top">
                <div>
                  <strong>{{ group.first.item_name }}</strong>
                  <small class="c-code">{{ group.first.item_code }} · {{ group.rows.length }} 个项目行</small>
                  <small v-if="group.first.multi_supplier" class="c-stale-block">多供应商型号：请核对各行供应商，不同供应商请保持不合单</small>
                  <small v-if="group.first.stale_stock" class="c-stale-block">⚠ 库房有呆滞可用 {{ qty(group.first.stale_stock.quantity) }}（闲置 {{ group.first.stale_stock.idle_days }} 天），请确认先领用</small>
                </div>
                <label v-if="consolidate" class="c-price-input">
                  统一含税单价（元）
                  <input v-model="itemPrice[group.item]" inputmode="decimal" :aria-label="`${group.first.item_code} 统一含税单价`" placeholder="填入谈定价" required :disabled="saving" />
                </label>
              </div>
              <ul class="c-draft-lines">
                <li v-for="row in group.rows" :key="row.bom_line" :class="{ 'c-draft-line-split': !consolidate }">
                  <div class="c-line-head">
                    <span class="c-line-label">{{ row.project_code }} · {{ row.assembly_unit || '未分单元' }}</span>
                    <input v-model="row.quantity" class="c-qty-input" inputmode="decimal" :aria-label="`${row.project_code} ${row.item_code} 采购数量`" required :disabled="saving" />
                    <small>{{ row.unit }}</small>
                    <el-button text size="small" :disabled="saving" @click="removeLine(row.bom_line)">移除</el-button>
                  </div>
                  <div v-if="!consolidate" class="c-line-sub">
                    <div class="c-line-supplier">
                      <RemoteSelect
                        :model-value="row.supplier"
                        path="/business/partners/"
                        :params="{ is_active: true }"
                        :accept="p => p.kind !== 'customer'"
                        :label="`${row.project_code} ${row.item_code} 供应商`"
                        :disabled="saving"
                        @update:model-value="onLineSupplierChange(row, $event)"
                      />
                    </div>
                    <input
                      v-model="row.unit_price"
                      class="c-line-price"
                      inputmode="decimal"
                      :aria-label="`${row.project_code} ${row.item_code} 含税单价`"
                      placeholder="含税单价"
                      required
                      :disabled="saving"
                    />
                  </div>
                </li>
              </ul>
            </div>
          </div>

          <footer class="c-draft-footer">
            <div class="c-grand-total">
              <span>{{ consolidate ? `将合单生成 ${estimatedOrderCount} 张项目采购草稿` : `将分别独立生成 ${estimatedOrderCount} 张项目采购草稿` }}</span>
              <output aria-label="合单含税合计">{{ grandTotal == null ? '待填单价' : `¥ ${formatPurchaseAmount(grandTotal)}` }}</output>
            </div>
            <el-button type="primary" native-type="submit" :loading="saving" :disabled="!chosenLines.length || saving || Boolean(consolidateConflict)">
              {{ consolidate ? '一键合单生成采购单' : '分别生成独立采购单' }}
            </el-button>
          </footer>
        </form>
      </section>
    </div>

    <el-dialog :model-value="Boolean(batchResult)" :title="batchResult?.consolidated ? '合单采购生成成功 · 合并发单清单' : '采购草稿生成成功'" width="min(860px, 94vw)" @close="batchResult = null">
      <template v-if="batchResult">
        <p v-if="batchResult.consolidated" style="margin-top: 0">
          合单批次 <strong>{{ batchResult.batch_ref }}</strong> · 供应商 <strong>{{ batchResult.supplier?.name }}</strong> · 共生成 <strong>{{ batchResult.order_count }}</strong> 张项目采购草稿，含税合计 <strong>¥ {{ batchResult.grand_total }}</strong>。
        </p>
        <p v-else style="margin-top: 0">
          已按项目与供应商独立生成 <strong>{{ batchResult.order_count }}</strong> 张采购草稿（未合单），含税合计 <strong>¥ {{ batchResult.grand_total }}</strong>。
        </p>
        <h4>已生成项目采购草稿</h4>
        <ul class="c-result-orders">
          <li v-for="po in batchResult.orders" :key="po.id">
            <router-link :to="{ path: `/projects/${po.project}`, query: { tab: 'purchases', resource: 'purchases', focus: po.id } }" @click="batchResult = null">
              <strong>{{ po.code }}</strong>
            </router-link>
            <span>{{ po.project_code }} · {{ po.project_name }}</span>
            <span v-if="po.supplier_name">{{ po.supplier_name }}</span>
            <span>{{ po.line_count }} 行 · ¥ {{ po.total_amount }}</span>
          </li>
        </ul>
        <template v-if="batchResult.consolidated && batchResult.consolidated_lines?.length">
          <h4>发给供应商的合并物料清单</h4>
          <BusinessTable label="合并发单清单" :data="batchResult.consolidated_lines" :numbered="true">
            <el-table-column label="物料" min-width="180">
              <template #default="{ row }">
                <strong>{{ row.item_name }}</strong>
                <small class="c-code">{{ [row.item_code, row.specification].filter(Boolean).join(' · ') }}</small>
              </template>
            </el-table-column>
            <el-table-column label="合并数量" width="100" align="right">
              <template #default="{ row }"><strong>{{ qty(row.total_quantity) }} {{ row.unit }}</strong></template>
            </el-table-column>
            <el-table-column label="含税单价" width="100" align="right">
              <template #default="{ row }">¥ {{ row.unit_price }}</template>
            </el-table-column>
            <el-table-column label="小计" width="110" align="right">
              <template #default="{ row }"><strong>¥ {{ row.subtotal }}</strong></template>
            </el-table-column>
            <el-table-column label="分项目拆单明细" min-width="180">
              <template #default="{ row }">
                <small class="c-code">{{ row.projects.map((p: Row) => `${p.project_code}（${p.purchase_code}）：${qty(p.quantity)}`).join('；') }}</small>
              </template>
            </el-table-column>
          </BusinessTable>
        </template>
      </template>
      <template #footer>
        <el-button v-if="batchResult?.consolidated" @click="copyConsolidatedSheet">复制合并发单清单</el-button>
        <el-button type="primary" @click="batchResult = null">完成</el-button>
      </template>
    </el-dialog>
  </section>
</template>
<style scoped>
.consolidate-workspace { display: grid; gap: 12px; }
.consolidate-intro { margin: 0; font-size: 13px; }
.consolidate-columns { display: grid; grid-template-columns: minmax(0, 1.55fr) minmax(360px, 1fr); gap: 16px; align-items: start; }
.consolidate-demand, .consolidate-draft { margin: 0; padding: 14px 16px; display: grid; gap: 10px; }
.consolidate-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.consolidate-head h3 { margin: 0; font-size: 15px; }
.consolidate-head h3 small { font-weight: 400; font-size: 12px; }
.consolidate-filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.consolidate-filters input[type='text'], .consolidate-filters input:not([type]) { flex: 1 1 200px; max-width: 320px; }
.consolidate-filters select { width: auto; min-width: 120px; }
.consolidate-empty { padding: 24px 0; text-align: center; }
.consolidate-list { display: grid; gap: 10px; }
.consolidate-item { padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); display: grid; gap: 6px; }
.consolidate-item-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.consolidate-item-check { display: flex; align-items: flex-start; gap: 8px; cursor: pointer; }
.consolidate-item-check input { width: 16px; height: 16px; margin-top: 2px; flex: none; }
.consolidate-item-meta { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.consolidate-item-hints { display: flex; flex-wrap: wrap; gap: 6px 12px; padding-left: 24px; font-size: 12px; }
.c-code { display: block; color: var(--mute); font-size: 12px; }
.c-total { font-size: 12px; }
.c-total strong { color: var(--brand-ink); font-size: 14px; font-variant-numeric: tabular-nums; }
.c-price { color: var(--brand-ink); }
.c-multi-sup { color: var(--warn); font-weight: 500; }
.c-stale { color: var(--warn); font-weight: 500; }
.c-stale-block { display: block; margin-top: 3px; padding: 2px 6px; border-radius: 4px; background: var(--warn-wash, var(--surface)); color: var(--warn); font-size: 11px; }
.consolidate-allocs { list-style: none; margin: 2px 0 0; padding: 6px 0 0 24px; border-top: 1px dashed var(--surface-border); display: grid; gap: 5px; }
.consolidate-allocs label { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; font-size: 12px; cursor: pointer; }
.consolidate-allocs input { width: 15px; height: 15px; flex: none; }
.c-proj { font-weight: 500; }
.c-short { color: var(--risk); font-variant-numeric: tabular-nums; }
.c-draft-form { display: grid; gap: 10px; }
.c-draft-form > label:not(.c-consolidate-toggle), .c-row-2 label, .c-price-input { display: grid; gap: 5px; font-size: 13px; }
.c-consolidate-toggle { display: flex; align-items: flex-start; gap: 8px; padding: 8px 10px; border: 1px solid var(--surface-border); border-radius: 6px; background: var(--surface); cursor: pointer; font-size: 13px; }
.c-consolidate-toggle input { width: 16px; height: 16px; margin-top: 2px; flex: none; }
.c-consolidate-toggle span { display: grid; gap: 2px; }
.c-consolidate-toggle small { font-size: 12px; line-height: 1.45; }
.c-row-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.c-draft-groups { display: grid; gap: 10px; max-height: 440px; overflow-y: auto; border-top: 1px solid var(--surface-border); padding-top: 10px; }
.c-empty-draft { margin: 8px 0; font-size: 13px; }
.c-draft-group { padding: 8px 10px; border: 1px solid var(--surface-border); border-radius: 6px; background: var(--surface); display: grid; gap: 8px; }
.c-draft-group-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.c-price-input { min-width: 130px; font-size: 12px; }
.c-price-input input { text-align: right; font-variant-numeric: tabular-nums; }
.c-draft-lines { list-style: none; margin: 0; padding: 0; display: grid; gap: 8px; }
.c-draft-lines li { display: grid; gap: 6px; font-size: 12px; }
.c-line-head { display: flex; align-items: center; gap: 6px; }
.c-line-label { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.c-qty-input { width: 78px; flex: none; min-height: 30px; padding: 4px 6px; text-align: right; font-variant-numeric: tabular-nums; }
.c-line-sub { display: grid; grid-template-columns: minmax(0, 1fr) 96px; gap: 6px; align-items: center; }
.c-line-supplier { min-width: 0; }
.c-line-price { width: 100%; min-height: 30px; padding: 4px 6px; text-align: right; font-variant-numeric: tabular-nums; }
.c-draft-footer { display: grid; gap: 10px; padding-top: 10px; border-top: 1px solid var(--surface-border); }
.c-grand-total { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; font-size: 13px; }
.c-grand-total output { font-size: 20px; font-weight: 650; color: var(--brand-ink); font-variant-numeric: tabular-nums; }
.c-result-orders { list-style: none; margin: 0 0 12px; padding: 0; display: grid; gap: 6px; font-size: 13px; }
.c-result-orders li { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; padding: 6px 10px; border: 1px solid var(--surface-border); border-radius: 6px; background: var(--surface); }
@media (max-width: 960px) { .consolidate-columns { grid-template-columns: 1fr; } }
</style>
