<script setup lang="ts">
import { computed } from 'vue'
import { hrAdmin, hrApprover, hrSummaryReader, reports } from '../session'
import ModulePage from '../components/ModulePage.vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import HRRequestList from '../components/HRRequestList.vue'
import HRMonthlySummary from '../components/HRMonthlySummary.vue'

const tabs = computed(() => [
  { key: 'mine', label: '我的申请' },
  ...(hrApprover() ? [{ key: 'approvals', label: '待我审批' }] : []),
  ...(hrAdmin() || hrApprover() || reports() ? [{ key: 'all', label: '全部台账' }] : []),
  ...(hrSummaryReader() ? [{ key: 'summary', label: '月度汇总' }] : []),
])
</script>
<template>
  <ModulePage title="人力行政" v-slot="{ revision, refresh }">
    <ModuleTabs :tabs="tabs" storage-key="hr">
      <template #mine><HRRequestList scope="mine" :revision="revision" @changed="refresh" /></template>
      <template #approvals><HRRequestList scope="to_approve" :revision="revision" @changed="refresh" /></template>
      <template #all><HRRequestList scope="all" :revision="revision" @changed="refresh" /></template>
      <template #summary><HRMonthlySummary :revision="revision" /></template>
    </ModuleTabs>
  </ModulePage>
</template>
