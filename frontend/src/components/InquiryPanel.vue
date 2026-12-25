<script setup lang="ts">
import { UNIT_PRICE_SCALE } from '../utils/decimal'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import BusinessTable from './BusinessTable.vue'
import ActionDialog from './ActionDialog.vue'
import QuoteReader from './QuoteReader.vue'
import { read } from '../api'
import { purchasing } from '../session'
import { money } from '../utils/money'
import { message } from '../utils/request'
import { date, item, project, qty, remote, rows, t } from '../modules/shared'
import type { Command, Row } from '../types'

// 询价比价：同一批需求向多家供应商询价，逐家登记报价，比价后选定一家生成采购草稿；未选最低价须写原因。
const props = defineProps<{ projectId?: number; revision?: number }>()
const emit = defineEmits<{ changed: [] }>()
const list = ref<Row[]>([])
const status = ref('open')
const loading = ref(false)
const error = ref('')
const command = ref<Command | null>(null)
const detail = ref<Row | null>(null)
const reader = ref<InstanceType<typeof QuoteReader> | null>(null)
let recognised = false
const route = useRoute()
const supplierField = (key = 'supplier', label = '供应商') => remote(key, label, '/business/partners/', {
  remoteParams: { is_active: true },
  remoteFilter: (p: Row) => p.kind !== 'customer',
  remoteLabel: (p: Row) => `${p.code} · ${p.name}`,
})

