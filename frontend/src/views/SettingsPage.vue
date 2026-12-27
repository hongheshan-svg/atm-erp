<script setup lang="ts">
import { computed, getCurrentInstance, provide, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { BUYER_ROLES, user, can, logout } from '../session'
import type { Command } from '../types'
import ResourcePanel from '../components/ResourcePanel.vue'
import TransferTools from '../components/TransferTools.vue'
import ActionDialog from '../components/ActionDialog.vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import CodingRules from '../components/CodingRules.vue'
import DataChecks from '../components/DataChecks.vue'
import ModulePurgePanel from '../components/ModulePurgePanel.vue'
import MailSettingsPanel from '../components/MailSettingsPanel.vue'
import WeComSettingsPanel from '../components/WeComSettingsPanel.vue'
import WeComBotPanel from '../components/WeComBotPanel.vue'
import AgentSettings from '../components/AgentSettings.vue'
import AssistantSkills from '../components/AssistantSkills.vue'
import AutoRules from '../components/AutoRules.vue'
import ProcurementRulesPanel from '../components/ProcurementRulesPanel.vue'
import AISettingsPanel from '../components/AISettingsPanel.vue'
import CompanyLogoPanel from '../components/CompanyLogoPanel.vue'
import BackupStatusPanel from '../components/BackupStatusPanel.vue'
import BackupPanel from '../components/BackupPanel.vue'
import { download } from '../api'
import { createCommand } from '../business'
import { message } from '../utils/request'

type AiSubSection = 'models' | 'agents' | 'skills'
const AI_SUB_TABS: { key: AiSubSection; label: string; hint: string }[] = [
  { key: 'models', label: '模型与识别', hint: '服务商、密钥、单据识别模型与月度额度' },
  { key: 'agents', label: '岗位助手与自动规则', hint: '各岗位定时巡查与满足条件自动办理规则' },
  { key: 'skills', label: '助手技能', hint: '对话查数与协同技能配置' },
]

const hasRouter = Boolean(getCurrentInstance()?.appContext.config.globalProperties.$router)
const route = hasRouter ? useRoute() : null
const router = hasRouter ? useRouter() : null
const aiSection = ref<AiSubSection>('models')
const redirectingLegacyAi = computed(() => {
  const sec = String(route?.query.section || '')
  return sec === 'agents' || sec === 'skills'
})

if (route && router) {
  watch(
    () => [route.query.section, route.query.sub],
    ([section, sub]) => {
      if (section === 'agents' || section === 'skills') {
        aiSection.value = section
        void router.replace({ query: { ...route.query, section: 'ai', sub: section } })
        return
      }
      if (section === 'ai') {
        aiSection.value = sub === 'agents' || sub === 'skills' ? sub : 'models'
      }
    },
    { immediate: true },
  )
}

function chooseAiSection(key: AiSubSection) {
  aiSection.value = key
  if (route && router) {
    const query = { ...route.query, section: 'ai', ...(key === 'models' ? {} : { sub: key }) }
    if (key === 'models') delete query.sub
    void router.replace({ query })
  }
}

const tabs = computed(() => [
  ...(can(['admin']) ? [
    { key: 'users', label: '用户管理' }, { key: 'company', label: '公司资料' },
    { key: 'ai', label: 'AI 与助手' }, { key: 'codes', label: '编号规则' }, { key: 'audit', label: '操作审计' },
    { key: 'initialization', label: '管理员初始化' }, { key: 'data-checks', label: '历史数据核查' },
    { key: 'backup', label: '数据备份' },
  ] : []),
  // 与后端可查看的岗位一致；管理员和总经理能改，其他人只看。
  ...(can(['admin', 'general_manager', 'finance', 'manager', ...BUYER_ROLES, 'purchase_manager']) ? [{ key: 'rules', label: '审批与管控' }] : []),
  { key: 'account', label: '我的账户' },
])
const command = ref<Command | null>(null)
const error = ref('')
const openingBusy = ref(false)
const savedOpening = ref(false)
const auditExporting = ref(false)
async function exportAudit(fmt: 'xlsx' | 'csv') {
  if (auditExporting.value) return
  auditExporting.value = true
  error.value = ''
  try { await download('/core/audit/export/', `audit-logs.${fmt}`, { file_format: fmt }) }
  catch (e) { error.value = message(e) }
  finally { auditExporting.value = false }
}
async function opening() {
  if (!can(['admin']) || openingBusy.value) return
  openingBusy.value = true; error.value = ''; savedOpening.value = false
  try { command.value = await createCommand('stocks') }
  catch (e) { error.value = message(e) }
  finally { openingBusy.value = false }
}
function saved() {
  if (command.value?.path === '/auth/password/') logout()
  else savedOpening.value = true
}
const toolbarTarget = ref<HTMLElement | null>(null)
provide('moduleToolbar', toolbarTarget)
function password() {
  command.value = {
    title: '修改密码',
    path: '/auth/password/',
    fields: [
      { key: 'old_password', label: '原密码', type: 'password' },
      {
        key: 'new_password',
        label: '新密码',
        type: 'password',
        hint: '至少 12 位；修改后需重新登录。',
      },
    ],
  }
}
</script>
<template>
  <header class="page-heading"><div><h1>设置</h1><p class="muted">公司资料与人员配置，分模块维护。</p></div><div class="settings-actions"><router-link v-if="can(['admin'])" to="/setup">启用指南</router-link><div ref="toolbarTarget" class="module-toolbar-target" /></div></header>
  <ModuleTabs v-if="!redirectingLegacyAi" :tabs="tabs" storage-key="settings">
    <template #account><section class="panel">
    <h2>我的账户</h2>
    <p>{{ user?.username }} · {{ user?.display_name }}</p>
    <el-button @click="password">修改密码</el-button>
    <p><router-link to="/workbench?guide=show">再次查看岗位首任务指引</router-link></p>
    </section></template>
    <template #users><ResourcePanel v-if="can(['admin'])" resource="users" title="用户管理" /></template>
    <template #company><ResourcePanel v-if="can(['admin'])" resource="company" title="公司资料" /><CompanyLogoPanel v-if="can(['admin'])" /><WeComSettingsPanel v-if="can(['admin'])" /><WeComBotPanel v-if="can(['admin'])" /><MailSettingsPanel v-if="can(['admin'])" /></template>
    <template #rules><ProcurementRulesPanel /></template>
    <template #ai>
      <div v-if="can(['admin'])" class="settings-page ai-settings-hub" aria-label="AI 与助手">
        <div class="ai-subtabs" role="tablist" aria-label="AI 与助手分类">
          <button
            v-for="item in AI_SUB_TABS"
            :key="item.key"
            type="button"
            role="tab"
            class="ai-subtab"
            :class="{ 'is-active': aiSection === item.key }"
            :aria-selected="aiSection === item.key"
            @click="chooseAiSection(item.key)"
          >
            <span class="ai-subtab-title">{{ item.label }}</span>
            <span class="ai-subtab-hint">{{ item.hint }}</span>
          </button>
        </div>
        <AISettingsPanel v-if="aiSection === 'models'" />
        <template v-else-if="aiSection === 'agents'">
          <AgentSettings />
          <AutoRules />
        </template>
        <AssistantSkills v-else />
      </div>
    </template>
    <template #codes><CodingRules v-if="can(['admin'])" /><ResourcePanel v-if="can(['admin'])" resource="codes" title="编号规则" /></template>
    <template #audit>
      <div v-if="can(['admin'])" class="toolbar" style="margin-bottom: 10px">
        <el-button :loading="auditExporting" @click="exportAudit('xlsx')">导出审计日志 Excel</el-button>
        <el-button :loading="auditExporting" @click="exportAudit('csv')">导出 CSV</el-button>
      </div>
      <ResourcePanel v-if="can(['admin'])" resource="audit" title="操作审计" />
    </template>
    <template #data-checks><DataChecks v-if="can(['admin'])" /></template>
    <template #initialization><section v-if="can(['admin'])" class="panel" aria-label="管理员初始化"><h2>期初库存</h2><p>首次启用时，按盘点结果登记已有物料、库位、数量与单位成本。日常采购到货请使用库存页的“采购收货”。</p><el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" /><div class="toolbar"><el-button type="primary" :loading="openingBusy" @click="opening">期初入库</el-button><TransferTools resource="stocks" path="/business/stocks/" @changed="savedOpening = true" /></div><p v-if="savedOpening" role="status">期初库存已登记。<router-link to="/inventory?section=stocks">查看现有库存</router-link> · <router-link to="/inventory?section=moves&project=all">查看入库流水</router-link></p></section><ModulePurgePanel v-if="can(['admin'])" /></template>
    <template #backup><BackupPanel v-if="can(['admin'])" /><BackupStatusPanel v-if="can(['admin'])" /></template>
  </ModuleTabs>
  <ActionDialog :command="command" @close="command = null" @saved="saved" />
</template>
<style scoped>
.ai-subtabs {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 16px;
}
.ai-subtab {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  padding: 12px 14px;
  border: 1px solid var(--border, #dcdfe6);
  border-radius: 10px;
  background: var(--surface, #fff);
  color: var(--ink-1, #1f2937);
  text-align: left;
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}
.ai-subtab:hover {
  border-color: var(--brand, #2563eb);
}
.ai-subtab.is-active {
  border-color: var(--brand, #2563eb);
  background: var(--brand-wash-2, #eff6ff);
}
.ai-subtab-title {
  font-size: 14px;
  font-weight: 600;
}
.ai-subtab-hint {
  font-size: 12px;
  color: var(--ink-4, #6b7280);
  line-height: 1.4;
}
@media (max-width: 720px) {
  .ai-subtabs {
    grid-template-columns: 1fr;
  }
}
</style>
