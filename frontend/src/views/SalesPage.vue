<script setup lang="ts">
import { computed } from 'vue'
import ModulePage from '../components/ModulePage.vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import ResourcePanel from '../components/ResourcePanel.vue'
import CustomerReconciliation from '../components/CustomerReconciliation.vue'
import ContractReader from '../components/ContractReader.vue'
import DeliveryNotesPanel from '../components/DeliveryNotesPanel.vue'
import { can, deliveryNoteUser } from '../session'
import QuoteRollupPanel from '../components/QuoteRollupPanel.vue'

const tabs = computed(() => [
  { key: 'orders', label: '销售订单', resources: ['sales'] },
  { key: 'rollup', label: '报价成本卷算' },
  ...(deliveryNoteUser() ? [{ key: 'delivery-notes', label: '送货单' }] : []),
  { key: 'reconciliation', label: '客户对账' },
])
</script>
<template>
  <ModulePage title="销售" v-slot="{ revision, refresh }">
    <ModuleTabs :tabs="tabs" storage-key="sales">
      <template #orders><ContractReader v-if="can(['admin', 'general_manager', 'sales_manager'])" @changed="refresh" /><ResourcePanel resource="sales" title="销售订单" :revision="revision" @changed="refresh" /></template>
      <template #rollup><QuoteRollupPanel @saved="refresh" /></template>
      <template #delivery-notes><DeliveryNotesPanel module="sales" :revision="revision" /></template>
      <template #reconciliation><CustomerReconciliation :revision="revision" @changed="refresh" /></template>
    </ModuleTabs>
  </ModulePage>
</template>
