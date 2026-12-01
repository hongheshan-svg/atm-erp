<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { can } from '../session'
import ModulePage from '../components/ModulePage.vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import ResourcePanel from '../components/ResourcePanel.vue'
import SupplierMonthly from '../components/SupplierMonthly.vue'

const route = useRoute()
const tabs = computed(() => [
  { key: 'orders', label: '采购订单', resources: ['purchases'] },
  ...(can(['admin', 'finance', 'manager', 'purchaser', 'purchase_manager']) ? [{ key: 'monthly', label: '供应商月度对账' }] : []),
])
</script>
<template>
  <ModulePage title="采购" :project-filter="route.query.section !== 'monthly'" v-slot="{ revision, projectId, refresh }">
    <ModuleTabs :tabs="tabs" storage-key="purchases">
      <template #orders><ResourcePanel resource="purchases" title="采购订单" :params="{ project: projectId }" :project-id="projectId" :revision="revision" @changed="refresh" /></template>
      <template #monthly><SupplierMonthly /></template>
    </ModuleTabs>
  </ModulePage>
</template>
