<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { can } from '../session'
import ModulePage from '../components/ModulePage.vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import ResourcePanel from '../components/ResourcePanel.vue'
import SupplierMonthly from '../components/SupplierMonthly.vue'
import InquiryPanel from '../components/InquiryPanel.vue'
import SupplierScorePanel from '../components/SupplierScorePanel.vue'
import PriceAgreementPanel from '../components/PriceAgreementPanel.vue'
import ProcurementRulesPanel from '../components/ProcurementRulesPanel.vue'
import PurchaseExpeditePanel from '../components/PurchaseExpeditePanel.vue'
import ConsolidatedPurchasePanel from '../components/ConsolidatedPurchasePanel.vue'

const route = useRoute()
const tabs = computed(() => [
  { key: 'orders', label: '采购订单', resources: ['purchases'] },
  { key: 'expedite', label: '供应商催货看板' },
  ...(can(['admin', 'purchaser', 'purchase_manager']) ? [{ key: 'consolidate', label: '跨项目合单采购' }] : []),
  ...(can(['admin', 'finance', 'general_manager', 'manager', 'purchaser', 'purchase_manager']) ? [{ key: 'monthly', label: '供应商月度对账' }] : []),
  // 询价、评价、协议价与后端 PURCHASE_MONEY_READERS 一致：涉及价格，仓管等不可见。
  ...(can(['admin', 'finance', 'general_manager', 'manager', 'purchaser', 'purchase_manager']) ? [
    { key: 'inquiries', label: '询价比价' },
    { key: 'scorecard', label: '供应商评价' },
    { key: 'agreements', label: '协议价' },
    { key: 'rules', label: '管控规则' },
  ] : []),
])
</script>
<template>
  <ModulePage title="采购" :project-filter="!['monthly', 'scorecard', 'agreements', 'rules'].includes(String(route.query.section))" v-slot="{ revision, projectId, refresh }">
    <ModuleTabs :tabs="tabs" storage-key="purchases">
      <template #orders><ResourcePanel resource="purchases" title="采购订单" :params="{ project: projectId }" :project-id="projectId" :revision="revision" @changed="refresh" /></template>
      <template #expedite><PurchaseExpeditePanel :project-id="projectId" :revision="revision" /></template>
      <template #consolidate><ConsolidatedPurchasePanel :project-id="projectId" :revision="revision" @saved="refresh" /></template>
      <template #monthly><SupplierMonthly /></template>
      <template #inquiries><InquiryPanel :project-id="projectId" :revision="revision" @changed="refresh" /></template>
      <template #scorecard><SupplierScorePanel :revision="revision" /></template>
      <template #agreements><PriceAgreementPanel :revision="revision" /></template>
      <template #rules><ProcurementRulesPanel /></template>
    </ModuleTabs>
  </ModulePage>
</template>
