<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { hrSummaryReader } from '../session'
import ModulePage from '../components/ModulePage.vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import HRMyOverview from '../components/HRMyOverview.vue'
import HRAttendancePanel from '../components/HRAttendancePanel.vue'
import HRQuotaPanel from '../components/HRQuotaPanel.vue'
import HRPayrollPanel from '../components/HRPayrollPanel.vue'
import HRRequestList from '../components/HRRequestList.vue'
import ExpenseClaimPanel from '../components/ExpenseClaimPanel.vue'

const route = useRoute()
const tabs = computed(() => [
  { key: 'my', label: '我的假期与工资条' },
  { key: 'claims', label: '我的报销' },
  ...(hrSummaryReader()
    ? [
        { key: 'attendance', label: '企微考勤核对' },
        { key: 'quotas', label: '假期额度' },
        { key: 'payroll', label: '薪资核算' },
      ]
    : []),
  ...(route.query.section === 'legacy' ? [{ key: 'legacy', label: '历史待审申请' }] : []),
])
</script>
<template>
  <ModulePage title="人力行政" v-slot="{ revision, refresh }">
    <ModuleTabs :tabs="tabs" storage-key="hr">
      <template #my><HRMyOverview :revision="revision" /></template>
      <template #claims><ExpenseClaimPanel mode="mine" :revision="revision" @changed="refresh" /></template>
      <template #attendance><HRAttendancePanel :revision="revision" @changed="refresh" /></template>
      <template #quotas><HRQuotaPanel :revision="revision" @changed="refresh" /></template>
      <template #payroll><HRPayrollPanel :revision="revision" @changed="refresh" /></template>
      <template #legacy><HRRequestList :revision="revision" scope="to_approve" @changed="refresh" /></template>
    </ModuleTabs>
  </ModulePage>
</template>
