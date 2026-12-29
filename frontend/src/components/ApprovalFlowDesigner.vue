<script setup lang="ts">
import { computed, ref, watch } from 'vue'

export interface FlowRoleOption {
  code: string
  label: string
}

export interface FlowUserOption {
  id: number
  username: string
  name: string
  roles: string[]
}

export interface FlowStepConfig {
  key: string
  label: string
  mode: 'role' | 'user'
  roles: string[]
  user_ids: number[]
  min_amount: string | null
  stage?: string
}

export interface FlowConfig {
  strict_order: boolean
  auto_skip_creator: boolean
  steps: FlowStepConfig[]
}

export interface FlowMeta {
  key: string
  label: string
  summary: string
  configured: boolean
  allow_amount: boolean
  allow_skip_creator: boolean
  two_stage: string[] | null
  domain_roles: FlowRoleOption[]
  eligible_users: FlowUserOption[]
  config: FlowConfig
  default: FlowConfig
}

const props = defineProps<{
  meta: FlowMeta[]
  modelValue: Record<string, FlowConfig>
  editable: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [value: Record<string, FlowConfig>]
}>()

const activeKey = ref<string>(props.meta[0]?.key || 'purchase')

watch(
  () => props.meta,
  (list) => {
    if (list.length && !list.some((item) => item.key === activeKey.value)) {
      activeKey.value = list[0].key
    }
  },
  { immediate: true },
)

const activeMeta = computed(() => props.meta.find((m) => m.key === activeKey.value) || props.meta[0] || null)

function cloneConfig(cfg: FlowConfig): FlowConfig {
  return {
    strict_order: Boolean(cfg.strict_order),
    auto_skip_creator: Boolean(cfg.auto_skip_creator),
    steps: (cfg.steps || []).map((step, i) => ({
      key: step.key || `step_${i + 1}`,
      label: step.label || '',
      mode: step.mode === 'user' ? 'user' : 'role',
      roles: [...(step.roles || [])],
      user_ids: [...(step.user_ids || [])],
      min_amount: step.min_amount ?? null,
      stage: step.stage || 'approve',
    })),
  }
}

const activeConfig = computed<FlowConfig | null>(() => {
  const m = activeMeta.value
  if (!m) return null
  const current = props.modelValue[m.key]
  return cloneConfig(current || m.config || m.default)
})

const isCustomized = computed(() => {
  const m = activeMeta.value
  if (!m) return false
  return Boolean(props.modelValue[m.key])
})

function commitFlow(nextCfg: FlowConfig) {
  const m = activeMeta.value
  if (!m) return
  const next = { ...props.modelValue, [m.key]: cloneConfig(nextCfg) }
  emit('update:modelValue', next)
}

function resetFlow() {
  const m = activeMeta.value
  if (!m) return
  const next = { ...props.modelValue }
  delete next[m.key]
  emit('update:modelValue', next)
}

function activateCustom() {
  const m = activeMeta.value
  if (!m || !activeConfig.value) return
  commitFlow(activeConfig.value)
}

function updateStrict(val: boolean) {
  if (!activeConfig.value) return
  commitFlow({ ...activeConfig.value, strict_order: val })
}

function updateSkipCreator(val: boolean) {
  if (!activeConfig.value) return
  commitFlow({ ...activeConfig.value, auto_skip_creator: val })
}

function updateStep(index: number, patch: Partial<FlowStepConfig>) {
  if (!activeConfig.value) return
  const steps = activeConfig.value.steps.map((step, i) => (i === index ? { ...step, ...patch } : step))
  commitFlow({ ...activeConfig.value, steps })
}

function toggleRole(index: number, code: string) {
  if (!activeConfig.value) return
  const current = activeConfig.value.steps[index].roles
  const next = current.includes(code) ? current.filter((r) => r !== code) : [...current, code]
  updateStep(index, { roles: next })
}

function toggleUser(index: number, uid: number) {
  if (!activeConfig.value) return
  const current = activeConfig.value.steps[index].user_ids
  const next = current.includes(uid) ? current.filter((id) => id !== uid) : [...current, uid]
  updateStep(index, { user_ids: next })
}

