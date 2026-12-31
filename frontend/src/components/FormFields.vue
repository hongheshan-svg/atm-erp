<script setup lang="ts">
import BusinessTable from './BusinessTable.vue'
import { ElSelect, ElOption } from 'element-plus'
import type { Field, Row } from '../types'
import { applicableFields, defaults } from '../forms'
import { computed, nextTick, reactive, ref, useId, watchEffect } from 'vue'
import { useNarrow } from '../utils/media'
import InlineDocumentField from './InlineDocumentField.vue'
import RemoteSelect from './RemoteSelect.vue'
import ProcessSteps from './ProcessSteps.vue'
import InitialPasswordInput from './InitialPasswordInput.vue'
import type { SharedConflict } from '../modules/warehouse-lines'
import WarehouseLines from './WarehouseLines.vue'
import { flowFor } from '../flows'
const props = defineProps<{ fields: Field[]; sharedConflicts?: SharedConflict[]; disabled?: boolean; readonly?: boolean; compact?: boolean; issues?: Record<string, string>; prefix?: string }>()
const emit = defineEmits<{ touched: [path: string]; uploading: [value: boolean] }>()
const uid = useId()
const root = ref<HTMLElement>()
const children = new Map<string, { focusPath: (path: string) => Promise<void> }>()
const personSelect = (field: Field) => ['manager', 'members', 'assignee', 'assignees', 'installer', 'acceptor', 'user', 'users'].includes(field.key)
const multiSelects = new Map<string, { blur: () => void }>()
const fieldPath = (key: string) => props.prefix ? `${props.prefix}.${key}` : key
const fieldId = (key: string) => `${uid}-${key}`
const issue = (key: string) => props.issues?.[fieldPath(key)]
async function focusPath(path: string) {
  const relative = props.prefix ? path.slice(props.prefix.length + 1) : path
  const [key, index] = relative.split('.')
  if (props.fields.find(field => field.key === key)?.warehouse) {
    await children.get(key!)?.focusPath(path)
  } else if (index != null && /^\d+$/.test(index)) {
    pages[key!] = Math.floor(Number(index) / 20)
    await nextTick()
    await children.get(`${key}.${index}`)?.focusPath(path)
  } else {
    const target = Array.from(root.value?.querySelectorAll<HTMLElement>('[data-field-path]') || []).find(el => el.dataset.fieldPath === path)
    target?.scrollIntoView?.({ block: 'center' })
    target?.querySelector<HTMLElement>('input, select, textarea, button')?.focus()
  }
}
// 手机宽度下只读明细表改成逐行卡片：横滚会把待收、金额等关键列挤出屏外。
const cardMode = useNarrow()
defineExpose({ focusPath })
const model = defineModel<Row>({ required: true })
const visibleFields = computed(() => applicableFields(props.fields, model.value))
const optionsOf = (field: Field) => field.optionsFor ? field.optionsFor(model.value) : field.options
// 联动选项变化后，原选中值可能已不属于新范围（例如换了项目），留着只会在提交时被服务端拒绝。
watchEffect(() => {
  if (props.readonly) return
  for (const field of visibleFields.value) {
    if (!field.optionsFor) continue
    const value = model.value[field.key]
    const allowed = field.optionsFor(model.value).map(option => String(option.value))
    if (Array.isArray(value)) {
      const retained = value.filter(item => allowed.includes(String(item)))
      if (retained.length !== value.length) model.value[field.key] = retained
    } else if (value !== '' && value != null && !allowed.includes(String(value))) model.value[field.key] = ''
  }
})
const pages = reactive<Record<string, number>>({})
const start = (key: string) => Math.min(pages[key] || 0, Math.max(0, Math.ceil((model.value[key]?.length || 0) / 20) - 1)) * 20
const indices = (key: string) => Array.from({ length: Math.min(20, (model.value[key]?.length || 0) - start(key)) }, (_, i) => start(key) + i)
// 多行只读单元格：首行为主值，其余行为小字。
const cellLines = (value: unknown) => (value == null || value === '' ? '—' : String(value)).split('\n').filter(Boolean)
function readonlyValue(field: Field) {
  const value = model.value[field.key]
  const options = optionsOf(field)
  if (options) return options.filter(option => (Array.isArray(value) ? value : [value]).includes(option.value)).map(option => option.label).join('、') || '—'
  return value === true ? '启用' : value === false ? '停用' : value == null || value === '' ? '—' : String(value)
}
</script>
<template>
  <div ref="root" class="fields" :class="{ 'readonly-fields': readonly, 'fields-inline': compact }">
    <template v-for="field in visibleFields" :key="field.key">
      <WarehouseLines v-if="field.warehouse && !readonly" v-model="model[field.key]" :field="field" :context="model" :shared-conflicts="sharedConflicts" :disabled="disabled" :prefix="fieldPath(field.key)" :issues="issues" :ref="(el: any) => { if (el) children.set(field.key, el); else children.delete(field.key) }" @touched="emit('touched', $event)" />
      <fieldset v-else-if="field.type === 'rows'" class="row-list" :class="{ 'row-list-compact': field.compact || field.dense, 'row-list-dense': field.dense }">
        <legend>{{ field.label }} · {{ model[field.key]?.length || 0 }} 行</legend>
        <p v-if="field.hint" class="form-hint">{{ field.hint }}</p>
        <ol v-if="readonly && cardMode" class="row-cards" :aria-label="field.label">
          <li v-for="(row, index) in model[field.key]" :key="index" class="row-card">
            <template v-for="column in field.fields?.filter(c => !c.hidden)" :key="column.key">
              <div v-if="column.flow && flowFor(column.flow, row)" class="row-card-flow"><span>{{ column.label }}：</span><ProcessSteps :flow="flowFor(column.flow, row)!" compact /></div>
              <div v-else-if="column.multiline" class="row-card-line is-multiline" :class="{ 'is-short': column.short }"><span>{{ column.label }}{{ column.short ? '' : '：' }}</span><b class="cell-lines"><span v-for="(line, n) in cellLines(row[column.key])" :key="n" :class="n ? 'cell-sub' : 'cell-main'">{{ line }}</span><a v-if="column.href?.(row)" class="cell-link" :href="column.href!(row)" target="_blank" rel="noopener noreferrer">{{ column.hrefLabel?.(row) || '打开链接' }} ↗</a></b></div>
              <div v-else class="row-card-line" :class="{ 'is-short': column.short }"><span>{{ column.label }}{{ column.short ? '' : '：' }}</span><b>{{ row[column.key] == null || row[column.key] === '' ? '—' : row[column.key] }}</b></div>
            </template>
          </li>
          <li v-if="!model[field.key]?.length" class="row-card-empty">暂无明细</li>
        </ol>
        <BusinessTable v-else-if="readonly" :label="field.label" :data="model[field.key]" max-height="430" stripe>
          <el-table-column v-for="column in field.fields?.filter(c => !c.hidden)" :key="column.key" :label="column.label" :prop="column.key" :min-width="column.flow ? 150 : column.width ?? 140" :show-overflow-tooltip="!column.flow && !column.multiline"
            ><template v-if="column.flow" #default="{ row }"
              ><ProcessSteps v-if="flowFor(column.flow, row)" :flow="flowFor(column.flow, row)!" compact /><span v-else>{{ row[column.key] }}</span></template
            ><template v-else-if="column.multiline" #default="{ row }"
              ><span class="cell-lines"><span v-for="(line, n) in cellLines(row[column.key])" :key="n" :class="n ? 'cell-sub' : 'cell-main'">{{ line }}</span><a v-if="column.href?.(row)" class="cell-link" :href="column.href!(row)" target="_blank" rel="noopener noreferrer">{{ column.hrefLabel?.(row) || '打开链接' }} ↗</a></span></template
            ></el-table-column
          >
        </BusinessTable>
        <div v-for="i in readonly ? [] : indices(field.key)" :key="i" class="line-fields" :class="{ 'line-fields-compact': field.compact || field.dense, 'line-fields-dense': field.dense }">
          <p class="line-number">第 {{ i + 1 }} 行</p>
          <FormFields v-model="model[field.key][i]" :fields="field.fields!" :disabled="disabled" :compact="field.compact || field.dense" :prefix="`${fieldPath(field.key)}.${i}`" :issues="issues" :ref="(el: any) => { if (el) children.set(`${field.key}.${i}`, el); else children.delete(`${field.key}.${i}`) }" @touched="emit('touched', $event)" @uploading="emit('uploading', $event)" />
          <el-button v-if="!disabled && !field.readonly" @click="model[field.key].splice(i, 1)">移除此行</el-button>
        </div>
        <div v-if="!readonly && model[field.key]?.length > 20"><button type="button" :disabled="start(field.key) === 0" @click="pages[field.key] = start(field.key) / 20 - 1">上一页明细</button> {{ start(field.key) + 1 }}–{{ Math.min(start(field.key) + 20, model[field.key].length) }} / {{ model[field.key].length }} <button type="button" :disabled="start(field.key) + 20 >= model[field.key].length" @click="pages[field.key] = start(field.key) / 20 + 1">下一页明细</button></div>
        <el-button v-if="!disabled && !field.readonly" @click="model[field.key].push(defaults(field.fields!)); pages[field.key] = Math.floor((model[field.key].length - 1) / 20)">添加行</el-button>
      </fieldset>
      <fieldset v-else-if="field.type === 'checks' && !field.hidden" class="role-checks" :data-field-path="fieldPath(field.key)" @focusout="emit('touched', fieldPath(field.key))" :aria-describedby="`${fieldId(field.key)}-help`" :disabled="disabled || field.readonly">
        <legend>{{ field.label }}</legend>
        <label v-for="option in field.options" :key="option.value">
          <input v-model="model[field.key]" type="checkbox" :value="option.value" /> {{ option.label }}
        </label>
        <span :id="`${fieldId(field.key)}-help`"><small v-if="field.hint">{{ field.hint }}</small><small v-if="issue(field.key)" class="field-error">{{ issue(field.key) }}</small></span>
      </fieldset>
      <div v-else-if="!field.hidden" class="field" :data-field-path="fieldPath(field.key)" @focusout="emit('touched', fieldPath(field.key))" :class="{ 'field-wide': field.wide || field.type === 'textarea', 'field-sized': field.width != null }" :style="field.width != null ? { '--field-width': typeof field.width === 'number' ? `${field.width}px` : field.width } : undefined">
        <label :for="fieldId(field.key)">{{ field.label }}<small v-if="field.optional && !readonly">（选填）</small></label>
        <textarea v-if="readonly" :value="readonlyValue(field)" :id="fieldId(field.key)" :aria-invalid="Boolean(issue(field.key))" :aria-describedby="`${fieldId(field.key)}-help`" :aria-label="field.label" readonly rows="1" class="readonly-text" />
        <InlineDocumentField v-else-if="field.upload" v-model="model[field.key]" :field="field" :disabled="disabled || field.readonly" :id="fieldId(field.key)" :invalid="Boolean(issue(field.key))" :described-by="`${fieldId(field.key)}-help`" @busy="emit('uploading', $event)" />
        <RemoteSelect v-else-if="field.remotePath" v-model="model[field.key]" :path="field.remotePath" :params="field.remoteParams" :accept="field.remoteFilterFor ? field.remoteFilterFor(model) : field.remoteFilter" :describe="field.remoteLabel" :label="field.label" :required="!field.optional" :disabled="disabled || field.readonly" :input-id="fieldId(field.key)" :invalid="Boolean(issue(field.key))" :described-by="`${fieldId(field.key)}-help`" />
        <InitialPasswordInput v-else-if="field.type === 'password' && field.randomPassword" v-model="model[field.key]" :input-id="fieldId(field.key)" :described-by="`${fieldId(field.key)}-help`" :label="field.label" :required="!field.optional" :disabled="disabled || field.readonly" />
        <ElSelect v-else-if="field.type === 'multi' && field.searchableMulti" v-model="model[field.key]" :ref="(el: any) => { if (el) multiSelects.set(field.key, el); else multiSelects.delete(field.key) }" multiple filterable fit-input-width popper-class="executor-options" :popper-style="{ maxWidth: 'calc(100vw - 24px)' }" :id="fieldId(field.key)" :aria-label="field.label" :aria-invalid="Boolean(issue(field.key))" :aria-describedby="`${fieldId(field.key)}-help`" :disabled="disabled || field.readonly" :placeholder="field.placeholder || (personSelect(field) ? '可搜索姓名并选择多人' : '输入关键词搜索')" :no-match-text="personSelect(field) ? '没有匹配的人员' : '没有匹配项'" :no-data-text="personSelect(field) ? '暂无可选人员' : '暂无可选项'">
          <ElOption v-for="option in optionsOf(field)" :key="option.value" :label="option.label" :value="option.value" />
          <template #footer><div class="executor-options-footer"><span>已选 {{ model[field.key]?.length || 0 }} {{ personSelect(field) ? '人' : '项' }}</span><el-button size="small" type="primary" @click="multiSelects.get(field.key)?.blur()">完成选择</el-button></div></template>
        </ElSelect>
        <ElSelect v-else-if="field.type === 'select' && field.searchable" v-model="model[field.key]" filterable fit-input-width :clearable="Boolean(field.optional)" popper-class="executor-options" :popper-style="{ maxWidth: 'calc(100vw - 24px)' }" :id="fieldId(field.key)" :aria-label="field.label" :aria-invalid="Boolean(issue(field.key))" :aria-describedby="`${fieldId(field.key)}-help`" :disabled="disabled || field.readonly" :placeholder="field.placeholder || (personSelect(field) ? '可搜索姓名并选择' : '输入关键词搜索')" :no-match-text="personSelect(field) ? '没有匹配的人员' : '没有匹配项'" :no-data-text="personSelect(field) ? '暂无可选人员' : '暂无可选项'">
          <ElOption v-for="option in optionsOf(field)" :key="option.value" :label="option.label" :value="option.value" />
        </ElSelect>
        <select
          :id="fieldId(field.key)" :aria-invalid="Boolean(issue(field.key))" :aria-describedby="`${fieldId(field.key)}-help`" :aria-label="field.label"
          v-else-if="field.type === 'select' || field.type === 'multi'"
          v-model="model[field.key]"
          :multiple="field.type === 'multi'"
          :disabled="disabled || field.readonly"
          :required="!field.optional"
        >
          <option v-if="field.type !== 'multi'" value="">请选择</option>
          <option v-for="option in optionsOf(field)" :key="option.value" :value="option.value">
            {{ option.label }}
          </option>
        </select>
        <input
          :id="fieldId(field.key)" :aria-invalid="Boolean(issue(field.key))" :aria-describedby="`${fieldId(field.key)}-help`" :aria-label="field.label"
          v-else-if="field.type === 'boolean'"
          v-model="model[field.key]"
          type="checkbox"
          :disabled="disabled || field.readonly"
        />
        <input
          :id="fieldId(field.key)" :aria-invalid="Boolean(issue(field.key))" :aria-describedby="`${fieldId(field.key)}-help`" :aria-label="field.label"
          v-else-if="field.type === 'file'"
          type="file"
          :disabled="disabled || field.readonly"
          :required="!field.optional"
          @change="model[field.key] = ($event.target as HTMLInputElement).files?.[0]"
        />
        <textarea
          :id="fieldId(field.key)" :aria-invalid="Boolean(issue(field.key))" :aria-describedby="`${fieldId(field.key)}-help`" :aria-label="field.label"
          v-else-if="field.type === 'textarea'"
          v-model="model[field.key]"
          :disabled="disabled || field.readonly"
          :placeholder="field.placeholder"
          rows="4"
          :required="!field.optional"
        />
        <input
          :id="fieldId(field.key)" :aria-invalid="Boolean(issue(field.key))" :aria-describedby="`${fieldId(field.key)}-help`" :aria-label="field.label"
          v-else
          v-model="model[field.key]"
          :type="field.type === 'date' ? 'date' : field.type === 'password' ? 'password' : 'text'"
          :disabled="disabled || field.readonly"
          :required="!field.optional"
          :autocomplete="field.type === 'password' ? 'new-password' : 'off'"
          :placeholder="field.placeholder"
          :list="field.suggestions ? `${fieldId(field.key)}-suggestions` : undefined"
          :inputmode="field.numeric ? (field.numeric.signed ? 'text' : field.numeric.scale ? 'decimal' : 'numeric') : undefined"
        />
        <datalist v-if="field.suggestions && !readonly" :id="`${fieldId(field.key)}-suggestions`"><option v-for="value in field.suggestions" :key="value" :value="value" /></datalist>
        <span :id="`${fieldId(field.key)}-help`" class="field-help"><small v-if="field.hint && !readonly">{{ field.hint }}</small><small v-if="issue(field.key)" class="field-error">{{ issue(field.key) }}</small></span>
      </div>
    </template>
  </div>
