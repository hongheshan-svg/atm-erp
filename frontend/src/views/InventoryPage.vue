<script setup lang="ts">
import ModulePage from '../components/ModulePage.vue'
import ResourcePanel from '../components/ResourcePanel.vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import ActionDialog from '../components/ActionDialog.vue'
import StaleStockPanel from '../components/StaleStockPanel.vue'
import LowStockPanel from '../components/LowStockPanel.vue'
import OutsourcePanel from '../components/OutsourcePanel.vue'
import StocktakePanel from '../components/StocktakePanel.vue'
import StockSummaryPanel from '../components/StockSummaryPanel.vue'
import DeliveryNoteReader from '../components/DeliveryNoteReader.vue'
import WarehouseScanPanel from '../components/WarehouseScanPanel.vue'
import { useRoute, useRouter } from 'vue-router'
import DeliveryNotesPanel from '../components/DeliveryNotesPanel.vue'
import { BUYER_ROLES, can, deliveryNoteUser, purchaseReader } from '../session'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { batchReturnCommand, bomIssueCommand, slipRoute } from '../modules/inventory'
import { message } from '../utils/request'
import type { Command, Row } from '../types'
const route = useRoute()
const router = useRouter()
const tabs = computed(() => [
  { key: 'stocks', label: '现有库存' },
  { key: 'scan', label: '扫码作业台' },
  { key: 'stale', label: '呆滞料复用' },
  { key: 'low-stock', label: '低库存补货' },
  { key: 'outsource', label: '委外收发' },
  { key: 'stocktake', label: '调拨与盘点' },
  ...(purchaseReader() ? [{ key: 'moves', label: '库存流水' }, { key: 'slips', label: '领料单' }] : []),
  ...(can(['admin', 'warehouse']) ? [{ key: 'receipts', label: '采购收货' }] : []),
  ...(deliveryNoteUser() ? [{ key: 'delivery-notes', label: '客户送货单' }] : []),
  // 收发存汇总与后端同口径：仓管、采购、财务和经理可看，金额按库存成本权限显示。
  ...(can(['admin', 'warehouse', 'finance', ...BUYER_ROLES, 'purchase_manager', 'general_manager', 'manager']) ? [{ key: 'summary', label: '收发存汇总' }] : []),
])
const batchReturnCmd = ref<Command | null>(null)
async function openBatchReturn(projectId?: number) {
  issueError.value = ''
  try { batchReturnCmd.value = await batchReturnCommand(projectId) }
  catch (e) { issueError.value = message(e) }
}
const returning = computed(() => route.query.intent === 'return')
const receiptStatus = computed(() => route.query.receipt === 'partial' ? 'partial' : 'approved')
const projectQuery = computed(() => route.query.project || 'all')
// BOM 页「按 BOM 领料」跳到 /inventory?project=<id>&issue=bom：直接打开该项目的批量领料。
const bomIssue = computed(() => route.query.issue === 'bom' && can(['admin', 'warehouse']))
const issueProject = computed(() => {
  const id = Number(route.query.project)
  return Number.isSafeInteger(id) && id > 0 ? id : undefined
})
const issueCommand = ref<Command | null>(null)
const issueError = ref('')
let issueGeneration = 0
async function openBomIssue() {
  const current = ++issueGeneration
  issueCommand.value = null; issueError.value = ''
  if (!bomIssue.value) return
  try {
    const next = await bomIssueCommand(issueProject.value)
    if (current === issueGeneration) issueCommand.value = next
  } catch (e) { if (current === issueGeneration) issueError.value = message(e) }
}
watch([bomIssue, issueProject], openBomIssue, { immediate: true })
onBeforeUnmount(() => { issueGeneration++ })
// 按 BOM 领料成功后提示本次领料单号，直达查看 / 打印。
const issuedSlip = ref<{ id: number; code: string } | null>(null)
function bomIssued(result: Row, refresh: () => void) {
  issuedSlip.value = result?.slip ? { id: Number(result.slip), code: String(result.slip_code || '') } : null
  refresh()
}
function closeBomIssue() {
  issueGeneration++
  issueCommand.value = null
  const { issue: _issue, ...query } = route.query
  void router.replace({ query })
}
</script>
<template>
  <ModulePage :key="String(projectQuery)" title="库存" :project-filter="['moves', 'receipts', 'slips'].includes(String(route.query.section)) || bomIssue" v-slot="{ revision, projectId, refresh }">
    <nav v-if="can(['admin', 'warehouse'])" class="panel daily-actions" aria-label="日常库存操作">
      <router-link :to="{ path: '/inventory', query: { section: 'stocks', intent: 'issue', project: projectId || 'all' } }">项目领料</router-link>
      <router-link :to="{ path: '/inventory', query: { section: 'moves', intent: 'return', project: projectId || 'all' } }">项目退料</router-link>
      <router-link :to="{ path: '/inventory', query: { section: 'stocks', issue: 'bom', project: projectId || 'all' } }">按 BOM 领料</router-link>
      <router-link :to="{ path: '/inventory', query: { section: 'scan', project: projectId || 'all' } }">扫码作业台</router-link>
    </nav>
    <el-alert v-if="issueError" :title="`按 BOM 领料读取失败：${issueError}`" type="error" :closable="false" show-icon role="alert" />
    <section v-if="issuedSlip" class="saved-result" role="status"><strong>按 BOM 领料成功 · 领料单 {{ issuedSlip.code }}</strong><span>可查看并打印领料单，交领料人签字。</span><router-link class="el-button el-button--primary" :to="slipRoute(issuedSlip.id)">查看 / 打印领料单</router-link><el-button text aria-label="关闭结果提示" @click="issuedSlip = null">关闭提示</el-button></section>
    <ActionDialog :command="issueCommand" @close="closeBomIssue" @saved="bomIssued($event, refresh)" />
    <ActionDialog :command="batchReturnCmd" @close="batchReturnCmd = null" @saved="batchReturnCmd = null; refresh()" />
    <ModuleTabs :tabs="tabs" storage-key="inventory"><template #stocks><p class="muted tab-hint"><span class="full-hint">点该行“领料”出库；多种物料勾选后点“批量领料”，生成一张领料单（可翻页继续勾选）。整个项目按 BOM 领料请用上方“按 BOM 领料”。库存为全公司共享。</span><span class="short-hint">点该行“领料”；多种物料勾选后点“批量领料”。</span></p><ResourcePanel
      resource="stocks"
      title="现有库存"
      :allow-create="false"
      :revision="revision"
      @changed="refresh" /><p v-if="can(['admin'])" class="muted">安装时的期初入库请到 <router-link to="/settings?section=initialization">管理员初始化</router-link>。</p></template><template #scan><WarehouseScanPanel :revision="revision" :project-id="projectId" @changed="refresh" /></template><template #stale><StaleStockPanel :revision="revision" /></template><template #low-stock><LowStockPanel :revision="revision" @changed="refresh" /></template><template #outsource><OutsourcePanel :revision="revision" @changed="refresh" /></template><template #stocktake><StocktakePanel :revision="revision" @changed="refresh" /></template><template #delivery-notes><DeliveryNotesPanel module="inventory" :revision="revision" /></template><template #summary><StockSummaryPanel :revision="revision" /></template><template #moves>
      <div v-if="can(['admin', 'warehouse'])" class="toolbar" style="margin-bottom: 10px">
        <el-button type="primary" plain @click="openBatchReturn(projectId)">项目批量退料</el-button>
      </div>
      <p v-if="returning" class="muted">选择原领料流水，点“退料”核对本次退回数量。无记录时先核对项目筛选，或联系仓管确认原领料记录。<router-link :to="{ path: '/inventory', query: { section: 'moves', project: projectId || 'all' } }">查看全部库存流水</router-link></p>
      <ResourcePanel
      :key="returning ? 'returns' : 'moves'"
      :class="{ 'daily-filtered-list': returning }"
      resource="moves"
      :title="returning ? '原领料流水' : '库存流水'"
      :params="{ project: projectId, ...(returning ? { kind: 'issue' } : {}) }"
      :revision="revision"
      @changed="refresh"
    /></template><template #slips>
      <p class="muted tab-hint"><span class="full-hint">每次领料都生成一张领料单。点单号查看并打印，交领料人签字。</span><span class="short-hint">按单号或物料查找，点单号查看并打印。</span></p>
      <ResourcePanel resource="issue-slips" title="领料单" :params="{ project: projectId }" :project-id="projectId" :allow-create="false" :revision="revision" @changed="refresh" />
    </template><template #receipts>
      <p class="muted tab-hint"><span class="full-hint">点采购单的“收货”核对本次数量，支持部分到货；有质量问题或待检的到货填在“不合格隔离数量”，之后用“隔离品合格入库”或“隔离品退回供应商”处理。</span><span class="short-hint">点“收货”核对本次数量，支持部分到货。</span></p>
      <DeliveryNoteReader v-if="can(['admin', 'warehouse'])" @changed="refresh" />
      <nav class="receipt-states" aria-label="收货进度"><router-link :to="{ path: '/inventory', query: { section: 'receipts', project: projectId || 'all' } }" :aria-current="receiptStatus === 'approved' ? 'page' : undefined">待收货采购</router-link><router-link :to="{ path: '/inventory', query: { section: 'receipts', receipt: 'partial', project: projectId || 'all' } }" :aria-current="receiptStatus === 'partial' ? 'page' : undefined">部分收货采购</router-link></nav>
      <ResourcePanel v-if="can(['admin', 'warehouse'])" :key="receiptStatus" class="daily-filtered-list" resource="purchases" :title="receiptStatus === 'partial' ? '部分收货采购' : '待收货采购'" :params="{ project: projectId, status: receiptStatus }" :project-id="projectId" :allow-create="false" :empty-hint="receiptStatus === 'partial' ? '没有部分收货的采购单。' : '没有待收货的采购单；采购批准后会出现在这里。'" :revision="revision" @changed="refresh" />
    </template></ModuleTabs></ModulePage>