function addStep() {
  const m = activeMeta.value
  if (!m || !activeConfig.value || activeConfig.value.steps.length >= 6) return
  const steps = [...activeConfig.value.steps]
  const defaultRole = m.domain_roles[0]?.code || 'general_manager'
  const newStep: FlowStepConfig = {
    key: `step_${Date.now().toString(36)}`,
    label: `第 ${steps.length + 1} 级审批`,
    mode: 'role',
    roles: [defaultRole],
    user_ids: [],
    min_amount: null,
    stage: m.two_stage ? m.two_stage[0] : 'approve',
  }
  if (m.two_stage && steps.length >= 1) {
    // 两阶段流程：新节点插在最终确认节点之前，保持终审节点在末尾。
    steps.splice(steps.length - 1, 0, newStep)
  } else {
    steps.push(newStep)
  }
  commitFlow({ ...activeConfig.value, steps })
}

function removeStep(index: number) {
  const m = activeMeta.value
  if (!m || !activeConfig.value) return
  const minCount = m.two_stage ? 2 : 1
  if (activeConfig.value.steps.length <= minCount) return
  const steps = activeConfig.value.steps.filter((_, i) => i !== index)
  commitFlow({ ...activeConfig.value, steps })
}

function moveStep(index: number, delta: -1 | 1) {
  const m = activeMeta.value
  if (!m || !activeConfig.value) return
  const target = index + delta
  const steps = [...activeConfig.value.steps]
  if (target < 0 || target >= steps.length) return
  // 两阶段流程的最后一个终审节点不可移出末尾。
  if (m.two_stage && (index === steps.length - 1 || target === steps.length - 1)) return
  const [moved] = steps.splice(index, 1)
  steps.splice(target, 0, moved)
  commitFlow({ ...activeConfig.value, steps })
}

function stepStageLabel(index: number): string {
  const m = activeMeta.value
  if (!m || !activeConfig.value || !m.two_stage) return ''
  const isLast = index === activeConfig.value.steps.length - 1
  if (m.key === 'payroll') return isLast ? '终审发放' : '复核阶段'
  return isLast ? '最终确认' : '前置复核'
}

function isFinalLockedStep(index: number): boolean {
  const m = activeMeta.value
  if (!m || !activeConfig.value || !m.two_stage) return false
  return index === activeConfig.value.steps.length - 1
}

function resolvedPeople(step: FlowStepConfig): FlowUserOption[] {
  const m = activeMeta.value
  if (!m) return []
  if (step.mode === 'user') {
    const idSet = new Set(step.user_ids)
    return m.eligible_users.filter((u) => idSet.has(u.id))
  }
  const roleLabelMap = new Map(m.domain_roles.map((r) => [r.code, r.label]))
  const selectedLabels = new Set(step.roles.map((code) => roleLabelMap.get(code)).filter(Boolean))
  return m.eligible_users.filter((u) => u.roles.some((r) => selectedLabels.has(r)))
}

function previewPeopleText(step: FlowStepConfig): string {
  const people = resolvedPeople(step)
  if (!people.length) return '暂未匹配到在职审批人'
  const shown = people.slice(0, 3).map((p) => (p.name !== p.username ? `${p.name} @${p.username}` : `@${p.username}`))
  return people.length > 3 ? `${shown.join('、')} 等 ${people.length} 人` : shown.join('、')
}
</script>

