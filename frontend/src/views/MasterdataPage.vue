<script setup lang="ts">
import ModulePage from '../components/ModulePage.vue'
import ResourcePanel from '../components/ResourcePanel.vue'
import { operations, customerReader, partnerEditor, supplierWriter } from '../session'
import { computed } from 'vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import DuplicateItems from '../components/DuplicateItems.vue'
import PartnerBankChanges from '../components/PartnerBankChanges.vue'
import PartnerEmails from '../components/PartnerEmails.vue'
const partnerLabel = computed(() => {
  if (operations() || (customerReader() && supplierWriter())) return '客户与供应商'
  return supplierWriter() ? '供应商资料' : '客户资料'
})
const tabs = computed(() => [
  ...(operations() ? [{ key: 'items', label: '物料' }] : []),
  { key: 'partners', label: partnerLabel.value },
])
</script>
<template>
  <ModulePage title="基础资料" v-slot="{ revision, refresh }"
    ><ModuleTabs :tabs="tabs" storage-key="masterdata">
    <template #items><DuplicateItems v-if="operations()" @changed="refresh" /><ResourcePanel v-if="operations()" resource="items" title="物料" :revision="revision" @changed="refresh" /></template>
    <template #partners><PartnerBankChanges v-if="supplierWriter()" :revision="revision" @changed="refresh" /><PartnerEmails v-if="partnerEditor()" @changed="refresh" /><ResourcePanel
      resource="partners"
      :title="partnerLabel"
      :revision="revision"
      @changed="refresh"
  /></template></ModuleTabs></ModulePage>
</template>
