<script setup lang="ts">
import TableScroll from './TableScroll.vue'
import { computed, nextTick, onBeforeUnmount, ref, useId, watch, type Directive } from 'vue'
import { read } from '../api'
import { searchLines, sumQuantities, type SharedConflict } from '../modules/warehouse-lines'
import { message } from '../utils/request'
import { quantityText } from '../utils/quantity'
import { fromScaled, QUANTITY_SCALE, toScaled } from '../utils/decimal'
import type { Field, Row } from '../types'
const props = defineProps<{ field: Field; sharedConflicts?: SharedConflict[]; context: Row; disabled?: boolean; issues?: Record<string, string>; prefix: string }>()
const model = defineModel<Row[]>({ required: true })
const emit = defineEmits<{ touched: [path: string] }>()
const uid = useId(), root = ref<HTMLElement>(), page = ref(0)
const projectInfo = ref<Row>(), demand = ref<Row[]>([]), error = ref(''), loading = ref(false)
let generation = 0
const columns = computed(() => props.field.fields!.filter(field => !field.hidden))
// 按 BOM 批量领料：行数据（需求、BOM 未领、可用）由服务端按项目算好，不再逐行读取项目需求。
const batch = computed(() => props.field.fields!.some(field => field.key === 'bom_remaining'))
const receipt = computed(() => props.field.warehouse === 'receipt')
// 收货：每行勾选「本次到货」，未勾选的行数量为 0、不能填写、不提交；有采购权限时未收足的行可勾选「余量不再到货」。
// 按 BOM 领料：每行勾选「本次领用」（默认不勾），勾上才按建议数量填入并提交，没勾的行本次不领。
const selectable = computed(() => props.field.fields!.some(field => field.key === 'selected'))
const pickName = computed(() => receipt.value ? '本次到货' : '本次领用')
// 按 BOM 领料几百行时按物料类别筛开：非标件（机加、钣金）一拨，标准件（气缸、阀、开关等外购件）一拨。
// 物料类别没填的按产品分类判断：有图（1x）算非标件，无图·标准件（21）算标准件，其余列为未分类。
const groupLabels = { custom: '非标件（机加、钣金）', standard: '标准件 / 电气件', other: '未分类' } as const
type Group = keyof typeof groupLabels
function group(row: Row): Group {
  const item = source(row)
  if (item.part_type === 'custom' || item.part_type === 'standard') return item.part_type
  const category = String(item.product_category || '')
  return category.startsWith('1') ? 'custom' : category === '21' ? 'standard' : 'other'
}
const filter = ref<'all' | Group>('all')
const filters = computed(() => {
  if (!batch.value) return []
  const counts: Record<Group, number> = { custom: 0, standard: 0, other: 0 }
  for (const row of model.value) counts[group(row)]++
  return [{ key: 'all' as const, label: '全部', count: model.value.length },
    ...(Object.keys(groupLabels) as Group[]).filter(key => counts[key]).map(key => ({ key, label: groupLabels[key], count: counts[key] }))]
})
// 一张采购单几十行、分多次送货：按名称、编码、图号或型号找行，可一次粘贴送货单上的多个图号。
const keyword = ref('')
const searchable = computed(() => receipt.value || model.value.length > 5)
const found = computed(() => searchLines(model.value.map(source), keyword.value, receipt.value))
function onPaste(event: ClipboardEvent) {
  const text = event.clipboardData?.getData('text') || ''
  if (!/[\r\n\t]/.test(text)) return
  // 从 Excel 复制的一列带换行，单行输入框会把换行直接去掉、几个图号连成一串，这里换成空格。
  event.preventDefault()
  const input = event.target as HTMLInputElement
  const from = input.selectionStart ?? keyword.value.length, to = input.selectionEnd ?? from
  keyword.value = `${keyword.value.slice(0, from)}${text.replace(/[\r\n\t]+/g, ' ').trim()}${keyword.value.slice(to)}`
}
const searchInput = ref<HTMLInputElement>()
const checkedVersion = ref(false)
watch(keyword, () => { emit('touched', props.prefix); page.value = 0; anchor = null; checkedVersion.value = false })
const conflictByStock = computed(() => new Map(props.sharedConflicts?.map(row => [String(row.stock), row])))
const conflictOf = (row: Row) => conflictByStock.value.get(String(row.stock))
const visible = computed(() => {
  const flagged: number[] = [], other: number[] = []
  model.value.forEach((row, i) => {
    if (found.value.rows && !found.value.rows.has(i)) return
    if (filter.value === 'all' || group(row) === filter.value) (conflictOf(row) ? flagged : other).push(i)
  })
  return [...flagged, ...other]
})
watch(() => props.sharedConflicts, async conflicts => {
  if (!conflicts?.length) return
  keyword.value = ''
  setFilter('all')
  await nextTick()
  const scroller = root.value?.querySelector('.warehouse-scroll')
  if (scroller) scroller.scrollTop = 0
})
let anchor: number | null = null
function setFilter(key: 'all' | Group) { filter.value = key; page.value = 0; anchor = null }
const cancellable = computed(() => receipt.value && props.field.fields!.some(field => field.key === 'cancel_remainder'))
const picked = (row: Row) => !selectable.value || row.selected !== false
// 库存页勾选多行领料（与收货的逐行勾选无关）：没有建议数量，提供「全部按可用填入」和「全部清空」。
const stockPicks = computed(() => props.field.warehouse === 'issue' && !batch.value)
const start = computed(() => Math.min(page.value, Math.max(0, Math.ceil(visible.value.length / 20) - 1)) * 20)
const indices = computed(() => visible.value.slice(start.value, start.value + 20))
const path = (i: number, key: string) => `${props.prefix}.${i}.${key}`
const inputId = (i: number, key: string) => `${uid}-${i}-${key}`
// 每行输入框的名称＝列名＋行号与物料，读屏逐格切换时能分清是哪一行；列名仍是可见表头的简称。
const rowId = (i: number) => `${uid}-${i}-row`
const nameOf = (i: number, key: string) => `${inputId(i, key)}-label ${rowId(i)}`
const identity = computed(() => props.field.warehouse === 'receipt' ? 'line' : 'stock')
// 原始行按明细标识建一次索引（同标识取第一行）：摘要、逐行提示和校验在每次输入时都要取原始行，不能逐行线性查找。
const sources = computed(() => {
  const index = new Map<unknown, Row>()
  for (const item of props.field.initial as Row[]) if (!index.has(item[identity.value])) index.set(item[identity.value], item)
  return index
})
function source(row: Row) {
  return sources.value.get(row[identity.value]) || row
}
// 同一张单据的明细必然同项目：项目号放在表头，不在每行重复。
const projectLabel = computed(() => {
  if (receipt.value || batch.value) {
    const first = (props.field.initial as Row[])[0] || {}
    return [first.project_code, first.project_name].filter(Boolean).join(' · ')
  }
  return projectInfo.value ? [projectInfo.value.code, projectInfo.value.name].filter(Boolean).join(' · ') : loading.value ? '读取中…' : '请先选择项目'
})
const decimal = /^\d+(\.\d{1,3})?$/
const sum = (values: unknown[]) => sumQuantities(values.map(value => String(value ?? '').trim()).filter(value => decimal.test(value)))
const total = (key: string) => quantityText(sum(model.value.map(row => row[key])), '0')
const pickedRows = computed(() => model.value.filter(picked))
const visibleRows = computed(() => visible.value.map(i => model.value[i]!))
const hiddenPicked = computed(() => receipt.value && found.value.rows
  ? pickedRows.value.length - visibleRows.value.filter(picked).length : 0)
