<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute } from 'vue-router'
import { BUYER_ROLES, can } from '../session'
import { read } from '../api'
import { message } from '../utils/request'
import type { Command, Row } from '../types'
import ActionDialog from '../components/ActionDialog.vue'
import ModulePage from '../components/ModulePage.vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import ResourcePanel from '../components/ResourcePanel.vue'
import SupplierMonthly from '../components/SupplierMonthly.vue'
import InquiryPanel from '../components/InquiryPanel.vue'
import SupplierScorePanel from '../components/SupplierScorePanel.vue'
import PriceAgreementPanel from '../components/PriceAgreementPanel.vue'
import AuxiliaryPanel from '../components/AuxiliaryPanel.vue'
import LogisticsExpensePanel from '../components/LogisticsExpensePanel.vue'
import PurchaseExpeditePanel from '../components/PurchaseExpeditePanel.vue'
import ConsolidatedPurchasePanel from '../components/ConsolidatedPurchasePanel.vue'

const route = useRoute()
const review = ref<Command | null>(null)
const loading = ref(false)
const feedback = ref('')
async function reviewHistory() {
  loading.value = true
  feedback.value = ''
  try {
    const { rows }: { rows: Row[] } = await read('/business/purchases/original-po/')
    if (!rows.length) {
      feedback.value = '未发现同供应商、不同项目且能对应原号的历史后缀单。'
      return
    }
    review.value = {
      title: '核对历史跨项目 PO', path: '/business/purchases/original-po/', submitLabel: '确认关联原 PO',
      notice: { type: 'warning', text: '请逐张核对供应商原始订单。仅勾选为分项目录入而加后缀的单据，每项目一张。关联后保留内部编号、库存与已收付记录。' },
      fields: [
        { key: 'ids', label: '待核对的分单 → 原 PO（一次最多 200 张）', type: 'multi', searchableMulti: true, placeholder: '搜索采购单号、项目或供应商',
          options: rows.map(row => ({ value: row.id, label: `${row.code}（${row.project}） → ${row.original_po}（${row.root_project}） · ${row.supplier_name}` })) },
        { key: 'reason', label: '核对依据', type: 'textarea' },
      ],
      prepare: values => ({
        reason: values.reason,
        items: rows.filter(row => values.ids.map(Number).includes(row.id)).map(({ id, supplier, original_po }) => ({ id, supplier, original_po })),
      }),
    }
  } catch (error) { feedback.value = message(error) } finally { loading.value = false }
}
const tabs = computed(() => [
  { key: 'orders', label: '采购订单', resources: ['purchases'] },
  { key: 'expedite', label: '供应商催货看板' },
  ...(can(['admin', ...BUYER_ROLES, 'purchase_manager']) ? [{ key: 'consolidate', label: '跨项目合单采购' }] : []),
  ...(can(['admin', 'finance', 'general_manager', 'manager', ...BUYER_ROLES, 'purchase_manager']) ? [
    { key: 'monthly', label: '供应商月度对账' },
    { key: 'reconciliations', label: '供应商单笔对账与预付', resources: ['reconciliations'] },
  ] : []),
  // 询价、评价、协议价与后端 PURCHASE_MONEY_READERS 一致：涉及价格，仓管等不可见。
  ...(can(['admin', 'finance', 'general_manager', 'manager', ...BUYER_ROLES, 'purchase_manager']) ? [
    { key: 'inquiries', label: '询价比价' },
    { key: 'scorecard', label: '供应商评价' },
    { key: 'agreements', label: '协议价' },
    { key: 'auxiliary', label: '生产辅料' },
    { key: 'logistics', label: '快递与物流费' },
  ] : []),
])
</script>
<template>
  <ModulePage title="采购" :project-filter="!['monthly', 'scorecard', 'agreements', 'auxiliary'].includes(String(route.query.section))" v-slot="{ revision, projectId, refresh }">
    <ModuleTabs :tabs="tabs" storage-key="purchases">
      <template #orders>
        <ResourcePanel resource="purchases" title="采购订单" :params="{ project: projectId }" :project-id="projectId" :revision="revision" @changed="refresh">
          <template #listTools>
            <div v-if="can(['admin', ...BUYER_ROLES, 'purchase_manager'])" class="toolbar">
              <span class="muted">跨项目分批导入时，采购单号每次填写同一原 PO，无需加后缀。</span>
              <details><summary>往年项目保修补买如何录入？</summary>
                <p>在采购订单导入原项目编号、实际采购单号和下单日期。超 BOM 请写保修补买原因。已结项先由项目经理重新打开。</p>
                <p>审批收货后，在原项目「交付与售后」关联已验收批次创建售后任务，仓管凭任务领料。已入库不再导入，避免重复计算库存和成本。</p>
              </details>
              <el-button link type="primary" :loading="loading" @click="reviewHistory">核对历史后缀单</el-button>
              <span v-if="feedback" role="status">{{ feedback }}</span>
            </div>
          </template>
        </ResourcePanel>
        <ActionDialog :command="review" @close="review = null" @saved="feedback = '已关联原 PO，可按原号搜索各项目分单。'; refresh()" />
      </template>
      <template #expedite><PurchaseExpeditePanel :project-id="projectId" :revision="revision" /></template>
      <template #consolidate><ConsolidatedPurchasePanel :project-id="projectId" :revision="revision" @saved="refresh" /></template>
      <template #monthly><SupplierMonthly /></template>
      <template #reconciliations>
        <p class="muted">
          供应商单笔结算、退款及预付款核准：先由采购员发起（在采购订单操作栏或应付操作发起），经采购经理复核通过后，再流转至财务确认（预付款由项目经理或总经理核准）；采购经理本人发起直接进入财务/经理确认。
        </p>
        <ResourcePanel
          resource="reconciliations"
          title="供应商单笔对账与预付"
          :params="{ entry__project: projectId, supplier_only: 'true' }"
          :project-id="projectId"
          :revision="revision"
          @changed="refresh"
        />
      </template>
      <template #inquiries><InquiryPanel :project-id="projectId" :revision="revision" @changed="refresh" /></template>
      <template #scorecard><SupplierScorePanel :revision="revision" /></template>
      <template #auxiliary><AuxiliaryPanel :revision="revision" /></template>
      <template #logistics><LogisticsExpensePanel :project-id="projectId" :revision="revision" @changed="refresh" /></template>
      <template #agreements><PriceAgreementPanel :revision="revision" /></template>
    </ModuleTabs>
  </ModulePage>
</template>