<template>
  <section class="panel flow-designer" aria-label="自定义审批流程">
    <div class="flow-designer-head">
      <div>
        <h2>自定义审批流程</h2>
        <p class="settings-lead">
          按单据类型自定义多级审批节点、审批岗位或指定人员及金额触发线；保存后对新提交单据生效，在途单据按原快照走完。纯系统管理员不可设为业务审批人。
        </p>
      </div>
    </div>

    <div class="flow-tabs" role="tablist" aria-label="业务审批流分类">
      <button
        v-for="item in meta"
        :key="item.key"
        type="button"
        role="tab"
        class="flow-tab"
        :class="{ 'is-active': item.key === activeKey, 'is-custom': Boolean(modelValue[item.key]) }"
        :aria-selected="item.key === activeKey"
        @click="activeKey = item.key"
      >
        <span class="flow-tab-label">{{ item.label }}</span>
        <span class="flow-tab-badge">{{ modelValue[item.key] ? '已自定义' : '系统默认' }}</span>
      </button>
    </div>

    <div v-if="activeMeta && activeConfig" class="flow-editor">
      <div class="flow-editor-bar">
        <div>
          <h3 class="flow-editor-title">{{ activeMeta.label }}</h3>
          <p class="muted flow-editor-summary">{{ activeMeta.summary }}</p>
        </div>
        <div class="flow-editor-actions">
          <el-button v-if="editable && !isCustomized" size="small" type="primary" plain @click="activateCustom">
            启用自定义流程
          </el-button>
          <el-button v-if="editable && isCustomized" size="small" @click="resetFlow">恢复系统默认</el-button>
        </div>
      </div>

      <div class="flow-toggles">
        <label class="flow-toggle-item">
          <input
            type="checkbox"
            class="switch"
            role="switch"
            :checked="activeConfig.strict_order"
            :disabled="!editable"
            :aria-label="`${activeMeta.label}严格逐级审批`"
            @change="updateStrict(($event.target as HTMLInputElement).checked)"
          />
          <span>
            <strong>严格逐级审批（推荐）</strong>
            <small>上级不可跳过前序节点直接批准，企业微信卡片仅推给当前待办节点</small>
          </span>
        </label>
        <label v-if="activeMeta.allow_skip_creator" class="flow-toggle-item">
          <input
            type="checkbox"
            class="switch"
            role="switch"
            :checked="activeConfig.auto_skip_creator"
            :disabled="!editable"
            :aria-label="`${activeMeta.label}发起人自动过首节点`"
            @change="updateSkipCreator(($event.target as HTMLInputElement).checked)"
          />
          <span>
            <strong>发起人具备首节点权限时自动通过</strong>
            <small>例如采购经理本人发起对账或登记物流费时，免再自审一次复核节点</small>
          </span>
        </label>
      </div>

      <div class="flow-preview" aria-label="流程预览">
        <span class="flow-preview-node is-edge">发起提交</span>
        <template v-for="(step, idx) in activeConfig.steps" :key="step.key || idx">
          <span class="flow-preview-arrow" aria-hidden="true">→</span>
          <div class="flow-preview-node">
            <div class="flow-preview-title">
              <span>{{ idx + 1 }}. {{ step.label || '未命名节点' }}</span>
              <span v-if="step.min_amount" class="flow-preview-amt">&gt; ¥{{ step.min_amount }}</span>
            </div>
            <div class="flow-preview-who">{{ previewPeopleText(step) }}</div>
          </div>
        </template>
        <span class="flow-preview-arrow" aria-hidden="true">→</span>
        <span class="flow-preview-node is-edge">完成</span>
      </div>

      <div class="flow-step-list">
        <div v-for="(step, idx) in activeConfig.steps" :key="step.key || idx" class="flow-step-card">
          <div class="flow-step-head">
            <div class="flow-step-num">
              <span class="flow-step-index">第 {{ idx + 1 }} 级</span>
              <span v-if="stepStageLabel(idx)" class="flow-stage-tag">{{ stepStageLabel(idx) }}</span>
            </div>
            <div v-if="editable" class="flow-step-ops">
              <button
                type="button"
                class="flow-icon-btn"
                title="上移"
                :disabled="idx === 0 || isFinalLockedStep(idx)"
                @click="moveStep(idx, -1)"
              >
                ↑
              </button>
              <button
                type="button"
                class="flow-icon-btn"
                title="下移"
                :disabled="idx === activeConfig.steps.length - 1 || isFinalLockedStep(idx) || isFinalLockedStep(idx + 1)"
                @click="moveStep(idx, 1)"
              >
                ↓
              </button>
              <button
                type="button"
                class="flow-icon-btn is-danger"
                title="删除节点"
                :disabled="activeConfig.steps.length <= (activeMeta.two_stage ? 2 : 1) || isFinalLockedStep(idx)"
                @click="removeStep(idx)"
              >
                删除
              </button>
            </div>
          </div>

          <div class="flow-step-grid">
            <div class="flow-field">
              <label>节点名称</label>
              <input
                type="text"
                maxlength="30"
                class="flow-input"
                :value="step.label"
                :disabled="!editable"
                placeholder="如：采购经理审批"
                @input="updateStep(idx, { label: ($event.target as HTMLInputElement).value })"
              />
            </div>

            <div class="flow-field">
              <label>审批方式</label>
              <div class="flow-mode-group">
                <button
                  type="button"
                  class="flow-mode-btn"
                  :class="{ 'is-active': step.mode === 'role' }"
                  :disabled="!editable"
                  @click="updateStep(idx, { mode: 'role', roles: step.roles.length ? step.roles : [activeMeta.domain_roles[0]?.code || 'general_manager'] })"
                >
                  按岗位
                </button>
                <button
                  type="button"
                  class="flow-mode-btn"
                  :class="{ 'is-active': step.mode === 'user' }"
                  :disabled="!editable"
                  @click="updateStep(idx, { mode: 'user' })"
                >
                  指定人员
                </button>
              </div>
            </div>

            <div v-if="activeMeta.allow_amount" class="flow-field">
              <label>触发金额（元）</label>
              <input
                type="text"
                inputmode="decimal"
                class="flow-input flow-input-amt"
                :value="step.min_amount ?? ''"
                :disabled="!editable || isFinalLockedStep(idx)"
                :placeholder="isFinalLockedStep(idx) ? '必经终审' : '留空=全量必审'"
                @input="
                  updateStep(idx, {
                    min_amount: ($event.target as HTMLInputElement).value.trim() || null,
                  })
                "
              />
            </div>
          </div>

          <div v-if="step.mode === 'role'" class="flow-picker">
            <span class="flow-picker-label">审批岗位：</span>
            <label v-for="r in activeMeta.domain_roles" :key="r.code" class="flow-chip">
              <input
                type="checkbox"
                :checked="step.roles.includes(r.code)"
                :disabled="!editable"
                @change="toggleRole(idx, r.code)"
              />
              <span>{{ r.label }}</span>
            </label>
          </div>

          <div v-else class="flow-picker">
            <span class="flow-picker-label">指定审批人：</span>
            <label v-for="u in activeMeta.eligible_users" :key="u.id" class="flow-chip">
              <input
                type="checkbox"
                :checked="step.user_ids.includes(u.id)"
                :disabled="!editable"
                @change="toggleUser(idx, u.id)"
              />
              <span>{{ u.name }} <small>@{{ u.username }}</small></span>
            </label>
            <span v-if="!activeMeta.eligible_users.length" class="muted">暂无符合条件的在职人员</span>
          </div>

          <div class="flow-step-resolved">
            当前匹配人员：<strong>{{ previewPeopleText(step) }}</strong>
          </div>
        </div>
      </div>

      <div v-if="editable" class="flow-add-bar">
        <el-button size="small" :disabled="activeConfig.steps.length >= 6" @click="addStep">
          + 添加审批节点
        </el-button>
        <span class="muted">最多支持 6 级审批；至少保留 1 个全量必审（触发金额留空）的基础节点。</span>
      </div>
    </div>
  </section>
