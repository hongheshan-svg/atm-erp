<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { quantityText as qty } from '../utils/quantity'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

const props = defineProps<{
  modelValue: boolean
  projectId: number
  revision?: string | number
  units: string[]
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  imported: []
}>()

const tab = ref<'import' | 'save'>('import')
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const search = ref('')
const templates = ref<Row[]>([])
const selectedId = ref<number | null>(null)
const sets = ref('1')
const targetUnit = ref('')
const skipInactive = ref(true)

// 从当前项目单元保存为模板
const sourceUnit = ref('')
const newName = ref('')
const newCategory = ref('')
const newDesc = ref('')

const filtered = computed(() => {
  const q = search.value.trim().toLowerCase()
  return templates.value.filter(t =>
    t.is_active &&
    (!q || [t.code, t.name, t.category, t.description].join(' ').toLowerCase().includes(q)),
  )
})

const currentTemplate = computed(() => filtered.value.find(t => t.id === selectedId.value) || null)

async function loadTemplates() {
  loading.value = true
  error.value = ''
  try {
    const res = await read('/business/unit-templates/', { include_lines: 'true', active_only: 'true' })
    templates.value = (res.results || []) as Row[]
    if (!selectedId.value && templates.value.length) {
      selectedId.value = Number(templates.value[0]!.id)
      targetUnit.value = String(templates.value[0]!.name || '')
    }
  } catch (e) {
    error.value = message(e)
  } finally {
    loading.value = false
  }
}

watch(
  () => props.modelValue,
  open => {
    if (open) {
      error.value = ''
      if (props.units.length && !sourceUnit.value) {
        sourceUnit.value = props.units[0]!
        newName.value = props.units[0]!
      }
      void loadTemplates()
    }
  },
)

function chooseTemplate(tpl: Row) {
  selectedId.value = Number(tpl.id)
  targetUnit.value = String(tpl.name || '')
}

async function importSelected() {
  if (!currentTemplate.value || saving.value) return
  saving.value = true
  error.value = ''
  try {
    const res = await write(
      `/business/projects/${props.projectId}/import-unit-template/`,
      {
        template: currentTemplate.value.id,
        sets: sets.value || '1',
        assembly_unit: targetUnit.value.trim() || currentTemplate.value.name,
        skip_inactive: skipInactive.value,
        expected_revision: props.revision,
      },
      requestKey(),
    )
    ElMessage.success(`已导入标准单元：新增 ${res.created} 行，合并 ${res.merged} 行${res.skipped ? `，跳过停用 ${res.skipped} 行` : ''}。`)
    emit('imported')
    emit('update:modelValue', false)
  } catch (e) {
    error.value = message(e)
  } finally {
    saving.value = false
  }
}