</template>
<style scoped>
.row-cards { list-style: none; margin: 0; padding: 0; display: grid; gap: 8px; }
.row-card { display: grid; gap: 4px; padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface, #fff); font-size: 13px; }
.row-card-line { display: flex; gap: 6px; line-height: 1.6; }
.row-card-line > span { color: var(--mute); flex: none; }
.row-card-line > b { font-weight: 500; min-width: 0; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.row-card-flow { display: grid; gap: 4px; }
.row-card-flow > span { color: var(--mute); }
.row-card-empty { color: var(--mute); font-size: 13px; padding: 8px 0; }
/* 带「短值」列的卡片排成两栏：数量、日期两两并排，名称等长值仍占整行。 */
.row-card:has(> .is-short) { grid-template-columns: repeat(2, minmax(0, 1fr)); column-gap: 12px; }
.row-card:has(> .is-short) > :not(.is-short) { grid-column: 1 / -1; }
/* 两栏里的短值标签在上、值在下，窄屏上日期不会被拆成两行。 */
.row-card-line.is-short { flex-direction: column; gap: 0; line-height: 1.5; }
.row-card-line.is-short > span { font-size: 12px; }
.cell-lines { display: grid; gap: 2px; min-width: 0; white-space: normal; overflow-wrap: anywhere; line-height: 1.5; }
.cell-lines .cell-main { font-weight: 600; color: var(--ink); }
.cell-lines .cell-sub { font-size: 12px; font-weight: 400; color: var(--ink-4); }
.cell-lines .cell-link { justify-self: start; font-size: 12px; font-weight: 400; }
.row-card-line.is-multiline > b { display: grid; }
.readonly-fields input:not([type='checkbox']), .readonly-fields textarea, .readonly-fields select { border-color: transparent; background: transparent; color: var(--ink); padding: 0; min-height: 24px; font-size: 14px; opacity: 1; -webkit-text-fill-color: var(--ink); }
.readonly-fields .field > label { color: var(--mute); font-size: 12px; }
.readonly-fields .field { gap: 4px; }
.readonly-fields .readonly-text { field-sizing: content; resize: none; line-height: 1.6; width: 100%; min-height: 26px; }
.field-help { display: grid; gap: 4px; }
.field-error { color: var(--risk); font-size: 13px; }
.field :is(input, select, textarea)[aria-invalid="true"] { border-color: var(--risk); }
@media (max-width: 600px) {
  /* 复选框（启用等）默认只有 16px 高：整行作为 40px 触控区。 */
  .field:has(> input[type='checkbox']) { display: flex; flex-direction: row; align-items: center; gap: 10px; min-height: 40px; }
  .field:has(> input[type='checkbox']) > label { display: flex; align-items: center; min-height: 40px; }
  .role-checks label { display: flex; align-items: center; min-height: 40px; }
}
</style>
