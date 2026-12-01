<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { can } from '../session'
import { message, requestKey } from '../utils/request'

type TableCount = { key: string; label: string; count: number }
type PurgeModule = {
  key: string
  label: string
  description: string
  cascades: string[]
  expanded: string[]
  total: number
  documents: number
  tables: TableCount[]
}
type PurgePreview = {
  selected: string[]
  expanded: string[]
  cascaded: string[]
  total_records: number
  total_documents: number
  warnings: string[]
}
type PurgeOutcome = {
  selected_modules: string[]
  cleared_modules: string[]
  cascaded_modules: string[]
  total_deleted: number
  deleted_documents: number
  deleted_counts: Record<string, number>
  table_counts: Record<string, number>
  audit_id: number
}

const modules = ref<PurgeModule[]>([])
const preserved = ref<string[]>([])
const confirmPhrase = ref('确认清空')
const lockedThrough = ref<string | null>(null)
const selected = ref<string[]>([])
const preview = ref<PurgePreview>({ selected: [], expanded: [], cascaded: [], total_records: 0, total_documents: 0, warnings: [] })
const loading = ref(false)
const loadError = ref('')
const dialogOpen = ref(false)
const submitting = ref(false)
const submitError = ref('')
const reason = ref('')
const confirmText = ref('')
const password = ref('')
const acknowledged = ref(false)
const outcome = ref<PurgeOutcome | null>(null)

let generation = 0
let key = requestKey()
onBeforeUnmount(() => { generation++ })
watch([selected, reason, confirmText, password], () => { key = requestKey() }, { deep: true })

const moduleMap = computed(() => new Map(modules.value.map(item => [item.key, item])))
const selectedSet = computed(() => new Set(selected.value))
const expandedKeys = computed(() => {
  const keys = new Set<string>()
  for (const modKey of selected.value) {
    const def = moduleMap.value.get(modKey)
    if (def) def.expanded.forEach(item => keys.add(item))
    else keys.add(modKey)
  }
  return modules.value.map(item => item.key).filter(item => keys.has(item))
})
const expandedSet = computed(() => new Set(expandedKeys.value))
const cascadedKeys = computed(() => expandedKeys.value.filter(item => !selectedSet.value.has(item)))
const expandedModules = computed(() => expandedKeys.value.map(item => moduleMap.value.get(item)).filter((item): item is PurgeModule => Boolean(item)))
const totalPreviewRecords = computed(() => preview.value.expanded.length === expandedKeys.value.length
  ? preview.value.total_records
  : expandedModules.value.reduce((sum, item) => sum + item.total, 0))
const totalPreviewDocuments = computed(() => preview.value.expanded.length === expandedKeys.value.length
  ? preview.value.total_documents
  : expandedModules.value.reduce((sum, item) => sum + item.documents, 0))
const canSubmit = computed(() =>
  !submitting.value
  && expandedKeys.value.length > 0
  && reason.value.trim().length > 0
  && confirmText.value.trim() === confirmPhrase.value
  && password.value.length > 0
  && acknowledged.value,
)

function labelOf(modKey: string) {
  return moduleMap.value.get(modKey)?.label || modKey
}
function cascadeLabels(item: PurgeModule) {
  return item.expanded.filter(k => k !== item.key).map(labelOf)
}
function nonZeroTables(item: PurgeModule) {
  return item.tables.filter(t => t.count > 0)
}