const checkCandidate = computed(() => receipt.value && found.value.candidates.size > 0 && !checkedVersion.value)
const searchIssue = computed(() => {
  if (hiddenPicked.value) return `搜索结果外还有 ${hiddenPicked.value} 行已勾选。请点“只收这几行”或清空搜索后核对全部勾选行。`
  if (checkCandidate.value && [...found.value.candidates.keys()].some(i => picked(model.value[i]!))) return '请核对 A 与 A0 图号候选的实际版本后再收货。'
  return ''
})
watch([searchInput, searchIssue], () => searchInput.value?.setCustomValidity(searchIssue.value))
const allPicked = computed(() => visibleRows.value.length > 0 && visibleRows.value.every(picked))
const somePicked = computed(() => visibleRows.value.some(picked))
const pickAllLabel = computed(() => keyword.value.trim() ? '全选搜到的明细' : receipt.value ? '全选本次到货明细' : filter.value === 'all' ? '全选本次领用明细' : `全选${groupLabels[filter.value]}`)
const summary = computed(() => receipt.value
  ? `${props.context.received_date ? `入库日期 ${props.context.received_date} · ` : ''}已勾选 ${pickedRows.value.length}/${model.value.length} 行，本次合格 ${quantityText(sum(pickedRows.value.map(row => row.quantity)), '0')} / 待收 ${quantityText(sum(pickedRows.value.map(row => source(row).remaining)), '0')}`
  : batch.value
    ? `已勾选 ${pickedRows.value.length}/${model.value.length} 行，本次出库 ${quantityText(sum(pickedRows.value.map(row => row.quantity)), '0')}`
    : `本次出库 ${total('quantity')}，共 ${model.value.length} 行`)
