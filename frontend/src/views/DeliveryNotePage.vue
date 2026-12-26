<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { read } from '../api'
import { message } from '../utils/request'
import { quantityText } from '../utils/quantity'
import { printFileName } from '../utils/print'
import { useCompanyLogo } from '../utils/logo'
import DeliveryReceiverDialog from '../components/DeliveryReceiverDialog.vue'
import type { Row } from '../types'

const route = useRoute()
const data = ref<Row | null>(null)
const error = ref('')
const loading = ref(false)
const editing = ref(false)
const withMaterials = ref(false)
const { logoSrc, loadLogo } = useCompanyLogo()
const receiver = computed<Row>(() => data.value?.receiver || {})
const materials = computed<Row[]>(() => data.value?.materials || [])
const back = computed(() => {
  const module = route.path.split('/')[1]
  return module === 'projects' ? '/projects?section=equipment' : `/${module}?section=delivery-notes`
})
const warning = computed(() => {
  if (!data.value?.can_edit || receiver.value.source === 'saved') return ''
  return receiver.value.source === 'previous' ? '收货信息取自本项目上一批送货单，请核对后点“编辑收货信息”保存。' : '收货信息取自客户档案，请核对后点“编辑收货信息”保存。'
})
let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  loading.value = true; data.value = null; error.value = ''
  try {
    const result = await read(`/business/delivery-notes/${route.params.id}/`)
    if (current !== generation) return
    data.value = result
    await loadLogo(Boolean(result?.company?.has_logo))
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}
function saved() { editing.value = false; void load() }
watch(() => route.params.id, () => { void load() }, { immediate: true })
watch(() => data.value && printFileName('送货单', data.value.customer_name, data.value.code), name => { if (name) document.title = name })
function print() { window.print() }
</script>
<template>
  <section class="print-doc-page" v-loading="loading">
    <div class="slip-toolbar">
      <div><router-link :to="back">返回</router-link><h1>客户送货单</h1></div>
      <div v-if="data">
        <label v-if="materials.length"><input v-model="withMaterials" type="checkbox" /> 附物料清单（{{ materials.length }} 项）</label>
        <el-button v-if="data.can_edit" @click="editing = true">编辑收货信息</el-button>
        <el-button type="primary" @click="print">打印 / 另存为 PDF</el-button>
      </div>
    </div>
    <el-alert v-if="error" type="error" :title="error" :closable="false" show-icon role="alert" />
    <el-alert v-if="warning" class="note-warning" type="warning" :title="warning" :closable="false" show-icon />
    <article v-if="data" class="slip-paper" aria-label="客户送货单">
      <header class="letterhead">
        <img v-if="logoSrc" :src="logoSrc" alt="公司 Logo" class="doc-logo" />
        <div class="letterhead-text">
          <p class="company-title">{{ data.company?.name }}</p>
          <p v-if="data.company?.address || data.company?.phone" class="company-sub">{{ [data.company?.address, data.company?.phone].filter(Boolean).join(' · ') }}</p>
        </div>
      </header>
      <h1>送货单</h1>
      <dl class="slip-meta">
        <div><dt>送货单号</dt><dd>{{ data.code }}</dd></div>
        <div><dt>发货日期</dt><dd>{{ data.shipped_date }}</dd></div>
        <div class="slip-wide"><dt>客户</dt><dd>{{ data.customer_name || '—' }}</dd></div>
        <div><dt>合同编号</dt><dd>{{ data.contract_number || '—' }}</dd></div>
        <div><dt>销售单号</dt><dd>{{ data.sale_code || '—' }}</dd></div>
        <div class="slip-wide"><dt>项目</dt><dd>{{ data.project_code }} · {{ data.project_name }}</dd></div>
        <div class="slip-wide"><dt>收货单位</dt><dd>{{ receiver.receiver_company || '—' }}</dd></div>
        <div><dt>收货人</dt><dd>{{ receiver.receiver_name || '—' }}</dd></div>
        <div><dt>联系电话</dt><dd>{{ receiver.receiver_phone || '—' }}</dd></div>
        <div class="slip-wide"><dt>收货地址</dt><dd class="pre-text">{{ receiver.receiver_address || '—' }}</dd></div>
        <div v-if="data.logistics_info" class="slip-wide"><dt>物流信息</dt><dd>{{ data.logistics_info }}</dd></div>
      </dl>
      <div class="slip-table-wrap">
        <table aria-label="送货明细">
          <thead><tr><th>序号</th><th>货物名称</th><th>出厂序列号</th><th>数量</th><th>单位</th><th>备注</th></tr></thead>
          <tbody v-if="data.is_trade"><tr v-for="(line, index) in materials" :key="index"><td>{{ index + 1 }}</td><td>{{ [line.item_name, line.specification].filter(Boolean).join(' ') }}</td><td class="note-lines">{{ index ? '' : data.serial_numbers || '—' }}</td><td class="slip-number">{{ quantityText(line.quantity) }}</td><td>{{ line.unit }}</td><td>{{ index ? '' : data.note || '' }}</td></tr></tbody>
          <tbody v-else><tr><td>1</td><td>{{ data.order_name }}</td><td class="note-lines">{{ data.serial_numbers || '—' }}</td><td class="slip-number">{{ data.quantity }}</td><td>台</td><td>{{ data.note || '' }}</td></tr></tbody>
        </table>
      </div>
      <template v-if="withMaterials && materials.length && !data.is_trade">
        <h2 class="section-title">随货物料清单</h2>
        <div class="slip-table-wrap">
          <table aria-label="随货物料清单">
            <thead><tr><th>序号</th><th>物料编码</th><th>名称</th><th>规格 / 品牌</th><th>数量</th><th>单位</th></tr></thead>
            <tbody><tr v-for="(line, index) in materials" :key="index"><td>{{ index + 1 }}</td><td>{{ line.item_code }}</td><td>{{ line.item_name }}</td><td>{{ [line.specification, line.brand].filter(Boolean).join(' / ') || '—' }}</td><td class="slip-number">{{ quantityText(line.quantity) }}</td><td>{{ line.unit }}</td></tr></tbody>
          </table>
        </div>
      </template>
      <p class="slip-note">请核对货物名称、数量和外观后签收，如有短少或破损请当场注明。</p>
      <div class="slip-signatures">
        <p><span>送货人：________________</span><span>日期：__________</span></p>
        <p><span>收货人签章：________________</span><span>日期：__________</span></p>
      </div>
    </article>
    <DeliveryReceiverDialog v-if="editing && data" :note="data" @close="editing = false" @saved="saved" />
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
.section-title { font-size: 14px; margin: 14px 0 6px; }
.note-lines { white-space: pre-wrap; }
.pre-text { white-space: pre-wrap; }
@media print {
  @page { size: A4; margin: 12mm; }
  :global(body:has(.print-doc-page) .sidebar), :global(body:has(.print-doc-page) .topbar), .slip-toolbar { display: none !important; }
  :global(body:has(.print-doc-page) .shell), :global(body:has(.print-doc-page) main), :global(body:has(.print-doc-page) .content) { display: block; margin: 0; padding: 0; background: #fff; }
  .note-warning { display: none !important; }
  .slip-paper { width: 100%; max-width: none; margin: 0; padding: 0; box-shadow: none; font-size: 10pt; }
}
</style>
