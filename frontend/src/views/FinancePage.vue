<script setup lang="ts">
import { computed, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import ModulePage from '../components/ModulePage.vue'
import ResourcePanel from '../components/ResourcePanel.vue'
import ModuleTabs from '../components/ModuleTabs.vue'
import { can, reports } from '../session'
import FinanceHistory from '../components/FinanceHistory.vue'
import FinanceTotals from '../components/FinanceTotals.vue'
import FourFlowPanel from '../components/FourFlowPanel.vue'
import CashflowForecastPanel from '../components/CashflowForecastPanel.vue'
import InvoicePanel from '../components/InvoicePanel.vue'
import ExpenseClaimPanel from '../components/ExpenseClaimPanel.vue'
import CompanyExpensePanel from '../components/CompanyExpensePanel.vue'
import LogisticsExpensePanel from '../components/LogisticsExpensePanel.vue'
import BankBatchReviewBar from '../components/BankBatchReviewBar.vue'
import FinanceAutoMatchBar from '../components/FinanceAutoMatchBar.vue'
import AcceptanceBillSummary from '../components/AcceptanceBillSummary.vue'
import BossApprovals from '../components/BossApprovals.vue'
import VoucherPanel from '../components/VoucherPanel.vue'

const route = useRoute()
const router = useRouter()
// 兼容旧书签与历史链接：供应商月度对账已迁入采购模块「供应商月度对账」页签。
watch(
  () => route.query.section,
  section => {
    if (section === 'monthly') {
      void router.replace({ path: '/purchases', query: { ...route.query, section: 'monthly' } })
    }
  },
  { immediate: true },
)

// 页面说明：桌面默认展开（不依赖 ::details-content），手机宽度默认收起，省出首屏给列表。
const helpOpen = typeof window === 'undefined' || !window.matchMedia?.('(max-width: 600px)').matches
const tabs = computed(() => [
  { key: 'entries', label: '应收应付与费用', resources: ['entries'] },
  ...(can(['admin', 'finance']) ? [{ key: 'history', label: '历史接续' }] : []),
  { key: 'four-flow', label: '四流合一进度' },
  ...(can(['admin', 'finance']) || reports() ? [{ key: 'cashflow', label: '现金流预测' }] : []),
  { key: 'reconciliations', label: '付款与退款对账', resources: ['reconciliations'] },
  ...(can(['general_manager', 'finance']) ? [{ key: 'approvals', label: '总经理审批' }] : []),
  { key: 'payments', label: '收付款流水', resources: ['payments'] },
  { key: 'invoices', label: '发票台账' },
  { key: 'expenses', label: '报销与公司费用' },
  { key: 'logistics', label: '快递与物流费' },
  ...(can(['admin', 'finance']) ? [{ key: 'bank', label: '银行流水与认领', resources: ['bank-records', 'bank-accounts'] }] : []),
  ...(can(['admin', 'finance']) ? [{ key: 'bills', label: '承兑汇票', resources: ['acceptance-bills'] }] : []),
  // 凭证汇总全公司款项，与后端同一口径：财务、管理员或获授权的总经理。
  ...(can(['admin', 'finance']) || reports() ? [{ key: 'vouchers', label: '凭证导出' }] : []),
])
</script>
<template>
  <ModulePage title="收付款" project-filter v-slot="{ revision, projectId, refresh }">
    <details class="finance-help" :open="helpOpen">
      <summary>说明</summary>
      <p class="muted">
        金额为含税经营口径，不替代会计账。付款先对账，预付款按合同核准；客户到账可先登记，再认领到项目（认领时先清除项目筛选）。
        <router-link to="/purchases?section=monthly">供应商月度对账</router-link>已归入采购模块，<router-link to="/sales?section=reconciliation">客户对账</router-link>已归入销售模块。
      </p>
    </details>
    <ModuleTabs v-if="route.query.section !== 'monthly'" :tabs="tabs" storage-key="finance">
      <template #entries>
        <FinanceTotals :project-id="projectId" :revision="revision" />
        <ResourcePanel
          resource="entries"
          title="应收应付与费用"
          :params="{ project: projectId }"
          :project-id="projectId"
          :revision="revision"
          @changed="refresh"
        />
      </template>
      <template #history>
        <FinanceHistory :project-id="projectId" :revision="revision" @changed="refresh" />
      </template>
      <template #four-flow>
        <FourFlowPanel mode="finance" :project-id="projectId" :revision="revision" />
      </template>
      <template #cashflow>
        <CashflowForecastPanel :revision="revision" />
      </template>
      <template #reconciliations>
        <p class="muted">
          专管供应商单笔结算、预付款核准、退款对账及客户对账确认：供应商对账均须先由采购发起并经采购经理复核通过，再流转至财务确认（预付款由项目经理或总经理核准）。
          供应商月结请到<router-link to="/purchases?section=monthly">采购 → 供应商月度对账</router-link>，客户应收对账明细请到<router-link to="/sales?section=reconciliation">销售 → 客户对账</router-link>。
        </p>
        <ResourcePanel
          resource="reconciliations"
          title="付款与退款对账"
          :params="{ entry__project: projectId }"
          :project-id="projectId"
          :revision="revision"
          @changed="refresh"
        />
      </template>
      <template #approvals>
        <BossApprovals :revision="revision" @changed="refresh" />
      </template>
      <template #payments>
        <ResourcePanel
          resource="payments"
          title="收付款流水"
          :params="{ entry__project: projectId }"
          :project-id="projectId"
          :revision="revision"
          @changed="refresh"
        />
      </template>
      <template #invoices>
        <InvoicePanel :project-id="projectId" :revision="revision" @changed="refresh" />
      </template>
      <template #expenses>
        <ExpenseClaimPanel mode="manage" :project-id="projectId" :revision="revision" @changed="refresh" />
        <CompanyExpensePanel v-if="can(['admin', 'finance']) || reports()" :revision="revision" @changed="refresh" />
      </template>
      <template #logistics>
        <LogisticsExpensePanel :project-id="projectId" :revision="revision" @changed="refresh" />
      </template>
      <template #bank>
        <BankBatchReviewBar :project-id="projectId" :revision="revision" @changed="refresh" />
        <FinanceAutoMatchBar resource="bank-records" :project-id="projectId" :revision="revision" @changed="refresh" />
        <ResourcePanel
          resource="bank-records"
          title="银行流水与认领"
          :params="{ project: projectId }"
          :project-id="projectId"
          :revision="revision"
          @changed="refresh"
        />
        <ResourcePanel resource="bank-accounts" title="本公司银行账户" :revision="revision" @changed="refresh" />
      </template>
      <template #bills>
        <p class="muted">
          管理商业承兑汇票与银行承兑汇票：支持下载标准模板导入，也支持直接上传银行导出的原始电票明细表（CSV / XLS / XLSX，自动跳过未生效或对方拒绝签收记录）。收票可认领到应收，付票可批量核销应付对账单。
        </p>
        <AcceptanceBillSummary :revision="revision" />
        <FinanceAutoMatchBar resource="acceptance-bills" :project-id="projectId" :revision="revision" @changed="refresh" />
        <ResourcePanel
          resource="acceptance-bills"
          title="承兑汇票"
          :params="{ project: projectId }"
          :project-id="projectId"
          :revision="revision"
          @changed="refresh"
        />
      </template>
      <template #vouchers>
        <VoucherPanel :revision="revision" />
      </template>
    </ModuleTabs>
  </ModulePage>
</template>
<style scoped>
/* 桌面：details 退化为普通容器，说明段落排版与原来一致。 */
@media (min-width: 601px) {
  .finance-help { display: contents; }
  .finance-help > summary { display: none; }
}
@media (max-width: 600px) {
  .finance-help > summary { display: flex; align-items: center; min-height: 40px; cursor: pointer; font-size: 13px; color: var(--brand-ink); }
}
</style>