async function load(withSelected = true) {
  if (!can(['admin'])) return
  const current = ++generation
  loading.value = true
  loadError.value = ''
  try {
    const params = withSelected && selected.value.length ? { modules: selected.value.join(',') } : undefined
    const result = await read('/business/module-purge/', params)
    if (current !== generation) return
    modules.value = Array.isArray(result?.modules) ? result.modules : []
    preserved.value = Array.isArray(result?.preserved) ? result.preserved : []
    if (typeof result?.confirm_phrase === 'string' && result.confirm_phrase) confirmPhrase.value = result.confirm_phrase
    lockedThrough.value = result?.locked_through || null
    preview.value = result?.preview && typeof result.preview === 'object'
      ? {
        selected: Array.isArray(result.preview.selected) ? result.preview.selected : [],
        expanded: Array.isArray(result.preview.expanded) ? result.preview.expanded : [],
        cascaded: Array.isArray(result.preview.cascaded) ? result.preview.cascaded : [],
        total_records: Number(result.preview.total_records) || 0,
        total_documents: Number(result.preview.total_documents) || 0,
        warnings: Array.isArray(result.preview.warnings) ? result.preview.warnings : [],
      }
      : { selected: [], expanded: [], cascaded: [], total_records: 0, total_documents: 0, warnings: [] }
  } catch (e) {
    if (current === generation) loadError.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

function toggleModule(modKey: string) {
  outcome.value = null
  if (selectedSet.value.has(modKey)) selected.value = selected.value.filter(item => item !== modKey)
  else selected.value = [...selected.value, modKey]
  void load(true)
}
function selectAll() {
  outcome.value = null
  selected.value = modules.value.map(item => item.key)
  void load(true)
}
function clearSelection() {
  selected.value = []
  void load(false)
}

async function openConfirm() {
  if (!selected.value.length || loading.value) return
  await load(true)
  if (loadError.value || !expandedKeys.value.length) return
  reason.value = ''
  confirmText.value = ''
  password.value = ''
  acknowledged.value = false
  submitError.value = ''
  key = requestKey()
  dialogOpen.value = true
}

function closeConfirm() {
  if (submitting.value) return
  dialogOpen.value = false
  password.value = ''
  submitError.value = ''
}

async function submit() {
  if (!canSubmit.value) return
  submitting.value = true
  submitError.value = ''
  try {
    const result = await write('/business/module-purge/', {
      modules: selected.value,
      confirmed_modules: expandedKeys.value,
      reason: reason.value.trim(),
      confirm_text: confirmText.value.trim(),
      password: password.value,
    }, key) as PurgeOutcome
    outcome.value = result
    dialogOpen.value = false
    password.value = ''
    selected.value = []
    ElMessage.success(`已强制清空 ${result.cleared_modules.length} 个模块，共删除 ${result.total_deleted} 条记录。`)
    await load(false)
  } catch (e) {
    submitError.value = message(e)
  } finally {
    submitting.value = false
  }
}

void load(false)
</script>
<template>
  <section v-if="can(['admin'])" class="panel module-purge" aria-label="强制清空模块数据">
    <div class="module-purge-header">
      <div>
        <h2>强制清空模块数据</h2>
        <p class="muted">物理清除所选业务模块及其依赖下游模块的全部数据库记录（含软删除历史）与关联附件，用于清理测试、演练或误导入数据。</p>
      </div>
      <div class="toolbar">
        <el-button :disabled="loading || !modules.length" @click="selectAll">全选全部业务模块</el-button>
        <el-button :disabled="loading || !selected.length" @click="clearSelection">清空勾选</el-button>
        <el-button :loading="loading" @click="load(true)">刷新统计</el-button>
      </div>
    </div>

    <el-alert
      type="warning"
      :closable="false"
      show-icon
      title="高危不可逆操作：物理清空后库存、账款余额与经营报表均随之归零，原编码和图号可重新使用。不会删除：公司资料与锁账设置、员工账号与角色权限、编号规则与当前序号、问题反馈记录、系统升级任务与操作审计日志。"
    />
    <el-alert v-if="loadError" :title="loadError" type="error" :closable="false" show-icon role="alert" />

    <el-alert
      v-if="outcome"
      type="success"
      :closable="false"
      show-icon
      role="status"
      :title="`已完成强制清空：共处理 ${outcome.cleared_modules.length} 个模块（${outcome.cleared_modules.map(labelOf).join('、')}），物理删除 ${outcome.total_deleted} 条记录${outcome.deleted_documents ? `（含 ${outcome.deleted_documents} 份附件）` : ''}，已写入操作审计 #${outcome.audit_id}。`"
    />
    <p v-if="outcome" class="module-purge-outcome-link">
      <router-link to="/settings?section=audit">查看操作审计记录</router-link>
    </p>

    <div v-if="modules.length" class="module-purge-grid" role="group" aria-label="业务模块清单">
      <label
        v-for="item in modules"
        :key="item.key"
        :data-module="item.key"
        class="module-purge-card"
        :class="{
          'is-selected': selectedSet.has(item.key),
          'is-cascaded': !selectedSet.has(item.key) && expandedSet.has(item.key),
        }"
      >
        <div class="module-purge-card-top">
          <span class="module-purge-check">
            <input
              type="checkbox"
              :checked="selectedSet.has(item.key)"
              :disabled="loading || submitting"
              @change="toggleModule(item.key)"
            />
            <strong>{{ item.label }}</strong>
          </span>
          <span class="module-purge-badges">
            <span v-if="!selectedSet.has(item.key) && expandedSet.has(item.key)" class="module-purge-tag is-cascade">自动级联清空</span>
            <span class="module-purge-count" :class="{ 'is-empty': item.total === 0 }">{{ item.total }} 条</span>
          </span>
        </div>
        <p class="module-purge-desc">{{ item.description }}</p>
        <p v-if="nonZeroTables(item).length" class="module-purge-breakdown">
          {{ nonZeroTables(item).map(t => `${t.label} ${t.count}`).join(' · ') }}
        </p>
        <p v-else class="module-purge-breakdown muted">当前无业务记录</p>
        <p v-if="cascadeLabels(item).length" class="module-purge-cascade-hint">
          勾选后将联动清空：{{ cascadeLabels(item).join('、') }}
        </p>
      </label>
    </div>
    <p v-else-if="loading" role="status">正在统计各模块数据…</p>

    <div v-if="expandedModules.length" class="module-purge-preview" aria-label="待清空范围预览">
      <h3>本次清空预览</h3>
      <p>
        <strong>已勾选模块：</strong>{{ selected.map(labelOf).join('、') }}
      </p>
      <p v-if="cascadedKeys.length">
        <strong>自动级联下游模块：</strong>{{ cascadedKeys.map(labelOf).join('、') }}
      </p>
      <p>
        <strong>预计物理删除：</strong>共 <strong>{{ totalPreviewRecords }}</strong> 条记录<template v-if="totalPreviewDocuments > 0">（含 <strong>{{ totalPreviewDocuments }}</strong> 份关联附件及上传文件）</template>
      </p>
      <el-alert
        v-for="(warning, idx) in preview.warnings"
        :key="idx"
        :title="warning"
        type="warning"
        :closable="false"
        show-icon
      />
      <div class="toolbar">
        <el-button type="danger" :disabled="loading || !expandedModules.length" @click="openConfirm">
          预览并确认清空（{{ expandedModules.length }} 个模块）
        </el-button>
      </div>
    </div>

    <el-dialog
      v-model="dialogOpen"
      class="module-purge-dialog"
      :title="`高危操作确认：强制清空 ${expandedModules.length} 个模块数据`"
      width="min(680px, 94vw)"
      :close-on-click-modal="false"
      :close-on-press-escape="!submitting"
      :show-close="!submitting"
      @close="closeConfirm"
    >
      <el-alert
        type="error"
        :closable="false"
        show-icon
        :title="`此操作将永久物理删除以下 ${expandedModules.length} 个模块的全部数据（共 ${totalPreviewRecords} 条记录${totalPreviewDocuments ? `、${totalPreviewDocuments} 份附件` : ''}），执行后无法撤销。`"
      />
      <el-alert v-if="submitError" :title="submitError" type="error" :closable="false" show-icon role="alert" />
      <ul class="module-purge-confirm-list" aria-label="确认清空模块列表">
        <li v-for="item in expandedModules" :key="item.key">
          <span>
            <strong>{{ item.label }}</strong>
            <em v-if="!selectedSet.has(item.key)" class="module-purge-tag is-cascade">级联</em>
          </span>
          <span>{{ item.total }} 条<template v-if="item.documents > 0">（含附件 {{ item.documents }}）</template></span>
        </li>
      </ul>
      <el-alert
        v-for="(warning, idx) in preview.warnings"
        :key="`dlg-${idx}`"
        :title="warning"
        type="warning"
        :closable="false"
        show-icon
      />
      <p v-if="preserved.length" class="muted module-purge-preserved">保留不变：{{ preserved.join('、') }}。</p>
      <form class="module-purge-form" @submit.prevent="submit">
        <label for="module-purge-reason">清空原因</label>
        <textarea
          id="module-purge-reason"
          v-model="reason"
          maxlength="500"
          rows="3"
          :disabled="submitting"
          placeholder="说明为什么执行强制清空（将永久写入操作审计日志）"
          required
        />
        <label for="module-purge-confirm-text">请输入「{{ confirmPhrase }}」以确认</label>
        <input
          id="module-purge-confirm-text"
          v-model="confirmText"
          type="text"
          autocomplete="off"
          :disabled="submitting"
          :placeholder="`请输入 ${confirmPhrase}`"
          required
        />
        <label for="module-purge-password">当前管理员登录密码</label>
        <input
          id="module-purge-password"
          v-model="password"
          type="password"
          autocomplete="current-password"
          :disabled="submitting"
          placeholder="输入当前管理员密码验证身份"
          required
        />
        <label class="module-purge-ack">
          <input v-model="acknowledged" type="checkbox" :disabled="submitting" />
          <span>我已核对以上 {{ expandedModules.length }} 个待清空模块（含自动级联的下游模块）与记录条数，知晓物理清空不可恢复。</span>
        </label>
        <div class="module-purge-actions">
          <el-button :disabled="submitting" @click="closeConfirm">取消</el-button>
          <el-button type="danger" native-type="submit" :loading="submitting" :disabled="!canSubmit">
            确认强制清空
          </el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>
<style scoped>
.module-purge { display: flex; flex-direction: column; gap: 14px; margin-top: 16px; border-color: color-mix(in srgb, var(--risk) 25%, var(--surface-border)); }
.module-purge-header { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.module-purge-header h2 { margin: 0 0 4px; color: var(--risk); }
.module-purge-header p { margin: 0; font-size: 13px; line-height: 1.5; }
.module-purge-outcome-link { margin: 0; font-size: 13px; }
.module-purge-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 12px; }
.module-purge-card { display: flex; flex-direction: column; gap: 6px; padding: 14px; border: 1px solid var(--surface-border); border-radius: 8px; background: var(--surface); cursor: pointer; transition: border-color 0.15s, background-color 0.15s; }
.module-purge-card:hover { border-color: var(--brand-soft); }
.module-purge-card.is-selected { border-color: var(--risk); background: var(--risk-wash); }
.module-purge-card.is-cascaded { border-color: var(--warn); background: var(--warn-wash); }
.module-purge-card-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.module-purge-check { display: inline-flex; align-items: center; gap: 8px; font-size: 14px; }
.module-purge-badges { display: inline-flex; align-items: center; gap: 6px; flex-shrink: 0; }
.module-purge-count { font-size: 12px; font-weight: 600; color: var(--ink-2); font-variant-numeric: tabular-nums; }
.module-purge-count.is-empty { color: var(--ink-5); font-weight: 400; }
.module-purge-tag { display: inline-flex; align-items: center; padding: 2px 6px; border-radius: 4px; font-size: 11px; font-style: normal; font-weight: 500; white-space: nowrap; }
.module-purge-tag.is-cascade { background: var(--warn-wash); color: var(--warn); border: 1px solid color-mix(in srgb, var(--warn) 35%, transparent); }
.module-purge-desc { margin: 0; font-size: 12px; color: var(--ink-3); line-height: 1.5; }
.module-purge-breakdown { margin: 0; font-size: 12px; color: var(--ink-2); line-height: 1.5; }
.module-purge-cascade-hint { margin: 2px 0 0; font-size: 11px; color: var(--warn); line-height: 1.4; }
.module-purge-preview { display: flex; flex-direction: column; gap: 8px; padding: 14px 16px; border-radius: 8px; border: 1px solid color-mix(in srgb, var(--risk) 35%, var(--surface-border)); background: color-mix(in srgb, var(--risk-wash) 45%, white); }
.module-purge-preview h3 { margin: 0; font-size: 15px; color: var(--risk); }
.module-purge-preview p { margin: 0; font-size: 13px; line-height: 1.5; }
.module-purge-confirm-list { list-style: none; padding: 0; margin: 12px 0; border: 1px solid var(--surface-border); border-radius: 6px; overflow: hidden; }
.module-purge-confirm-list li { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 12px; border-bottom: 1px solid var(--surface-border); font-size: 13px; }
.module-purge-confirm-list li:last-child { border-bottom: 0; }
.module-purge-confirm-list li > span:first-child { display: inline-flex; align-items: center; gap: 6px; }
.module-purge-preserved { margin: 10px 0; font-size: 12px; line-height: 1.5; }
.module-purge-form { display: flex; flex-direction: column; gap: 8px; margin-top: 12px; }
.module-purge-form label { font-size: 13px; font-weight: 500; color: var(--ink-2); }
.module-purge-form textarea,
.module-purge-form input[type="text"],
.module-purge-form input[type="password"] { width: 100%; box-sizing: border-box; padding: 8px 10px; border: 1px solid var(--field-line); border-radius: var(--r-ctl); font-size: 14px; font-family: inherit; }
.module-purge-ack { display: flex; align-items: flex-start; gap: 8px; font-weight: 400 !important; margin-top: 4px; cursor: pointer; }
.module-purge-ack input { margin-top: 3px; flex-shrink: 0; }
.module-purge-actions { display: flex; justify-content: flex-end; gap: 10px; margin-top: 12px; }
.module-purge-dialog :deep(.el-alert) { margin-bottom: 10px; }
@media (max-width: 600px) {
  .module-purge-grid { grid-template-columns: 1fr; }
}
</style>