// 数量按千分之一取整数比较，避免浮点误差；格式不对时交给通用校验提示。
const milli = (value: unknown) => toScaled(String(value ?? '').trim() || '0', QUANTITY_SCALE, { signed: false })
// 待收 − 本次合格 − 本次隔离：正数是余量，负数是多送。
function rest(row: Row) {
  const limit = source(row).remaining
  const quantity = milli(row.quantity), pending = milli(row.pending_quantity), remaining = limit == null || limit === '' ? null : milli(limit)
  return quantity == null || pending == null || remaining == null ? null : remaining - quantity - pending
}
const restText = (row: Row) => { const left = rest(row); return left == null ? '' : quantityText(fromScaled(left, QUANTITY_SCALE)) }
// 多送不能直接入本单（已批准采购不能改数量）：在数量下方直接说明，提交前即拦下。
function excess(row: Row) {
  if (!receipt.value || !picked(row)) return ''
  const left = rest(row)
  return left != null && left < 0n ? `超过待收 ${quantityText(source(row).remaining)}：多送部分不能入本单，请联系采购「新建采购」补单后再收。` : ''
}
const errorOf = (i: number, key: string) => (key === 'quantity' ? excess(model.value[i]!) : '') || props.issues?.[path(i, key)] || ''
// 取消余量沿用「取消未收余量」规则：本次或原有隔离数量须先处理。
function cancelBlocked(row: Row) {
  if ((milli(row.pending_quantity) ?? 0n) > 0n) return '本次有隔离数量，隔离品处理后才能取消余量。'
  if ((milli(source(row).quarantined) ?? 0n) > 0n) return `本行已有到货待检 ${quantityText(source(row).quarantined)}，处理后才能取消余量。`
  return ''
}
function cancelShown(row: Row) {
  const left = rest(row)
  return cancellable.value && picked(row) && (left == null || left > 0n)
}
// 收足、取消勾选或出现隔离数量后，原先勾选的「余量不再到货」自动撤销，不悄悄提交。
watch(() => model.value.map(row => Boolean(row.cancel_remainder) && (!cancelShown(row) || Boolean(cancelBlocked(row)))), stale => {
  stale.forEach((value, i) => { if (value) model.value[i]!.cancel_remainder = false })
})
// 部分到货时提醒逐行核对：合格＋隔离与待收不一致的行高亮；已确认余量不再到货的行不再提醒。
function partial(row: Row) {
  if (!receipt.value || !picked(row) || row.cancel_remainder) return false
  const left = rest(row)
  return left == null || left !== 0n
}
function pick(row: Row, on: boolean) {
  row.selected = on
  // 按 BOM 领料：勾上按服务端建议数量（BOM 未领量按库位依次分配）填入，取消勾选清零、不提交。
  if (!receipt.value) { row.quantity = on ? String(source(row).suggested ?? '0') : '0'; return }
  // 重新勾选默认按待收填入；取消勾选清零，不再提交本行。
  row.quantity = on ? source(row).remaining : '0'
  row.pending_quantity = '0'
  if (cancellable.value) row.cancel_remainder = false
}
function pickAll(on: boolean) { for (const row of visibleRows.value) if (picked(row) !== on) pick(row, on) }
function skipConflicts() {
  for (const row of model.value) if (picked(row) && conflictOf(row)) pick(row, false)
  anchor = null
}
function conflictNote(row: Row) {
  const hit = conflictOf(row)
  if (!hit) return ''
  const unit = source(row).unit || ''
  const projects = hit.projects.map(p => `${p.project}（待领 ${quantityText(p.quantity)} ${unit}）`).join('、')
  return `上次核对拟领 ${quantityText(hit.requested)} ${unit}，其中 ${quantityText(hit.overlap)} ${unit} 会占用其他项目到货。涉及项目：${projects}`
}
// 只办理搜到的这几行：搜到的勾上，其余全部取消勾选。
function pickOnlyFound() {
  const keep = new Set(visible.value)
  model.value.forEach((row, i) => { if (picked(row) !== keep.has(i)) pick(row, keep.has(i)) })
  anchor = null
}
function unpickAll() { for (const row of model.value) if (picked(row)) pick(row, false) }
// 按住 Shift 点勾选框：从上一次点的行到这一行（当前筛选下列出的）一起勾上或取消。
// click 时勾选状态已切换，在 click 里按 Shift 处理；随后的 change 对同一行再处理一次不改变结果。
function onPick(i: number, on: boolean, shift = false) {
  const from = visible.value.indexOf(anchor ?? i), to = visible.value.indexOf(i)
  const range = shift && from >= 0 ? visible.value.slice(Math.min(from, to), Math.max(from, to) + 1) : [i]
  for (const index of range) { const row = model.value[index]!; if (picked(row) !== on) pick(row, on) }
  anchor = i
}
function onPickClick(i: number, event: MouseEvent) { onPick(i, (event.target as HTMLInputElement).checked, event.shiftKey) }
function fill(mode: 'pending' | 'zero' | 'clear') {
  for (const row of visibleRows.value) {
    if (selectable.value && mode === 'pending') row.selected = true
    if (mode === 'zero' || mode === 'clear') row.quantity = mode === 'zero' ? '0' : ''
    else row.quantity = source(row).remaining
    if (receipt.value) row.pending_quantity = '0'
    if (cancellable.value) row.cancel_remainder = false
  }
}
const itemName = (row: Row) => source(row).item_name || String(source(row).material_label || '').split('\n').pop() || ''
// 多送等前端可判定的错误同时写入输入框的校验状态，保存时由对话框统一拦下并定位。
const vValidity: Directive<HTMLInputElement, string> = {
  mounted: (el, binding) => el.setCustomValidity(binding.value || ''),
  updated: (el, binding) => el.setCustomValidity(binding.value || ''),
}
function shown(row: Row, key: string) {
  if (props.field.warehouse === 'issue' && !batch.value) {
    if (key === 'required_quantity') {
      if (props.context.task) return '按售后任务领用'
      if (!projectInfo.value || error.value) return '—'
      const values = demand.value.filter(line => line.item === source(row).item).map(line => String(line.quantity))
      return quantityText(sumQuantities(values))
    }
  }
  const value = source(row)[key]
  // 数量统一按「去掉末尾 0」显示（0.000 → 0、2.500 → 2.5），与库存列表一致；编码等非小数原样显示。
  return typeof value === 'string' && /^-?\d+\.\d+$/.test(value) ? quantityText(value) : value || '—'
}
async function loadProject() {
  const current = ++generation
  projectInfo.value = undefined; demand.value = []; error.value = ''; loading.value = false
  if (props.field.warehouse !== 'issue' || batch.value || !props.context.project) return
  loading.value = true
  try {
    const id = props.context.project
    const [project, needs] = await Promise.all([read(`/business/projects/${id}/`), props.context.task ? Promise.resolve({ lines: [] }) : read(`/business/projects/${id}/demand/`)])
    if (current !== generation) return
    projectInfo.value = project; demand.value = needs.lines
  } catch (e) { if (current === generation) error.value = `项目需求读取失败：${message(e)}。可重试，提交时仍会校验实际需求。` }
  finally { if (current === generation) loading.value = false }
}
watch(() => [props.context.project, props.context.task], loadProject, { immediate: true })
onBeforeUnmount(() => { generation++ })
async function focusPath(target: string) {
  if (target === props.prefix) { searchInput.value?.focus(); return }
  const [index, key] = target.slice(props.prefix.length + 1).split('.')
  // 出错的行不在当前筛选里时先切回全部，再翻到所在页。
  if (!visible.value.includes(Number(index))) { filter.value = 'all'; keyword.value = ''; anchor = null; await nextTick() }
  page.value = Math.floor(visible.value.indexOf(Number(index)) / 20)
  await nextTick()
  const input = root.value?.querySelector<HTMLElement>(`[id="${inputId(Number(index), key!)}"]`)
  input?.scrollIntoView?.({ block: 'center', inline: 'center' }); input?.focus()
}
defineExpose({ focusPath })
</script>
<template>
  <fieldset ref="root" class="warehouse-lines" :class="{ 'receipt-lines': receipt }">
    <legend>{{ field.label }} · {{ model.length }} 行<template v-if="projectLabel"> · 项目 {{ projectLabel }}</template></legend>
    <p class="form-hint">{{ field.hint }}</p>
    <p v-if="error" role="alert">{{ error }} <button type="button" @click="loadProject">重试</button></p>
    <div class="warehouse-summary" role="status"><strong>{{ summary }}</strong><span v-if="receipt || model.length > 1" class="warehouse-fill"
      ><label v-if="selectable" class="pick-all-mobile"><input type="checkbox" :checked="allPicked" :indeterminate="somePicked && !allPicked" :disabled="disabled || !visible.length" :aria-label="pickAllLabel" @change="pickAll(($event.target as HTMLInputElement).checked)" />全选</label
      ><button v-if="receipt || stockPicks" type="button" :disabled="disabled" @click="fill('pending')">{{ receipt ? '全部按待收填入' : '全部按可用填入' }}</button
      ><button v-if="batch" type="button" :disabled="disabled || !pickedRows.length" @click="unpickAll">取消全部勾选</button
      ><button v-else type="button" :disabled="disabled" @click="fill(stockPicks ? 'clear' : 'zero')">{{ stockPicks ? '全部清空' : '全部清零' }}</button></span
    ><div v-if="filters.length" class="warehouse-filter" role="group" aria-label="按物料类别筛选"><button v-for="option in filters" :key="option.key" type="button" :class="{ active: filter === option.key }" :aria-pressed="filter === option.key" @click="setFilter(option.key)">{{ option.label }} {{ option.count }}</button></div
    ><small v-if="batch" class="muted">勾选本次要领的行，没勾的行本次不领；按住 Shift 点勾选框可连续多选。</small
    ><small v-if="receipt" class="muted">未到货的行取消勾选；合格与隔离合计少于待收的行已高亮，余量继续待收。{{ cancellable ? '供应商不再补货时，勾选该行的「余量不再到货」一并取消余量。' : '供应商不再补货时，请采购在「取消未收余量」中处理。' }}</small></div>
    <div v-if="batch && conflictByStock.size" data-shared-conflicts class="warehouse-summary warehouse-fill">
      <button type="button" :disabled="disabled || !pickedRows.some(conflictOf)" @click="skipConflicts">取消勾选全部占用行（{{ conflictByStock.size }}）</button>
      <span>可逐行取消或调小数量，然后确认剩余物料出库。缺口可在项目 BOM 的「采购缺料」查看。</span>
    </div>
    <div v-if="searchable" class="warehouse-search" :data-field-path="prefix">
      <input ref="searchInput" v-model="keyword" type="search" aria-label="搜索明细" placeholder="搜名称、编码、图号或型号；可粘贴多个图号" autocomplete="off" @paste="onPaste" @keydown.enter.prevent />
      <template v-if="found.rows"><span role="status">找到 {{ visible.length }} 行</span><button v-if="selectable" type="button" :disabled="disabled || !visible.length || checkCandidate" @click="pickOnlyFound">只{{ receipt ? '收' : '领' }}这 {{ visible.length }} 行</button><small v-if="found.missing.length" class="field-error">没找到：{{ found.missing.join('、') }}</small></template>
      <label v-if="found.candidates.size"><input v-model="checkedVersion" type="checkbox" :disabled="disabled" @change="emit('touched', prefix)"> 已核对 {{ found.candidates.size }} 行 A / A0 候选，确认实物与 ERP 图纸版本一致</label>
      <small v-if="searchIssue" class="field-error" role="alert">{{ searchIssue }}</small>
    </div>
    <TableScroll :label="field.label"><div data-table-scroll class="warehouse-scroll" tabindex="0" :aria-label="`${field.label}明细表，可左右滚动`">
      <table :aria-label="`${field.label}明细`">
        <thead><tr><th scope="col" class="col-index"><label v-if="selectable" class="line-pick"><input type="checkbox" :checked="allPicked" :indeterminate="somePicked && !allPicked" :disabled="disabled || !visible.length" :aria-label="pickAllLabel" @change="pickAll(($event.target as HTMLInputElement).checked)" /><span>{{ receipt ? '到货' : '领用' }}</span></label><template v-else>序号</template></th><th v-for="column in columns" :key="column.key" scope="col" :class="`col-${column.key}`">{{ column.key === 'quantity' ? (field.warehouse === 'receipt' ? '本次合格数量' : '本次出库数量') : column.label }}</th></tr></thead>
        <tbody><tr v-for="i in indices" :key="model[i]!.line || model[i]!.stock" :class="{ 'conflict-line': Boolean(conflictOf(model[i]!)), 'partial-line': partial(model[i]!), 'unpicked-line': !picked(model[i]!), 'excess-line': Boolean(excess(model[i]!)) }">
          <td :data-label="selectable ? (receipt ? '到货' : '领用') : '序号'" class="line-index"><label v-if="selectable" class="line-pick" :for="inputId(i, 'selected')"><input :id="inputId(i, 'selected')" type="checkbox" :checked="picked(model[i]!)" :disabled="disabled" :aria-label="`${pickName}：第 ${i + 1} 行 ${itemName(model[i]!)}`" @click="onPickClick(i, $event)" @change="onPick(i, ($event.target as HTMLInputElement).checked)" /><span>{{ i + 1 }}</span></label><template v-else>{{ i + 1 }}</template><span :id="rowId(i)" hidden>第 {{ i + 1 }} 行 {{ itemName(model[i]!) }}</span></td>
          <td v-for="column in columns" :key="column.key" :data-label="column.key === 'quantity' ? (field.warehouse === 'receipt' ? '本次合格数量' : '本次出库数量') : column.label" :class="[`col-${column.key}`, { 'editable-cell': !column.displayOnly, 'remark-cell': column.key === 'remark', 'material-cell': column.key === 'material_label' }]" :data-field-path="path(i, column.key)">
            <span v-if="column.displayOnly" class="material-value">{{ shown(model[i]!, column.key) }}<strong v-if="column.key === 'spec_label' && found.candidates.has(i)" class="field-error candidate-number">搜索图号 {{ found.candidates.get(i) }} · 版本候选</strong></span>
            <template v-else>
              <label :id="`${inputId(i, column.key)}-label`" class="visually-hidden" :for="inputId(i, column.key)">{{ column.label }}</label>
              <textarea v-if="column.key === 'remark'" :id="inputId(i, column.key)" v-model="model[i]![column.key]" :aria-labelledby="nameOf(i, column.key)" :disabled="disabled || !picked(model[i]!)" :placeholder="column.placeholder" maxlength="500" rows="2" :aria-invalid="Boolean(issues?.[path(i, column.key)])" :aria-describedby="`${inputId(i, column.key)}-help`" @blur="emit('touched', path(i, column.key))" />
              <input v-else :id="inputId(i, column.key)" v-model="model[i]![column.key]" v-validity="column.key === 'quantity' ? excess(model[i]!) : ''" :aria-labelledby="nameOf(i, column.key)" :disabled="disabled || !picked(model[i]!)" inputmode="decimal" autocomplete="off" :aria-invalid="Boolean(errorOf(i, column.key))" :aria-describedby="`${inputId(i, column.key)}-help`" @blur="emit('touched', path(i, column.key))" />
              <small :id="`${inputId(i, column.key)}-help`" :class="{ 'field-error': errorOf(i, column.key) }">{{ errorOf(i, column.key) || column.hint }}</small>
              <template v-if="column.key === 'quantity' && cancelShown(model[i]!)">
                <label class="remainder-cancel" :class="{ 'is-on': model[i]!.cancel_remainder }"><input v-model="model[i]!.cancel_remainder" type="checkbox" :disabled="disabled || Boolean(cancelBlocked(model[i]!))" :aria-label="`第 ${i + 1} 行余量不再到货`" />余量 {{ restText(model[i]!) }} 不再到货</label>
                <p v-if="cancelBlocked(model[i]!)" class="remainder-note">{{ cancelBlocked(model[i]!) }}</p>
              </template>
            </template>
            <small v-if="column.key === 'material_label' && conflictOf(model[i]!)" class="conflict-note">{{ !picked(model[i]!) ? '已取消本次领用。' : '' }}{{ conflictNote(model[i]!) }}</small>
          </td>
        </tr></tbody>
      </table>
    </div></TableScroll>
    <p v-if="!visible.length && model.length" class="muted">当前筛选下没有物料。</p>
    <div v-if="visible.length > 20" class="warehouse-pages"><button type="button" :disabled="start === 0" @click="page--">上一页明细</button><span>{{ start + 1 }}–{{ Math.min(start + 20, visible.length) }} / {{ visible.length }}</span><button type="button" :disabled="start + 20 >= visible.length" @click="page++">下一页明细</button></div>
  </fieldset>
