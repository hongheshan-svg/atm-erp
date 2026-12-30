<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ArrowLeft } from '@element-plus/icons-vue'
import { download, read } from '../api'
import { actionCommand, actionNames, columns, endpoint } from '../business'
import { defaults } from '../forms'
import { flowFor } from '../flows'
import { actionGroup, actionHint, isDangerAction, primaryActions, recordGuidance } from '../row-actions'
import { message } from '../utils/request'
import { money } from '../utils/money'
import ActionDialog from '../components/ActionDialog.vue'
import AttachmentDialog from '../components/AttachmentDialog.vue'
import CommentThread from '../components/CommentThread.vue'
import FormFields from '../components/FormFields.vue'
import ApprovalFlowCard from '../components/ApprovalFlowCard.vue'
import ProcessSteps from '../components/ProcessSteps.vue'
import RequirementReader from '../components/RequirementReader.vue'
import RecordContext from '../components/RecordContext.vue'
import StatusBadge from '../components/StatusBadge.vue'
import type { Command, Row } from '../types'

// 单据页：一张单据一个页面（可收藏、可发链接），头部是状态、关键数字和下一步动作，下面按页签看明细、关联单据、处理记录和评论。
const route = useRoute()
const router = useRouter()
const resource = computed(() => String(route.path.split('/')[1]))
const id = computed(() => Number(route.params.id))
const config = computed(() => ({
  purchases: { label: '采购', model: 'purchaseorder', facts: ['supplier_name', 'project_name', 'total', 'next_delivery_date', 'payment_term', 'payment_due_date'], history: '处理记录' },
  sales: { label: '销售', model: 'salesorder', facts: ['customer_name', 'project_code', 'quote_amount', 'contract_amount', 'due_date', 'manager_name'], history: '变更记录' },
} as Record<string, { label: string; model: string; facts: string[]; history: string }>)[resource.value]!)
const row = ref<Row | null>(null)
const detail = ref<Command | null>(null)
const flow = ref<Command | null>(null)
const history = ref<Command | null>(null)
const tab = ref(String(route.query.tab || 'detail'))
const error = ref(''), loading = ref(false)
const command = ref<Command | null>(null)
const attachments = ref(false)
let generation = 0
const navigationActions: Record<string, (r: Row) => string> = {
  预览采购合同: r => `/purchases/${r.id}/contract`, 打印入库单: r => `/purchases/${r.id}/receipt-print`, 打印报价单: r => `/sales/${r.id}/quote-print`,
}
const tabActions = new Set(['查看明细', '关联单据', '处理记录', '变更记录'])
async function load() {
  const current = ++generation
  loading.value = true; error.value = ''
  try {
    const record = await read(`${endpoint(resource.value)}${id.value}/`)
    if (current !== generation) return
    row.value = record
    document.title = `${record.code} · ${config.value.label} · 项目 ERP`
    const names = actionNames(resource.value, record)
    detail.value = names.includes('查看明细') ? await actionCommand(resource.value, record, '查看明细') : null
    flow.value = null; history.value = null
    if (tab.value !== 'detail') await openTab(tab.value)
  } catch (e) { if (current === generation) error.value = message(e) }
  finally { if (current === generation) loading.value = false }
}
async function openTab(name: string) {
  tab.value = name
  void router.replace({ query: { ...route.query, tab: name === 'detail' ? undefined : name } })
  const record = row.value
  if (!record) return
  try {
    if (name === 'flow' && !flow.value) flow.value = await actionCommand(resource.value, record, '关联单据')
    if (name === 'history' && !history.value && actionNames(resource.value, record).includes(config.value.history)) history.value = await actionCommand(resource.value, record, config.value.history)
  } catch (e) { error.value = message(e) }
}
const names = computed(() => row.value ? actionNames(resource.value, row.value).filter(name => !tabActions.has(name)) : [])
const primary = computed(() => primaryActions.find(name => names.value.includes(name)))
const restNames = computed(() => names.value.filter(name => name !== primary.value))
const advanceActions = computed(() => restNames.value.filter(name => actionGroup(name) === 'advance'))
const quickAdvance = computed(() => advanceActions.value.slice(0, 2))
const overflowAdvance = computed(() => advanceActions.value.slice(2))
const materialActions = computed(() => restNames.value.filter(name => ['reference', 'warranty'].includes(actionGroup(name))))
const correctionActions = computed(() => restNames.value.filter(name => actionGroup(name) === 'correct'))
const guidance = computed(() => row.value ? recordGuidance(resource.value, row.value, actionNames(resource.value, row.value), primary.value) : null)
async function run(name: string) {
  const record = row.value
  if (!record) return
  try {
    if (navigationActions[name]) { await router.push(navigationActions[name](record)); return }
    if (name === '附件') { attachments.value = true; return }
    if (name === '下载图纸包') { await download(`/business/purchases/${record.id}/drawing-bundle/`, `${record.code || record.id}-drawings.zip`); return }
    const next = await actionCommand(resource.value, record, name)
    next.subject = record.code
    command.value = next
  } catch (e) { error.value = message(e) }
}
function saved() { flow.value = null; history.value = null; void load() }
const fact = (key: string) => {
  const record = row.value
  if (!record || record[key] == null || record[key] === '') return ''
  const column = columns[resource.value]?.find(col => col.key === key)
  if (['total', 'quote_amount', 'contract_amount'].includes(key)) return `¥${money(record[key])}`
  return column?.format ? column.format(record) : String(record[key])
}
const factLabel = (key: string) => ({ total: '含税合计', quote_amount: '报价金额', contract_amount: '合同金额', manager_name: '负责人', project_code: '项目', next_delivery_date: '下一交期' } as Record<string, string>)[key] || columns[resource.value]?.find(col => col.key === key)?.label || key
const facts = computed(() => (config.value?.facts || []).map(key => ({ key, label: factLabel(key), value: fact(key) })).filter(item => item.value && item.value !== '—'))
const processFlow = computed(() => flowFor(resource.value, row.value))
const detailData = computed(() => detail.value ? defaults(detail.value.fields, detail.value.initial || {}) : {})
const flowData = computed(() => flow.value ? defaults(flow.value.fields, flow.value.initial || {}) : {})
const historyData = computed(() => history.value ? defaults(history.value.fields, history.value.initial || {}) : {})
watch(() => [route.path], () => { if (route.params.id) void load() }, { immediate: true })
</script>