async function saveUnitAsTemplate() {
  if (saving.value) return
  if (!newName.value.trim()) {
    error.value = '请填写标准单元模板名称。'
    return
  }
  saving.value = true
  error.value = ''
  try {
    const res = await write(
      `/business/projects/${props.projectId}/save-unit-template/`,
      {
        assembly_unit: sourceUnit.value,
        name: newName.value.trim(),
        category: newCategory.value.trim(),
        description: newDesc.value.trim(),
        skip_inactive: true,
      },
      requestKey(),
    )
    ElMessage.success(`已保存为标准单元模板 ${res.code}（共 ${res.line_count} 行物料）。`)
    newCategory.value = ''
    newDesc.value = ''
    tab.value = 'import'
    await loadTemplates()
    chooseTemplate(res)
  } catch (e) {
    error.value = message(e)
  } finally {
    saving.value = false
  }
}
</script>
<template>
  <el-dialog :model-value="modelValue" title="标准装配单元 BOM 积木库" width="min(880px, 94vw)" @close="emit('update:modelValue', false)">
    <div class="ut-tabs" role="tablist">
      <button type="button" :class="{ active: tab === 'import' }" @click="tab = 'import'">导入标准单元到本项目</button>
      <button type="button" :class="{ active: tab === 'save' }" @click="tab = 'save'">从本项目沉淀标准单元</button>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" style="margin-bottom: 10px" role="alert" />

    <div v-if="tab === 'import'" class="ut-import-grid">
      <div class="ut-list-pane">
        <input v-model="search" aria-label="搜索标准单元模板" placeholder="搜索编号、单元名称或分类" />
        <p v-if="!loading && !filtered.length" class="muted" style="margin-top: 12px">暂无可用标准单元模板，可切到「从本项目沉淀标准单元」保存成熟单元。</p>
        <ul v-else class="ut-list">
          <li v-for="tpl in filtered" :key="tpl.id">
            <button type="button" class="ut-card" :class="{ active: selectedId === tpl.id }" @click="chooseTemplate(tpl)">
              <strong>{{ tpl.name }}</strong>
              <small>{{ tpl.code }}{{ tpl.category ? ` · ${tpl.category}` : '' }} · {{ tpl.line_count }} 行</small>
            </button>
          </li>
        </ul>
      </div>

      <div class="ut-detail-pane">
        <template v-if="currentTemplate">
          <h4>{{ currentTemplate.name }} <small class="muted">{{ currentTemplate.code }}</small></h4>
          <p v-if="currentTemplate.description" class="muted" style="margin: 0 0 8px">{{ currentTemplate.description }}</p>
          <div class="ut-import-form">
            <label>目标装配单元名<input v-model="targetUnit" aria-label="目标装配单元名" placeholder="如：上料单元-1" :disabled="saving" /></label>
            <label>导入套数<input v-model="sets" aria-label="导入套数" inputmode="decimal" :disabled="saving" /></label>
            <label class="inline-check"><input v-model="skipInactive" type="checkbox" :disabled="saving" />自动跳过停用物料</label>
          </div>
          <ul class="ut-lines-preview">
            <li v-for="line in currentTemplate.lines || []" :key="line.id">
              <span>{{ line.item_name }} <small class="muted">{{ line.item_code }} {{ line.specification }}</small></span>
              <strong>× {{ qty(line.quantity) }} {{ line.unit }}</strong>
            </li>
          </ul>
          <el-button type="primary" :loading="saving" @click="importSelected">导入到本项目 BOM</el-button>
        </template>
        <p v-else class="muted">请在左侧选择一个标准单元模板查看明细并导入。</p>
      </div>
    </div>

    <form v-else class="ut-save-form" @submit.prevent="saveUnitAsTemplate">
      <p class="muted" style="margin: 0">把当前项目里已经成熟定型的某个装配单元保存为全公司可复用的标准单元模板，供新项目一键导入和报价成本卷算。</p>
      <label>
        选择本项目装配单元
        <select v-model="sourceUnit" aria-label="选择要保存的装配单元" :disabled="saving || !units.length">
          <option v-for="u in units" :key="u" :value="u">{{ u || '未分单元' }}</option>
        </select>
      </label>
      <label>模板名称<input v-model="newName" aria-label="标准单元模板名称" placeholder="例如：标准振动盘上料单元" required :disabled="saving" /></label>
      <label>分类（选填）<input v-model="newCategory" aria-label="标准单元分类" placeholder="例如：上料单元 / 视觉检测 / 电控柜" :disabled="saving" /></label>
      <label>适用说明（选填）<textarea v-model="newDesc" rows="2" placeholder="适用工况、节拍或注意事项" :disabled="saving" /></label>
      <div><el-button type="primary" native-type="submit" :loading="saving" :disabled="!units.length">保存为标准单元模板</el-button></div>
    </form>

    <template #footer><el-button @click="emit('update:modelValue', false)">关闭</el-button></template>
  </el-dialog>
</template>
<style scoped>
.ut-tabs { display: flex; gap: 8px; margin-bottom: 12px; }
.ut-tabs button { padding: 6px 12px; border: 1px solid var(--field-line); border-radius: 6px; background: var(--surface); color: var(--ink-2); cursor: pointer; font-size: 13px; }
.ut-tabs button.active { border-color: var(--brand-line); background: var(--brand-wash-2); color: var(--brand-ink); font-weight: 600; }
.ut-import-grid { display: grid; grid-template-columns: minmax(220px, 0.9fr) minmax(0, 1.3fr); gap: 14px; }
.ut-list-pane { display: grid; gap: 8px; align-content: start; }
.ut-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; max-height: 360px; overflow-y: auto; }
.ut-card { width: 100%; text-align: left; padding: 8px 10px; border: 1px solid var(--surface-border); border-radius: 6px; background: var(--surface); color: inherit; cursor: pointer; display: grid; gap: 2px; }
.ut-card.active { border-color: var(--brand-line); background: var(--brand-wash-2); }
.ut-card small { color: var(--mute); font-size: 12px; }
.ut-detail-pane { display: grid; gap: 10px; align-content: start; }
.ut-detail-pane h4 { margin: 0; font-size: 15px; }
.ut-import-form { display: grid; grid-template-columns: 1fr 110px; gap: 8px 10px; align-items: end; }
.ut-import-form label { display: grid; gap: 4px; font-size: 12px; }
.ut-import-form .inline-check { grid-column: 1 / -1; display: flex; align-items: center; gap: 6px; }
.ut-lines-preview { list-style: none; margin: 0; padding: 8px; border: 1px solid var(--surface-border); border-radius: 6px; background: var(--surface); max-height: 220px; overflow-y: auto; display: grid; gap: 6px; font-size: 12px; }
.ut-lines-preview li { display: flex; justify-content: space-between; gap: 8px; }
.ut-save-form { display: grid; gap: 10px; max-width: 520px; }
.ut-save-form label { display: grid; gap: 5px; font-size: 13px; }
@media (max-width: 720px) { .ut-import-grid { grid-template-columns: 1fr; } }
</style>
