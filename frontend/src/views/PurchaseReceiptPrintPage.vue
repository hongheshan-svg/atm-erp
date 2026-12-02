<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { read } from '../api'
import { message } from '../utils/request'
import { quantityText } from '../utils/quantity'
import { money } from '../utils/money'
import { printFileName } from '../utils/print'
import { useCompanyLogo } from '../utils/logo'
import type { Row } from '../types'

const route = useRoute()
const data = ref<Row | null>(null)
const receipts = computed<Row[]>(() => Array.isArray(data.value?.receipts) ? data.value.receipts : [])
const error = ref('')
const loading = ref(false)
const { logoSrc, loadLogo } = useCompanyLogo()
let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  loading.value = true; data.value = null; error.value = ''
  try {
    const res = await read(`/business/purchases/${route.params.id}/receipt-print/`)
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
watch(() => data.value && printFileName('采购入库单', data.value.purchase?.code, data.value.supplier?.name), name => { if (name) document.title = name })
function print() { window.print() }
</script>
<template>
  <section class="print-doc-page" v-loading="loading">
    <div class="slip-toolbar">
      <div><router-link to="/purchases">返回采购列表</router-link><h1>采购入库单</h1></div>
      <div><el-button :disabled="loading" @click="load">刷新</el-button><el-button v-if="data" type="primary" @click="print">打印 / 另存为 PDF</el-button></div>
    </div>
    <el-alert v-if="error" type="error" :title="error" :closable="false" show-icon role="alert" />
    <article v-if="data" class="slip-paper" aria-label="采购入库单">
      <header class="letterhead">
        <img v-if="logoSrc" :src="logoSrc" alt="公司 Logo" class="doc-logo" />
        <div class="letterhead-text">
          <p class="company-title">{{ data.company?.name || '采购入库单' }}</p>
          <p v-if="data.company?.address || data.company?.phone" class="company-sub">{{ [data.company?.address, data.company?.phone].filter(Boolean).join(' · ') }}</p>
        </div>
      </header>
      <h1>采购入库单</h1>
      <dl class="slip-meta">
        <div><dt>采购单号</dt><dd>{{ data.purchase?.code }}</dd></div>
        <div><dt>订单状态</dt><dd>{{ data.purchase?.status_label }}</dd></div>
        <div class="slip-wide"><dt>供应商</dt><dd>{{ data.supplier?.name }}<template v-if="data.supplier?.contact">（{{ data.supplier.contact }} {{ data.supplier.phone }}）</template></dd></div>
        <div class="slip-wide"><dt>归属项目</dt><dd>{{ data.project?.code }} · {{ data.project?.name }}</dd></div>
        <div><dt>采购员</dt><dd>{{ data.purchase?.created_by_name || '—' }}</dd></div>
        <div><dt>合格入库批次数</dt><dd>{{ (data.receipts || []).length }} 批</dd></div>
      </dl>

      <h2 class="section-title">合格入库批次明细</h2>
      <div class="slip-table-wrap">
        <table>
          <thead>
            <tr>
              <th>序号</th><th>入库日期</th><th>物料编码</th><th>物料名称 / 规格</th><th>库位</th><th>入库数量</th><th>单位</th>
              <th v-if="data.money_visible">入库金额（元）</th><th>经办仓管</th><th>备注</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(r, idx) in receipts" :key="r.id">
              <td>{{ idx + 1 }}</td>
              <td>{{ r.received_date }}</td>
              <td>{{ r.item_code }}</td>
              <td>{{ r.item_name }}<small v-if="r.specification || r.brand">{{ [r.specification, r.brand].filter(Boolean).join(' / ') }}</small></td>
              <td>{{ r.location }}</td>
              <td class="slip-number">{{ quantityText(r.quantity) }}</td>
              <td>{{ r.unit || '—' }}</td>
              <td v-if="data.money_visible" class="slip-number">{{ money(r.value) }}</td>
              <td>{{ r.receiver || '—' }}</td>
              <td>{{ r.remark || '—' }}</td>
            </tr>
            <tr v-if="!receipts.length"><td :colspan="data.money_visible ? 10 : 9">当前尚无合格入库记录。</td></tr>
          </tbody>
        </table>
      </div>

      <p class="slip-note">本单仅列有效合格入库流水（已反审冲回批次不计入）；如后续退货或质保处理以对应单据为准。</p>
      <div class="slip-signatures">
        <p><span>仓库收货签字：________________</span><span>日期：__________</span></p>
        <p><span>质检 / 采购复核：________________</span><span>日期：__________</span></p>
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
.section-title { font-size: 14px; margin: 12px 0 6px; }
@media print {
  @page { size: A4; margin: 12mm; }
  :global(body:has(.print-doc-page) .sidebar), :global(body:has(.print-doc-page) .topbar), .slip-toolbar { display: none !important; }
  :global(body:has(.print-doc-page) .shell), :global(body:has(.print-doc-page) main), :global(body:has(.print-doc-page) .content) { display: block; margin: 0; padding: 0; background: #fff; }
  .slip-paper { width: 100%; max-width: none; margin: 0; padding: 0; box-shadow: none; font-size: 10pt; }
}
</style>
