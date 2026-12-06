<script setup lang="ts">
import ModulePage from '../components/ModulePage.vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import ResourcePanel from '../components/ResourcePanel.vue'
import CustomerReconciliation from '../components/CustomerReconciliation.vue'
import QuoteRollupPanel from '../components/QuoteRollupPanel.vue'

const tabs = [
  { key: 'orders', label: '销售订单', resources: ['sales'] },
  { key: 'rollup', label: '报价成本卷算' },
  { key: 'reconciliation', label: '客户对账' },
]
</script>
<template>
  <ModulePage title="销售" v-slot="{ revision, refresh }">
    <ModuleTabs :tabs="tabs" storage-key="sales">
      <template #orders><ResourcePanel resource="sales" title="销售订单" :revision="revision" @changed="refresh" /></template>
      <template #rollup><QuoteRollupPanel @saved="refresh" /></template>
      <template #reconciliation><CustomerReconciliation :revision="revision" @changed="refresh" /></template>
    </ModuleTabs>
  </ModulePage>
</template>