async function load() {
  loading.value = true
  error.value = ''
  try {
    list.value = await read('/business/inquiries/', { ...(props.projectId ? { project: props.projectId } : {}), ...(status.value ? { status: status.value } : {}) })
  } catch (e) { error.value = message(e) }
  finally { loading.value = false }
}
async function open(id: number) {
  try { detail.value = await read(`/business/inquiries/${id}/`) }
  catch (e) { ElMessage.error(message(e)) }
}
function create() {
  command.value = {
    title: '新建询价单', path: '/business/inquiries/', submitLabel: '创建询价单',
    notice: { type: 'info', text: '列出要询价的物料和数量，创建后逐家登记供应商报价。按 BOM 缺料询价时，定标生成的采购单会关联原 BOM 行。' },
    fields: [project(), t('title', '询价标题'), { ...date('due_date', '要求交期'), optional: true }, { ...t('note', '说明'), optional: true }, rows('lines', '询价物料', [item(), { ...qty, numeric: { scale: 3, min: 0.001 } }])],
    initial: { project: props.projectId, lines: [{}] },
    prepare: data => ({ project: data.project, title: data.title, ...(data.due_date ? { due_date: data.due_date } : {}), note: data.note || '', lines: ((data.lines || []) as Row[]).map(line => ({ item: line.item, quantity: line.quantity })) }),
  }
}
// notice：从报价单识别出来时的提示；这时 supplier 带着识别结果（单价、交期、说明和报价单原价）。
function quote(supplier?: Row, notice?: string) {
  const current = detail.value
  if (!current) return
  recognised = !!notice
  command.value = {
    title: notice ? `核对识别的报价 · ${supplier?.name}` : supplier ? `修改报价 · ${supplier.name}` : '登记供应商报价', path: `/business/inquiries/${current.id}/quote/`, submitLabel: '保存报价',
    notice: notice ? { type: 'warning', text: notice } : { type: 'info', text: '按供应商报价单逐行填写含税单价；同一家再次登记会替换原报价。单价留空表示这一行未报价。' },
    fields: [
      supplier ? { ...t('supplier_name', '供应商'), readonly: true, displayOnly: true } : supplierField(),
      { key: 'lead_days', label: '交货周期（天）', optional: true, numeric: { scale: 0, min: 0, max: 365 } },
      { ...t('note', '报价说明'), optional: true },
      { ...rows('lines', '报价明细', [{ key: 'line', label: '行', hidden: true }, { ...t('label', '物料'), readonly: true, displayOnly: true }, { ...t('unit_price', '含税单价（元）'), optional: true, numeric: { scale: UNIT_PRICE_SCALE, min: 0 } }]), readonly: true },
    ],
    initial: {
      supplier: supplier?.supplier, supplier_name: supplier?.name, lead_days: supplier?.lead_days ?? '', note: supplier?.note || '',
      lines: (current.lines as Row[]).map(line => ({ line: line.id, label: `${line.item_code} · ${line.item_name} × ${line.quantity}${line.unit || ''}${supplier?.originals?.[String(line.id)] ? `（报价单原价 ${supplier.originals[String(line.id)]}）` : ''}`, unit_price: supplier?.prices?.[String(line.id)] ?? '' })),
    },
    prepare: data => ({ supplier: supplier?.supplier ?? data.supplier, ...(data.lead_days !== '' && data.lead_days != null ? { lead_days: data.lead_days } : {}), note: data.note || '', lines: ((data.lines || []) as Row[]).map(line => ({ line: line.line, unit_price: line.unit_price })) }),
  }
}
function award(supplier: Row) {
  const current = detail.value
  if (!current) return
  const lowest = current.lowest === supplier.supplier
  command.value = {
    title: `定标 · ${supplier.name}`, path: `/business/inquiries/${current.id}/award/`, submitLabel: '定标并生成采购草稿',
    notice: { type: lowest ? 'info' : 'warning', text: `${lowest ? '这家是报全明细中的最低价。' : '这家不是最低报价，请写明定标原因（交期、质量、售后等）。'}定标后按其报价生成采购草稿，仍需提交审批。合计 ¥${money(supplier.total)}。` },
    fields: [{ ...date('due_date', '要求交期') }, { ...t('reason', '定标原因'), type: 'textarea', optional: lowest }],
    initial: { due_date: current.due_date || '' },
    prepare: data => ({ supplier: supplier.supplier, due_date: data.due_date, ...(data.reason ? { reason: data.reason } : {}) }),
  }
}
function cancel() {
  const current = detail.value
  if (!current) return
  command.value = { title: '取消询价', path: `/business/inquiries/${current.id}/cancel/`, fields: [{ ...t('reason', '取消原因'), type: 'textarea' }] }
}
async function saved(result: Row) {
  command.value = null
  if (recognised) await reader.value?.finish()
  recognised = false
  if (result?.purchase) ElMessage.success('已生成采购草稿，请到采购订单提交审批。')
  emit('changed')
  await load()
  const id = detail.value?.id ?? result?.id
  if (id) await open(Number(id))
}
const suppliers = computed(() => (detail.value?.suppliers || []) as Row[])
const priceOf = (supplier: Row, line: Row) => supplier.prices?.[String(line.id)]
watch(() => [props.projectId, props.revision], load)
watch(status, load)
onMounted(load)
// 从收件目录过来时直接打开对应的询价单。
watch(() => route?.query.inquiry, id => { if (Number(id)) void open(Number(id)) }, { immediate: true })
</script>