</template>
<style scoped>
/* 日常入口与工作台同一种按钮样式；收货进度与列表的状态筛选同一种灰底分段样式，不再是第四种「链接页签」。 */
.daily-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 12px 20px; }
.daily-actions a { display: inline-flex; align-items: center; min-height: 34px; padding: 0 14px; border: 1px solid var(--brand-line); border-radius: var(--r-ctl); background: var(--brand-wash-2); color: var(--brand-ink); font-size: 14px; font-weight: 500; }
.daily-actions a:hover { background: var(--brand-wash); border-color: var(--brand-soft); }
.receipt-states { display: inline-flex; flex-wrap: wrap; gap: 4px; padding: 3px; margin-bottom: 16px; background: var(--line-2); border-radius: var(--r-field); }
.receipt-states a { padding: 5px 12px; border-radius: var(--r-ctl); color: var(--ink-3); font-size: 13px; white-space: nowrap; }
.receipt-states [aria-current="page"] { color: var(--brand-ink); background: #fff; font-weight: 600; box-shadow: var(--shadow-card); }
.short-hint { display: none; }
/* 手机：快捷入口与工作台一致改 2×2 网格（触控 ≥40px）；页签说明缩成一行短句，收货进度链接压缩间距。 */
@media (max-width: 600px) {
  .daily-actions { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; padding: 8px 12px; }
  .daily-actions a { justify-content: center; min-height: 40px; }
  .tab-hint { margin: 0 0 6px; font-size: 13px; }
  .tab-hint .full-hint { display: none; }
  .tab-hint .short-hint { display: inline; }
  .receipt-states { margin-bottom: 8px; }
  .receipt-states a { display: inline-flex; align-items: center; min-height: 36px; }
}
.daily-filtered-list :deep(.resource-status-tabs) { display: none; }
</style>
