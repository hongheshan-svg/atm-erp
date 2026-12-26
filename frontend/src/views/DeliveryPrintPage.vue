<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { read } from '../api'
import { message } from '../utils/request'
import { quantityText } from '../utils/quantity'
import { printFileName } from '../utils/print'
import { useCompanyLogo } from '../utils/logo'
import type { Row } from '../types'

const route = useRoute()
const data = ref<Row | null>(null)
const materials = computed<Row[]>(() => Array.isArray(data.value?.materials) ? data.value.materials : [])
const punchItems = computed<Row[]>(() => Array.isArray(data.value?.punch_items) ? data.value.punch_items : [])
const error = ref('')
const loading = ref(false)
const { logoSrc, loadLogo } = useCompanyLogo()
let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  loading.value = true; data.value = null; error.value = ''
  try {
    const res = await read(`/business/deliveries/${route.params.id}/print-sheet/`)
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
watch(() => data.value && printFileName('发货验收单', data.value.delivery?.code, data.value.project?.code), name => { if (name) document.title = name })
function print() { window.print() }
</script>
<template>
  <section class="print-doc-page" v-loading="loading">
    <div class="slip-toolbar">
      <div><router-link :to="data?.project?.id ? `/projects/${data.project.id}` : '/projects?section=equipment'">返回项目 / 设备台账</router-link><h1>设备发货装箱与 FAT/SAT 验收单</h1></div>
      <div><el-button :disabled="loading" @click="load">刷新</el-button><el-button v-if="data" type="primary" @click="print">打印 / 另存为 PDF</el-button></div>
    </div>
    <el-alert v-if="error" type="error" :title="error" :closable="false" show-icon role="alert" />
    <article v-if="data" class="slip-paper" aria-label="设备发货与验收单">
      <header class="letterhead">
        <img v-if="logoSrc" :src="logoSrc" alt="公司 Logo" class="doc-logo" />
        <div class="letterhead-text">
          <p class="company-title">{{ data.company?.name || '设备发货与验收单' }}</p>
          <p v-if="data.company?.address || data.company?.phone" class="company-sub">{{ [data.company?.address, data.company?.phone].filter(Boolean).join(' · ') }}</p>
        </div>
      </header>
      <h1>{{ data.delivery?.is_trade ? '货物发货 / 签收单' : '设备发货装箱 / 验收单' }}</h1>
      <dl class="slip-meta">
        <div><dt>交付单号</dt><dd>{{ data.delivery?.code }}</dd></div>
        <div><dt>发货日期</dt><dd>{{ data.delivery?.shipped_date }}</dd></div>
        <div class="slip-wide"><dt>项目</dt><dd>{{ data.project?.code }} · {{ data.project?.name }}</dd></div>
        <div class="slip-wide"><dt>客户</dt><dd>{{ data.customer?.name }}<template v-if="data.customer?.contact">（{{ data.customer.contact }} {{ data.customer.phone }}）</template></dd></div>
        <div v-if="!data.delivery?.is_trade"><dt>本批设备台数</dt><dd>{{ data.delivery?.quantity }} 台（项目共 {{ data.project?.equipment_quantity }} 台）</dd></div>
        <div><dt>质保期限</dt><dd>{{ data.project?.warranty_months }} 个月<template v-if="data.delivery?.warranty_until">（至 {{ data.delivery.warranty_until }}）</template></dd></div>
        <div v-if="data.delivery?.is_trade"><dt>发货方式</dt><dd>{{ data.delivery.direct ? `供应商直发（签收人 ${data.delivery.signed_by}）` : '仓库发货' }}</dd></div>
        <div v-else><dt>安装人</dt><dd>{{ data.delivery?.installer_name || '—' }}</dd></div>
        <div><dt>验收负责人</dt><dd>{{ data.delivery?.acceptor_name || '—' }}</dd></div>
        <div v-if="data.delivery?.serial_numbers" class="slip-wide"><dt>出厂序列号</dt><dd class="pre-text">{{ data.delivery.serial_numbers }}</dd></div>
        <div v-if="data.delivery?.logistics_info" class="slip-wide"><dt>物流 / 运输信息</dt><dd>{{ data.delivery.logistics_info }}</dd></div>
        <div v-if="data.delivery?.note" class="slip-wide"><dt>发货说明</dt><dd>{{ data.delivery.note }}</dd></div>
      </dl>

      <h2 class="section-title">一、本批配套装箱清单</h2>
      <div class="slip-table-wrap">
        <table>
          <thead><tr><th>序号</th><th>物料编码</th><th>物料名称</th><th>规格 / 品牌</th><th>图号 / 版本</th><th>配套数量</th><th>单位</th></tr></thead>
          <tbody>
            <tr v-for="(line, idx) in materials" :key="idx">
              <td>{{ idx + 1 }}</td>
              <td>{{ line.item_code || '—' }}</td>
              <td>{{ line.item_name || '—' }}</td>
              <td>{{ [line.specification, line.brand].filter(Boolean).join(' / ') || '—' }}</td>
              <td>{{ [line.drawing_number, line.drawing_revision].filter(Boolean).join(' ') || '—' }}</td>
              <td class="slip-number">{{ quantityText(line.quantity) }}</td>
              <td>{{ line.unit || '—' }}</td>
            </tr>
            <tr v-if="!materials.length"><td colspan="7">本批按整机合同配套交付（无单独拆分物料清单）。</td></tr>
          </tbody>
        </table>
      </div>

      <h2 v-if="!data.delivery?.is_trade || punchItems.length" class="section-title">二、验收整改与遗留确认清单</h2>
      <div v-if="!data.delivery?.is_trade || punchItems.length" class="slip-table-wrap">
        <table>
          <thead><tr><th>序号</th><th>阶段</th><th>整改检查项</th><th>当前状态</th><th>完成期限</th><th>说明</th></tr></thead>
          <tbody>
            <tr v-for="(p, idx) in punchItems" :key="p.id">
              <td>{{ idx + 1 }}</td>
              <td>{{ p.stage_label }}</td>
              <td>{{ p.title }}</td>
              <td>{{ p.status === 'closed' ? '已整改关闭' : '待整改' }}</td>
              <td>{{ p.due_date || '—' }}</td>
              <td>{{ p.source ? '—' : p.note || '—' }}</td>
            </tr>
            <tr v-if="!punchItems.length"><td colspan="6">出厂预验收 (FAT) 与现场终验收 (SAT) 均无遗留整改项。</td></tr>
          </tbody>
        </table>
      </div>

      <p class="slip-note">客户确认收货并签字验收后，质保期按验收日期起算 {{ data.project?.warranty_months }} 个月；终验收日期：{{ data.delivery?.accepted_date || '____年__月__日' }}。</p>
      <div class="slip-signatures">
        <p><span>供方交付签字：________________</span><span>日期：__________</span></p>
        <p><span>客户收货 / 验收签章：________________</span><span>日期：__________</span></p>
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
.section-title { font-size: 14px; margin: 14px 0 6px; }
.pre-text { white-space: pre-wrap; }
@media print {
  @page { size: A4; margin: 12mm; }
  :global(body:has(.print-doc-page) .sidebar), :global(body:has(.print-doc-page) .topbar), .slip-toolbar { display: none !important; }
  :global(body:has(.print-doc-page) .shell), :global(body:has(.print-doc-page) main), :global(body:has(.print-doc-page) .content) { display: block; margin: 0; padding: 0; background: #fff; }
  .slip-paper { width: 100%; max-width: none; margin: 0; padding: 0; box-shadow: none; font-size: 10pt; }
}
</style>