</template>

<style scoped>
.flow-designer {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.flow-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.flow-tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 7px 12px;
  border: 1px solid var(--border, #dcdfe6);
  border-radius: 8px;
  background: var(--surface, #fff);
  color: var(--ink-1, #1f2937);
  font-size: 13px;
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}
.flow-tab:hover {
  border-color: var(--brand, #2563eb);
}
.flow-tab.is-active {
  border-color: var(--brand, #2563eb);
  background: var(--brand-wash-2, #eff6ff);
  font-weight: 600;
}
.flow-tab-badge {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--surface-2, #f3f4f6);
  color: var(--ink-4, #6b7280);
  font-weight: 500;
}
.flow-tab.is-custom .flow-tab-badge {
  background: #dbeafe;
  color: #1d4ed8;
}
.flow-editor {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding-top: 8px;
  border-top: 1px solid var(--border, #e5e7eb);
}
.flow-editor-bar {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  flex-wrap: wrap;
}
.flow-editor-title {
  margin: 0;
  font-size: 15px;
}
.flow-editor-summary {
  margin: 4px 0 0;
  font-size: 13px;
}
.flow-editor-actions {
  display: flex;
  gap: 8px;
}
.flow-toggles {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--surface-2, #f8fafc);
}
.flow-toggle-item {
  display: inline-flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 13px;
  cursor: pointer;
}
.flow-toggle-item span {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.flow-toggle-item small {
  color: var(--ink-4, #6b7280);
  font-size: 12px;
}
.flow-preview {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  border: 1px dashed var(--border, #cbd5e1);
  border-radius: 8px;
  background: #fff;
}
.flow-preview-node {
  padding: 6px 10px;
  border: 1px solid #bfdbfe;
  border-radius: 8px;
  background: #eff6ff;
  font-size: 12px;
}
.flow-preview-node.is-edge {
  border-color: var(--border, #d1d5db);
  background: var(--surface-2, #f3f4f6);
  color: var(--ink-3, #4b5563);
  font-weight: 500;
}
.flow-preview-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-weight: 600;
  color: #1e3a8a;
}
.flow-preview-amt {
  font-size: 11px;
  padding: 0 5px;
  border-radius: 4px;
  background: #fef3c7;
  color: #92400e;
}
.flow-preview-who {
  margin-top: 2px;
  color: var(--ink-3, #4b5563);
  font-size: 11px;
}
.flow-preview-arrow {
  color: var(--ink-4, #9ca3af);
  font-weight: 600;
}
.flow-step-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.flow-step-card {
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 8px;
  padding: 12px;
  background: var(--surface, #fff);
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.flow-step-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.flow-step-num {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
.flow-step-index {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-1, #1f2937);
}
.flow-stage-tag {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  background: #e0f2fe;
  color: #0369a1;
}
.flow-step-ops {
  display: inline-flex;
  gap: 6px;
}
.flow-icon-btn {
  padding: 3px 8px;
  border: 1px solid var(--border, #d1d5db);
  border-radius: 6px;
  background: #fff;
  color: var(--ink-2, #374151);
  font-size: 12px;
  cursor: pointer;
}
.flow-icon-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.flow-icon-btn.is-danger:not(:disabled) {
  color: #b91c1c;
  border-color: #fecaca;
}
.flow-step-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  align-items: flex-end;
}
.flow-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.flow-field label {
  font-size: 12px;
  color: var(--ink-4, #6b7280);
}
.flow-input {
  width: 200px;
  padding: 6px 10px;
  border: 1px solid var(--border, #d1d5db);
  border-radius: 6px;
  font-size: 13px;
  background: #fff;
}
.flow-input-amt {
  width: 150px;
}
.flow-mode-group {
  display: inline-flex;
  border: 1px solid var(--border, #d1d5db);
  border-radius: 6px;
  overflow: hidden;
}
.flow-mode-btn {
  padding: 6px 12px;
  border: 0;
  background: #fff;
  color: var(--ink-2, #374151);
  font-size: 13px;
  cursor: pointer;
}
.flow-mode-btn.is-active {
  background: var(--brand, #2563eb);
  color: #fff;
  font-weight: 500;
}
.flow-picker {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.flow-picker-label {
  font-size: 12px;
  color: var(--ink-4, #6b7280);
}
.flow-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border: 1px solid var(--border, #d1d5db);
  border-radius: 999px;
  background: var(--surface-2, #f9fafb);
  font-size: 12px;
  cursor: pointer;
}
.flow-chip small {
  color: var(--ink-4, #6b7280);
}
.flow-step-resolved {
  font-size: 12px;
  color: var(--ink-3, #4b5563);
}
.flow-add-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 12px;
}
</style>