<template>
  <div class="record-page">
    <nav class="record-back"><router-link :to="`/${resource}`"><el-icon><ArrowLeft /></el-icon>返回{{ config?.label }}列表</router-link></nav>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon role="alert" />
    <div v-if="loading && !row" class="panel"><el-skeleton :rows="6" animated /></div>
    <template v-if="row">
      <header class="panel record-header">
        <div class="record-title">
          <p class="eyebrow">{{ config.label }}单</p>
          <h1>{{ row.code }}<StatusBadge :value="row.status" :text="columns[resource]?.find(c => c.key === 'status')?.format?.(row)" /></h1>
          <p class="record-name">{{ resource === 'sales' ? row.name : row.supplier_name }}</p>
        </div>
        <div class="record-actions">
          <el-button v-if="primary" type="primary" :title="actionHint(primary) || undefined" @click="run(primary)">{{ primary }}</el-button>
          <el-button
            v-for="name in quickAdvance"
            :key="name"
            :title="actionHint(name) || undefined"
            @click="run(name)"
          >{{ name }}</el-button>
          <el-dropdown v-if="overflowAdvance.length" trigger="click" @command="(name: string) => run(String(name))">
            <el-button>更多推进 ▾</el-button>
            <template #dropdown>
              <el-dropdown-menu class="rich-action-menu">
                <el-dropdown-item v-for="name in overflowAdvance" :key="name" :command="name">
                  <span class="action-item-body">
                    <span class="action-item-title">{{ name }}</span>
                    <small v-if="actionHint(name)" class="action-item-hint" aria-hidden="true">{{ actionHint(name) }}</small>
                  </span>
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
          <el-button
            v-if="materialActions.length === 1"
            plain
            :title="actionHint(materialActions[0]!) || undefined"
            @click="run(materialActions[0]!)"
          >{{ materialActions[0] }}</el-button>
          <el-dropdown v-else-if="materialActions.length > 1" trigger="click" @command="(name: string) => run(String(name))">
            <el-button plain>资料与打印 ▾</el-button>
            <template #dropdown>
              <el-dropdown-menu class="rich-action-menu">
                <el-dropdown-item v-for="name in materialActions" :key="name" :command="name">
                  <span class="action-item-body">
                    <span class="action-item-title">{{ name }}</span>
                    <small v-if="actionHint(name)" class="action-item-hint" aria-hidden="true">{{ actionHint(name) }}</small>
                  </span>
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
          <el-dropdown v-if="correctionActions.length" trigger="click" @command="(name: string) => run(String(name))">
            <el-button type="danger" plain>异常与纠错 ▾</el-button>
            <template #dropdown>
              <el-dropdown-menu class="rich-action-menu">
                <li class="action-group-label is-danger-label" role="presentation">以下为纠错或回退操作，请按说明谨慎选择</li>
                <el-dropdown-item
                  v-for="name in correctionActions"
                  :key="name"
                  :command="name"
                  :class="{ 'is-danger-action': isDangerAction(name) }"
                >
                  <span class="action-item-body">
                    <span class="action-item-title">{{ name }}</span>
                    <small v-if="actionHint(name)" class="action-item-hint" aria-hidden="true">{{ actionHint(name) }}</small>
                  </span>
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
        <div v-if="guidance" class="record-guidance" :class="`is-${guidance.tone}`" role="status">
          <strong>{{ guidance.headline }}</strong>
          <span>{{ guidance.detail }}</span>
        </div>
        <dl class="record-facts"><div v-for="item in facts" :key="item.key"><dt>{{ item.label }}</dt><dd :class="{ 'amount-text': item.value.startsWith('¥') }">{{ item.value }}</dd></div></dl>
        <ProcessSteps v-if="processFlow" class="record-flow" :flow="processFlow" />
        <ApprovalFlowCard :resource="`${config.model}:${row.id}`" :revision="row.updated_at || row.status" class="record-flow" />
      </header>
      <RequirementReader v-if="resource === 'sales'" :key="row.id" :sale="row" @saved="saved" />
      <section class="panel record-body">
        <el-tabs :model-value="tab" @tab-change="(name: string | number) => openTab(String(name))">
          <el-tab-pane label="明细" name="detail">
            <el-alert v-if="detail?.notice" :title="detail.notice.text" :type="detail.notice.type" :closable="false" show-icon />
            <FormFields v-if="detail" :model-value="detailData" :fields="detail.fields" readonly disabled />
          </el-tab-pane>
          <el-tab-pane label="关联单据" name="flow">
            <el-alert v-if="flow?.notice" :title="flow.notice.text" type="info" :closable="false" />
            <FormFields v-if="flow" :model-value="flowData" :fields="flow.fields" readonly disabled />
          </el-tab-pane>
          <el-tab-pane :label="config.history" name="history">
            <FormFields v-if="history" :model-value="historyData" :fields="history.fields" readonly disabled />
            <RecordContext :resource="resource" :record="row" @attachments="attachments = true" />
          </el-tab-pane>
          <el-tab-pane label="评论" name="comments" lazy>
            <CommentThread :resource="`${config.model}:${row.id}`" />
          </el-tab-pane>
        </el-tabs>
      </section>
    </template>
    <ActionDialog :command="command" @close="command = null" @saved="saved" @replace="command = $event" />
    <AttachmentDialog v-if="attachments && row" :owner="resource === 'sales' ? 'sale' : 'purchase'" :record="row" @close="attachments = false" />
  </div>
