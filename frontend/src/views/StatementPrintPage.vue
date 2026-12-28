<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { read } from '../api'
import { message } from '../utils/request'
import { money } from '../utils/money'
import { printFileName } from '../utils/print'
import { useCompanyLogo } from '../utils/logo'
import type { Row } from '../types'

const route = useRoute()
const kind = computed(() => route.query.kind === 'supplier' ? 'supplier' : 'customer')
const company = ref<Row | null>(null)
const partner = ref<Row | null>(null)
const report = ref<Row | null>(null)
const supplierRows = computed<Row[]>(() => Array.isArray(report.value?.rows) ? report.value.rows : [])
const customerRows = computed<Row[]>(() => Array.isArray(report.value?.results) ? report.value.results : [])
// 同一合同的收款节点合并为一组：客户、合同/项目只在首行出现并纵向合并，序号按合同编号。
const customerGroups = computed(() => {
  const groups: { sale: unknown; rows: Row[] }[] = []
  for (const row of customerRows.value) {
    const last = groups[groups.length - 1]
    if (last && last.sale === row.sale) last.rows.push(row)
    else groups.push({ sale: row.sale, rows: [row] })
  }
  return groups
})
const truncatedContracts = computed(() => Math.max(0, (Number(report.value?.count) || 0) - customerGroups.value.length))
function customerDue(row: Row) {
  if (row.awaiting_trigger) return `预计 ${row.due_date || row.planned_date || '—'}`
  return row.due_date || '—'
}
const error = ref('')
const loading = ref(false)
const { logoSrc, loadLogo } = useCompanyLogo()
let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  loading.value = true; report.value = null; partner.value = null; error.value = ''
  try {
    const companyRes = await read('/core/company/')
    const co = Array.isArray(companyRes?.results) ? companyRes.results[0] : Array.isArray(companyRes) ? companyRes[0] : companyRes
    if (current !== generation) return
    company.value = co || null
    await loadLogo(Boolean(co?.has_logo))

    if (kind.value === 'supplier') {
      const supplierId = route.query.supplier
      const month = String(route.query.month || '')
      if (!supplierId || !month) throw new Error('缺少供应商或月份参数，请从「供应商月度对账」进入打印。')
      const purchases = route.query.purchases
      if (purchases !== undefined && (typeof purchases !== 'string' || !purchases.trim())) {
        throw new Error('采购单选择无效，请重新勾选后打印。')
      }
      const [rep, p] = await Promise.all([
        read('/business/reconciliations/supplier-monthly/', { supplier: supplierId, month, ...(route.query.buy ? { kind: route.query.buy } : {}), ...(purchases ? { purchases } : {}) }),
        read(`/business/partners/${encodeURIComponent(String(supplierId))}/`).catch(() => null),
      ])
      if (purchases) {
        const expected = new Set(purchases.split(','))
        const received = new Set(rep.rows.map((row: Row) => String(row.purchase)))
        if (received.size !== expected.size || [...expected].some(id => !received.has(id))) {
          throw new Error('返回的采购单与勾选范围不一致，请刷新后重新选择。')
        }
      }
      if (current === generation) { report.value = rep; partner.value = p }
    } else {
      const params: Row = { page: 1, page_size: 200 }
      if (route.query.customer) params.customer = route.query.customer
      if (route.query.search) params.search = route.query.search
      if (route.query.only_unsettled === 'true') params.only_unsettled = 'true'
      if (route.query.overdue === 'true') params.overdue = 'true'
      const [rep, p] = await Promise.all([
        read('/business/sales/customer-reconciliation/', params),
        route.query.customer ? read(`/business/partners/${encodeURIComponent(String(route.query.customer))}/`).catch(() => null) : Promise.resolve(null),
      ])
      if (current === generation) { report.value = rep; partner.value = p }
    }
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

watch(() => route.fullPath, () => { void load() }, { immediate: true })
watch(() => report.value && printFileName(kind.value === 'supplier' ? '供应商对账函' : '客户对账函', partner.value?.name || '汇总', String(route.query.month || '')), name => { if (name) document.title = name })
const backRoute = computed(() => kind.value === 'supplier' ? '/purchases?section=monthly' : '/sales?section=reconciliation')
function print() { window.print() }
</script>
<template>
  <section class="print-doc-page" v-loading="loading">
    <div class="slip-toolbar">
      <div><router-link :to="backRoute">返回对账页面</router-link><h1>{{ kind === 'supplier' ? '供应商月度对账函' : '客户应收对账函' }}</h1></div>
      <div><el-button :disabled="loading" @click="load">刷新</el-button><el-button v-if="report" type="primary" @click="print">打印 / 另存为 PDF</el-button></div>
    </div>
    <el-alert v-if="error" type="error" :title="error" :closable="false" show-icon role="alert" />
    <article v-if="report" class="slip-paper" aria-label="正式对账函">
      <header class="letterhead">
        <img v-if="logoSrc" :src="logoSrc" alt="公司 Logo" class="doc-logo" />
        <div class="letterhead-text">
          <p class="company-title">{{ company?.name || '往来对账函' }}</p>
          <p v-if="company?.address || company?.phone" class="company-sub">{{ [company?.address, company?.phone].filter(Boolean).join(' · ') }}</p>
        </div>
      </header>
      <h1>{{ kind === 'supplier' ? '供应商月度对账函' : '客户往来对账函' }}</h1>
      <dl class="slip-meta">
        <div class="slip-wide"><dt>往来单位</dt><dd>{{ partner?.name || '全部筛选客户' }}<template v-if="partner?.tax_id">（税号：{{ partner.tax_id }}）</template></dd></div>
        <div v-if="kind === 'supplier'"><dt>对账月份</dt><dd>{{ report.month }}{{ report.kind_label ? ` · ${report.kind_label}` : '' }}（截至 {{ report.through }}）<strong v-if="route.query.purchases">仅含所选 {{ supplierRows.length }} 张采购单</strong></dd></div>
        <div v-else><dt>汇总范围</dt><dd>共 {{ report.totals?.sale_count || 0 }} 张合同 · {{ report.totals?.row_count || 0 }} 个节点</dd></div>
        <div v-if="partner?.bank_name || partner?.bank_account" class="slip-wide"><dt>对方开户行 / 账号</dt><dd>{{ [partner?.bank_name, partner?.bank_account].filter(Boolean).join(' / ') }}</dd></div>
        <div v-if="company?.tax_id || company?.bank_account" class="slip-wide"><dt>我司开票与收付款账户</dt><dd>{{ [company?.name, company?.tax_id && `税号 ${company.tax_id}`, company?.bank_name, company?.bank_account].filter(Boolean).join(' / ') }}</dd></div>
      </dl>

      <template v-if="kind === 'supplier'">
        <p class="summary-line">{{ route.query.purchases ? '所选合计' : '本期汇总' }}：期初应付 <strong>¥ {{ money(report.totals?.opening) }}</strong> ＋ 本期收货 <strong>¥ {{ money(report.totals?.received) }}</strong> － 本期退货 <strong>¥ {{ money(report.totals?.returned) }}</strong> － 本期净付款 <strong>¥ {{ money(report.totals?.paid) }}</strong> ＝ 期末余额 <strong>¥ {{ money(report.totals?.closing) }}</strong>（累计已收票 ¥ {{ money(report.totals?.invoiced) }}，未收票 ¥ {{ money(report.totals?.uninvoiced) }}）。</p>
        <p v-if="report.paid_methods?.length" class="summary-line">本期付款方式：{{ report.paid_methods.map((row: Row) => `${row.label} ¥ ${money(row.amount)}`).join('，') }}。</p>
        <div class="slip-table-wrap">
          <table>
            <thead><tr><th>序号</th><th>项目</th><th>采购单号</th><th>期初</th><th>本期收货</th><th>本期退货</th><th>本期净付款</th><th>期末余额</th><th>已收票</th><th>未收票</th></tr></thead>
            <tbody>
              <tr v-for="(r, idx) in supplierRows" :key="r.code">
                <td>{{ idx + 1 }}</td><td>{{ r.project_name }}</td><td>{{ r.original_po || r.code }}<small v-if="r.original_po && r.original_po !== r.code">（分单 {{ r.code }}）</small></td>
                <td class="slip-number">{{ money(r.opening) }}</td><td class="slip-number">{{ money(r.received) }}</td>
                <td class="slip-number">{{ money(r.returned) }}</td><td class="slip-number">{{ money(r.paid) }}</td>
                <td class="slip-number"><strong>{{ money(r.closing) }}</strong></td>
                <td class="slip-number">{{ money(r.invoiced) }}</td><td class="slip-number">{{ money(r.uninvoiced) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <template v-else>
        <p class="summary-line">本期汇总：合同总额 <strong>¥ {{ money(report.totals?.contract_amount) }}</strong>，净应收 <strong>¥ {{ money(report.totals?.receivable_amount) }}</strong>，累计已回款 <strong>¥ {{ money(report.totals?.paid_amount) }}</strong>，待收余额 <strong>¥ {{ money(report.totals?.balance_amount) }}</strong>（其中逾期 ¥ {{ money(report.totals?.overdue_amount) }}，合同已开票 ¥ {{ money(report.totals?.invoiced_amount) }}）。</p>
        <div class="slip-table-wrap">
          <table>
            <thead><tr><th>序号</th><th>客户</th><th>合同 / 项目</th><th>收款节点</th><th>到期日</th><th>净应收</th><th>已回款</th><th>待收余额</th></tr></thead>
            <tbody>
              <template v-for="(g, gIdx) in customerGroups" :key="String(g.sale)">
              <tr v-for="(r, idx) in g.rows" :key="r.entry">
                <template v-if="idx === 0">
                  <td :rowspan="g.rows.length">{{ gIdx + 1 }}</td><td :rowspan="g.rows.length">{{ r.customer_name }}</td><td :rowspan="g.rows.length">{{ [r.contract_number || r.sale_code, r.project_name].filter(Boolean).join(' · ') }}</td>
                </template>
                <td>{{ r.title }}</td><td>{{ customerDue(r) }}</td>
                <td class="slip-number">{{ money(r.net_amount) }}</td><td class="slip-number">{{ money(r.paid) }}</td>
                <td class="slip-number"><strong>{{ money(r.balance) }}</strong></td>
              </tr>
              </template>
            </tbody>
          </table>
        </div>
        <p v-if="truncatedContracts > 0" class="summary-line">另有 {{ truncatedContracts }} 个合同未列出，请按客户筛选后分别打印。</p>
      </template>

      <p class="slip-note">请贵司核对上述往来余额（单位：人民币元，含税口径）。如核对无误，请于 5 个工作日内签字盖章回传；如有差异，请附明细清单联系我司财务核实。</p>
      <div class="slip-signatures">
        <p><span>发函单位（盖章）：________________</span><span>经办 / 日期：__________</span></p>
        <p><span>确认单位（盖章）：________________</span><span>确认人 / 日期：__________</span></p>
      </div>
    </article>
  </section>
</template>
<style scoped>
.print-doc-page .slip-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
.print-doc-page .slip-toolbar > div { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.print-doc-page .slip-toolbar h1 { margin: 0 0 0 8px; font-size: 20px; }
.letterhead { display: flex; align-items: center; gap: 14px; border-bottom: 2px solid var(--ink); padding-bottom: 10px; margin-bottom: 12px; }
.doc-logo { max-height: 48px; max-width: 160px; object-fit: contain; }
.company-title { margin: 0; font-size: 16px; font-weight: 700; }
.company-sub { margin: 2px 0 0; font-size: 12px; color: var(--ink-3); }
.summary-line { margin: 10px 0 12px; padding: 8px 10px; background: var(--subtle); border-radius: 4px; font-size: 12px; line-height: 1.7; }
@media print {
  @page { size: A4; margin: 12mm; }
  :global(body:has(.print-doc-page) .sidebar), :global(body:has(.print-doc-page) .topbar), .slip-toolbar { display: none !important; }
  :global(body:has(.print-doc-page) .shell), :global(body:has(.print-doc-page) main), :global(body:has(.print-doc-page) .content) { display: block; margin: 0; padding: 0; background: #fff; }
  .slip-paper { width: 100%; max-width: none; margin: 0; padding: 0; box-shadow: none; font-size: 10pt; }
}
</style>