<template>
  <section class="panel" aria-label="询价比价">
    <header class="panel-heading">
      <div>
        <h2>询价比价</h2>
        <p class="muted">同一批物料向多家供应商询价，比价表标出最低价并显示供应商评级；定标后按报价生成采购草稿，比价依据留档备查。</p>
      </div>
      <div class="toolbar">
        <select v-model="status" aria-label="询价状态"><option value="open">询价中</option><option value="awarded">已定标</option><option value="cancelled">已取消</option><option value="">全部</option></select>
        <el-button :loading="loading" @click="load">刷新</el-button>
        <el-button v-if="purchasing()" type="primary" @click="create">新建询价</el-button>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <BusinessTable label="询价单列表" :data="list" stripe>
      <el-table-column label="询价单" width="110"><template #default="{ row }"><el-button text type="primary" @click="open(row.id)">{{ row.code }}</el-button></template></el-table-column>
      <el-table-column prop="title" label="标题" min-width="160" show-overflow-tooltip />
      <el-table-column prop="project_label" label="项目" min-width="160" show-overflow-tooltip />
      <el-table-column prop="kind_label" label="类别" width="80" />
      <el-table-column prop="status_label" label="状态" width="80" />
      <el-table-column prop="quotes" label="报价家数" width="86" align="right" />
      <el-table-column label="定标" min-width="150"><template #default="{ row }">{{ row.supplier_name ? `${row.supplier_name} · ${row.purchase_code}` : '—' }}</template></el-table-column>
    </BusinessTable>
    <p v-if="!loading && !list.length" class="muted">没有询价单。</p>
    <el-dialog :model-value="Boolean(detail)" :title="detail ? `${detail.code} · ${detail.title}` : ''" width="min(1000px, 96vw)" @close="detail = null">
      <template v-if="detail">
        <p class="muted">{{ detail.project_label }} · {{ detail.kind_label }} · {{ detail.status_label }}{{ detail.due_date ? ` · 要求交期 ${detail.due_date}` : '' }}{{ detail.purchase_code ? ` · 已定标 ${detail.supplier_name}，采购单 ${detail.purchase_code}（${detail.award_reason}）` : '' }}</p>
        <QuoteReader v-if="detail.can_edit" ref="reader" :key="detail.id" :inquiry-id="detail.id" @fill="quote" />
        <div class="compare-wrap">
          <table class="compare" aria-label="比价表">
            <thead>
              <tr><th>物料</th><th>数量</th><th v-for="supplier in suppliers" :key="supplier.supplier" :class="{ lowest: detail.lowest === supplier.supplier }">{{ supplier.name }}<small>{{ supplier.rating?.grade ? `评级 ${supplier.rating.grade}` : supplier.rating ? `参考分 ${supplier.rating.score}` : '暂无评分' }}{{ supplier.lead_days != null ? ` · ${supplier.lead_days} 天` : '' }}</small></th></tr>
            </thead>
            <tbody>
              <tr v-for="line in detail.lines" :key="line.id">
                <td>{{ line.item_code }} · {{ line.item_name }}<small v-if="line.assembly_unit">{{ line.assembly_unit }}</small></td>
                <td>{{ line.quantity }} {{ line.unit }}</td>
                <td v-for="supplier in suppliers" :key="supplier.supplier" :class="{ best: line.lowest_supplier === supplier.supplier }">{{ priceOf(supplier, line) ? `¥${money(priceOf(supplier, line))}` : '未报' }}<small v-if="supplier.agreement_items.includes(line.id)">有协议价</small></td>
              </tr>
              <tr class="total-row">
                <td colspan="2">合计</td>
                <td v-for="supplier in suppliers" :key="supplier.supplier" :class="{ lowest: detail.lowest === supplier.supplier }">¥{{ money(supplier.total) }}{{ supplier.complete ? '' : '（未报全）' }}
                  <div v-if="detail.can_edit" class="cell-actions"><el-button text size="small" @click="quote(supplier)">改报价</el-button><el-button text size="small" type="primary" :disabled="!supplier.complete" @click="award(supplier)">定标</el-button></div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="!suppliers.length" class="muted">还没有报价，点「登记报价」录入第一家。</p>
      </template>
      <template #footer>
        <el-button @click="detail = null">关闭</el-button>
        <template v-if="detail?.can_edit"><el-button @click="cancel">取消询价</el-button><el-button type="primary" @click="quote()">登记报价</el-button></template>
      </template>
    </el-dialog>
    <ActionDialog :command="command" @close="command = null" @saved="saved" />
  </section>
</template>

<style scoped>
.compare-wrap { overflow-x: auto; }
.compare { width: 100%; border-collapse: collapse; font-size: 13px; }
.compare th, .compare td { border: 1px solid var(--surface-border, #e5e7eb); padding: 6px 10px; text-align: left; vertical-align: top; white-space: nowrap; }
.compare th small, .compare td small { display: block; color: var(--mute, #6b7280); font-weight: 400; font-size: 12px; }
.compare .best { color: var(--el-color-success); font-weight: 600; }
.compare .lowest { background: var(--el-color-success-light-9, #f0f9eb); }
.total-row td { font-weight: 600; }
.cell-actions { margin-top: 4px; }
</style>