</template>

<style scoped>
.record-back { margin-bottom: 12px; font-size: 13px; }
.record-back a { display: inline-flex; align-items: center; gap: 4px; }
.record-header { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 12px 24px; }
.record-title h1 { display: flex; align-items: center; gap: 12px; margin: 2px 0 4px; font-size: 24px; }
.record-name { margin: 0; color: var(--ink-3); }
.record-actions { display: flex; align-items: flex-start; flex-wrap: wrap; gap: 8px; }
.record-guidance { grid-column: 1 / -1; display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 12px; padding: 10px 14px; border-radius: 8px; border: 1px solid var(--surface-border); background: var(--subtle-2); font-size: 13px; color: var(--ink-2); }
.record-guidance strong { font-size: 13px; color: var(--ink); }
.record-guidance.is-warning { border-color: #f3d19e; background: #fdf6ec; }
.record-guidance.is-warning strong { color: #b88230; }
.record-guidance.is-success { border-color: #b3e19d; background: #f0f9eb; }
.record-guidance.is-success strong { color: #529b2e; }
.record-facts { grid-column: 1 / -1; display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 12px 24px; margin: 4px 0 0; padding-top: 14px; border-top: 1px solid var(--line-2); }
.record-facts dt { font-size: 12px; color: var(--ink-5); }
.record-facts dd { margin: 4px 0 0; font-size: 15px; color: var(--ink); font-weight: 500; }
.record-flow { grid-column: 1 / -1; }
@media (max-width: 640px) { .record-header { grid-template-columns: 1fr; } .record-actions { flex-wrap: wrap; } }
</style>
