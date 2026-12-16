<script setup lang="ts">
import { dateTimeText } from '../utils/datetime'
import { onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { read } from '../api'
import { message } from '../utils/request'
import { money } from '../utils/money'
import { printFileName } from '../utils/print'
import { useCompanyLogo } from '../utils/logo'
import type { Row } from '../types'

const route = useRoute()
const data = ref<Row | null>(null)
const error = ref('')
const loading = ref(false)
const { logoSrc, loadLogo } = useCompanyLogo()
let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  loading.value = true; data.value = null; error.value = ''
  try {
    const res = await read(`/business/sales/${route.params.id}/quote-print/`)
    if (current !== generation) return
    data.value = res
    await loadLogo(Boolean(res?.company?.has_logo))
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

watch(() => route.params.id, () => { void load() }, { immediate: true })
watch(() => data.value && printFileName('报价单', data.value.sale?.code, data.value.customer?.name), name => { if (name) document.title = name })
function print() { window.print() }
</script>
<template>
  <section class="print-doc-page" v-loading="loading">
    <div class="slip-toolbar">
      <div><router-link to="/sales">返回销售列表</router-link><h1>客户报价单</h1></div>
      <div><el-button :disabled="loading" @click="load">刷新</el-button><el-button v-if="data" type="primary" @click="print">打印 / 另存为 PDF</el-button></div>
    </div>
    <el-alert v-if="error" type="error" :title="error" :closable="false" show-icon role="alert" />
    <article v-if="data" class="slip-paper" aria-label="客户报价单">
      <header class="letterhead">
        <img v-if="logoSrc" :src="logoSrc" alt="公司 Logo" class="doc-logo" />
        <div class="letterhead-text">
          <p class="company-title">{{ data.company?.name || '报价单' }}</p>
          <p v-if="data.company?.address || data.company?.phone" class="company-sub">{{ [data.company?.address, data.company?.phone].filter(Boolean).join(' · ') }}</p>
        </div>
      </header>
      <h1>报 价 单</h1>
      <dl class="slip-meta">
        <div><dt>报价单号</dt><dd>{{ data.sale?.code }}</dd></div>
        <div><dt>报价日期</dt><dd>{{ dateTimeText(data.sale?.updated_at).slice(0, 10) }}</dd></div>
        <div class="slip-wide"><dt>客户名称</dt><dd>{{ data.customer?.name }}<template v-if="data.customer?.contact">（联系人：{{ data.customer.contact }} {{ data.customer.phone }}）</template></dd></div>
        <div v-if="data.customer?.address" class="slip-wide"><dt>客户地址</dt><dd>{{ data.customer.address }}</dd></div>
        <div class="slip-wide"><dt>项目 / 设备名称</dt><dd>{{ data.sale?.name }}</dd></div>
        <div><dt>业务负责人</dt><dd>{{ data.sale?.manager_name || '—' }}</dd></div>
        <div><dt>预计交期</dt><dd>{{ data.sale?.due_date || '双方合同另行约定' }}</dd></div>
      </dl>
      <div class="slip-table-wrap">
        <table>
          <thead><tr><th>序号</th><th>设备名称与技术要求</th><th>数量（台/套）</th><th>质保期</th><th>含税总价（CNY）</th></tr></thead>
          <tbody>
            <tr>
              <td>1</td>
              <td><strong>{{ data.sale?.name }}</strong><div v-if="data.sale?.requirements" class="pre-text">{{ data.sale.requirements }}</div></td>
              <td class="slip-number">{{ data.sale?.equipment_quantity }}</td>
              <td class="slip-number">{{ data.sale?.warranty_months }} 个月</td>
              <td class="slip-number"><strong>{{ data.sale?.amounts_visible === false ? '无权查看' : `¥ ${money(data.sale?.contract_amount > 0 ? data.sale.contract_amount : data.sale?.quote_amount)}` }}</strong></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="doc-terms">
        <p><strong>报价说明与商务条款：</strong></p>
        <p>1. 以上报价为人民币含税经营口径；报价有效期自报价日起 30 日内有效。</p>
        <p>2. 质保期自设备现场终验收合格之日起算 {{ data.sale?.warranty_months }} 个月。</p>
        <p v-if="data.company?.tax_id || data.company?.bank_account">3. 开票与收款信息：{{ [data.company?.name, data.company?.tax_id && `税号 ${data.company.tax_id}`, data.company?.bank_name, data.company?.bank_account].filter(Boolean).join(' / ') }}</p>
      </div>
      <div class="slip-signatures">
        <p><span>供方签字 / 盖章：________________</span><span>日期：__________</span></p>
        <p><span>需方确认 / 盖章：________________</span><span>日期：__________</span></p>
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
.pre-text { white-space: pre-wrap; margin-top: 4px; color: var(--ink-2); }
.doc-terms { margin-top: 16px; font-size: 12px; line-height: 1.7; color: var(--ink-2); }
.doc-terms p { margin: 2px 0; }
@media print {
  @page { size: A4; margin: 12mm; }
  :global(body:has(.print-doc-page) .sidebar), :global(body:has(.print-doc-page) .topbar), .slip-toolbar { display: none !important; }
  :global(body:has(.print-doc-page) .shell), :global(body:has(.print-doc-page) main), :global(body:has(.print-doc-page) .content) { display: block; margin: 0; padding: 0; background: #fff; }
  .slip-paper { width: 100%; max-width: none; margin: 0; padding: 0; box-shadow: none; font-size: 10pt; }
}
</style>