</template>
<style scoped>
.warehouse-lines { grid-column: 1 / -1; min-width: 0; margin: 0; border: 1px solid var(--field-line); border-radius: 10px; padding: 14px; }
legend { font-weight: 650; padding: 0 6px; }
.warehouse-scroll { position: relative; overflow: auto; max-width: 100%; max-height: 520px; border: 1px solid var(--field-line); border-radius: 6px; }
table { border-collapse: separate; border-spacing: 0; width: 100%; font-size: 13px; }
/* 列宽按「1366 桌面侧栏约 1040px 内放下全部列」收紧：只读数量列窄、表头可换行，数量与备注输入列不再需要横向滚动。 */
th, td { padding: 8px; min-width: 64px; border-bottom: 1px solid var(--field-line); border-right: 1px solid var(--field-line); text-align: left; vertical-align: top; }
th { position: sticky; top: 0; background: var(--subtle-2); z-index: 1; white-space: nowrap; }
th.col-material_label, th.col-spec_label { white-space: normal; }
th:first-child, td:first-child { min-width: 36px; }
.line-pick { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; font-weight: inherit; }
.line-pick input { width: 16px; height: 16px; min-height: 0; margin: 0; padding: 0; flex: none; accent-color: var(--brand); }
.unpicked-line td:not(.line-index) { color: var(--ink-5); background: var(--subtle); }
.unpicked-line td:not(.line-index) .material-value { opacity: .7; }
.remainder-cancel { display: flex; align-items: flex-start; gap: 6px; margin-top: 6px; font-size: 12px; line-height: 1.4; color: var(--ink-3); cursor: pointer; }
.remainder-cancel input { width: 14px; height: 14px; min-height: 0; margin: 1px 0 0; padding: 0; flex: none; accent-color: var(--risk); }
.remainder-cancel.is-on { color: var(--risk); font-weight: 600; }
.remainder-note { margin: 4px 0 0; font-size: 11px; line-height: 1.4; color: var(--warn); }
.pick-all-mobile { display: none; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; }
.pick-all-mobile input { width: 16px; height: 16px; min-height: 0; margin: 0; accent-color: var(--brand); }
.material-value { display: block; white-space: pre-line; overflow-wrap: anywhere; max-width: 220px; }
.material-cell .material-value { min-width: 110px; }
.col-spec_label .material-value { min-width: 120px; }
.editable-cell { min-width: 96px; }
.remark-cell { min-width: 120px; }
.warehouse-summary { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 14px; margin: 8px 0; }
.warehouse-fill { display: inline-flex; gap: 6px; }
.warehouse-fill button { min-height: 30px; padding: 4px 12px; font: inherit; font-size: 13px; color: var(--brand-ink); background: var(--paper, #fff); border: 1px solid var(--field-line); border-radius: 5px; cursor: pointer; }
.warehouse-fill button:disabled { cursor: not-allowed; opacity: .6; }
.warehouse-search { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; margin: 8px 0; font-size: 13px; }
.warehouse-search input[type=search] { flex: 0 1 380px; width: auto; min-width: 200px; }
.warehouse-search button { min-height: 34px; padding: 4px 12px; font: inherit; color: var(--brand-ink); background: var(--paper, #fff); border: 1px solid var(--brand); border-radius: 5px; cursor: pointer; }
.warehouse-search button:disabled { cursor: not-allowed; opacity: .6; }
.candidate-number { display: block; margin-top: 4px; }
.warehouse-search label { display: flex; align-items: center; gap: 6px; }
.warehouse-search label input[type=checkbox] { width: 18px; height: 18px; min-height: 0; flex: none; margin: 0; }
.warehouse-search small { margin: 0; font-size: 12px; }
.warehouse-filter { display: inline-flex; flex-wrap: wrap; gap: 6px; }
.warehouse-filter button { min-height: 30px; padding: 4px 12px; font: inherit; font-size: 13px; color: var(--ink-3); background: var(--paper, #fff); border: 1px solid var(--field-line); border-radius: 15px; cursor: pointer; }
.warehouse-filter button.active { color: var(--brand-ink); border-color: var(--brand); background: var(--brand-wash, var(--subtle-2)); font-weight: 600; }
.partial-line td { background: var(--warn-wash); }
.conflict-line td, .conflict-line .material-cell, .excess-line td { background: var(--risk-wash); }
input, textarea { box-sizing: border-box; width: 100%; min-height: 38px; padding: 8px; font: inherit; border: 1px solid var(--field-line); border-radius: 5px; background: var(--paper, #fff); }
textarea { resize: vertical; }
small { display: block; color: var(--mute); font-size: 11px; line-height: 1.4; margin-top: 4px; }
.conflict-note { color: var(--risk); font-size: 12px; }
.field-error { color: var(--risk); }
[aria-invalid='true'] { border-color: var(--risk); }
.warehouse-pages { display: flex; gap: 12px; align-items: center; margin-top: 12px; }
@media (max-width: 800px) {
  .warehouse-lines { padding: 10px; }
  .warehouse-scroll { max-height: none; border: none; overflow: visible; }
  table, tbody, tr, td { display: block; width: 100%; box-sizing: border-box; }
  thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
  /* 窄屏用汇总栏里的「全选」；表头只对读屏保留列名，表头里的同名复选框不再可聚焦，免得出现两个「全选本次到货明细」。 */
  thead .line-pick { visibility: hidden; }
  tr { border: 1px solid var(--field-line); border-radius: 8px; margin-bottom: 12px; overflow: hidden; }
  td { min-width: 0 !important; border-right: 0; padding: 8px 10px; display: grid; grid-template-columns: 100px minmax(0, 1fr); gap: 6px; }
  td::before { content: attr(data-label); color: var(--mute); font-size: 12px; }
  .material-value { min-width: 0 !important; max-width: none; }
  .line-index { background: var(--subtle-2); font-weight: 650; }
  .pick-all-mobile { display: inline-flex; min-height: 36px; padding: 0 4px; }
  .editable-cell { grid-template-columns: minmax(0, 1fr); }
  td:last-child { border-bottom: none; }
  input, textarea { font-size: 16px; }
}
/* 手机（≤600px）：每行一张紧凑卡片——标题为序号＋物料，单元/库位与单位同行，
   需求、BOM 未领、待收/可用三项并排，下面是本次数量（收货时合格与隔离并排）和备注。 */
@media (max-width: 600px) {
  .warehouse-lines { padding: 8px; }
  .warehouse-fill { display: flex; width: 100%; }
  .warehouse-fill button { flex: 1 1 0; min-height: 40px; }
  .warehouse-search input[type=search] { flex: 1 1 100%; }
  .warehouse-search button { min-height: 40px; }
  .warehouse-filter { display: flex; width: 100%; }
  .warehouse-filter button { flex: 1 1 auto; min-height: 40px; }
  tr { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); grid-auto-flow: row dense; margin-bottom: 10px; }
  td { display: block; grid-column: span 6; padding: 6px 10px; border-bottom: 0; }
  td::before { display: block; font-size: 11px; line-height: 1.4; margin-bottom: 2px; }
  .line-index { grid-column: span 1; display: flex; align-items: center; justify-content: center; padding: 8px 0; font-size: 13px; }
  .line-index::before { content: none; }
  .line-pick { min-height: 40px; min-width: 40px; justify-content: center; }
  .line-pick input { width: 20px; height: 20px; }
  .pick-all-mobile { flex: none; min-height: 40px; }
  .pick-all-mobile input { width: 20px; height: 20px; }
  .remainder-cancel { min-height: 32px; align-items: center; font-size: 13px; }
  .remainder-cancel input { width: 18px; height: 18px; margin: 0; }
  .material-cell { grid-column: span 5; background: var(--subtle-2); font-weight: 650; padding: 8px 10px; }
  .material-cell::before { content: none; }
  .material-cell .material-value { white-space: normal; }
  .col-spec_label .material-value { white-space: normal; color: var(--ink-3); }
  .col-assembly_unit, .col-location { grid-column: span 4; }
  .col-unit, .col-required_quantity, .col-bom_remaining, .col-remaining { grid-column: span 2; }
  .receipt-lines .col-quantity, .col-pending_quantity { grid-column: span 3; }
  .editable-cell small:not(.field-error) { display: none; }
  .remark-cell textarea { min-height: 40px; }
  .partial-line .material-cell { background: var(--warn-wash); }
  .excess-line .material-cell { background: var(--risk-wash); }
  .unpicked-line .material-cell { background: var(--subtle); }
}
</style>
