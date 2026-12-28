<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { purchaseLineCents } from '../bom-purchase'
import { fromScaled, MONEY_SCALE } from '../utils/decimal'
import { money } from '../utils/money'
import { quantityText as qty } from '../utils/quantity'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'
import RemoteSelect from './RemoteSelect.vue'
import BusinessTable from './BusinessTable.vue'

const emit = defineEmits<{ saved: [] }>()

const templates = ref<Row[]>([])
const pickedTemplates = ref<{ template: number; name: string; sets: string }[]>([])
const pickedProjects = ref<{ project: number | string; multiplier: string }[]>([])
const targetSale = ref<number | string | undefined>(undefined)
const laborCost = ref('0')
const expenseCost = ref('0')
const targetMargin = ref('30')

const loading = ref(false)
const saving = ref(false)
const error = ref('')
const result = ref<Row | null>(null)
const editableLines = ref<Row[]>([])

onMounted(async () => {
  try {
    const res = await read('/business/unit-templates/', { active_only: 'true' })
    templates.value = (res.results || []) as Row[]
  } catch {
    templates.value = []
  }
})

function addTemplate(tpl: Row) {
  const id = Number(tpl.id)
  if (pickedTemplates.value.some(t => t.template === id)) return
  pickedTemplates.value.push({ template: id, name: String(tpl.name), sets: '1' })
}

function removeTemplate(index: number) {
  pickedTemplates.value.splice(index, 1)
}

function addProjectRef() {
  pickedProjects.value.push({ project: '', multiplier: '1' })
}

function removeProjectRef(index: number) {
  pickedProjects.value.splice(index, 1)
}

function lineAmount(row: Row) {
  const cents = purchaseLineCents(row.quantity, row.unit_price)
  return cents == null ? '—' : money(fromScaled(cents, MONEY_SCALE), { currency: true })
}

const liveMaterialsTotal = computed(() => fromScaled(
  editableLines.value.reduce((sum, row) => sum + (purchaseLineCents(row.quantity, row.unit_price) ?? 0n), 0n),
  MONEY_SCALE,
))

const liveTotalCost = computed(() => Number(liveMaterialsTotal.value) + Number(laborCost.value || 0) + Number(expenseCost.value || 0))

const liveSuggestedQuote = computed(() => {
  const m = Number(targetMargin.value || 0)
  if (liveTotalCost.value <= 0 || m >= 95 || m < 0) return 0
  return liveTotalCost.value / (1 - m / 100)
})

const liveUnpriced = computed(() => editableLines.value.filter(row => row.unit_price === '' || row.unit_price == null).length)

async function runRollup() {
  if (loading.value) return
  error.value = ''
  const validProjects = pickedProjects.value.filter(p => Boolean(p.project))
  if (!pickedTemplates.value.length && !validProjects.length) {
    error.value = '请至少选择一个标准单元模板或历史参考项目。'
    return
  }
  loading.value = true
  try {
    const res = await write(
      '/business/sales/estimate-rollup/',
      {
        unit_templates: pickedTemplates.value.map(t => ({ template: t.template, sets: t.sets || '1' })),
        source_projects: validProjects.map(p => ({ project: p.project, multiplier: p.multiplier || '1' })),
        labor_cost: laborCost.value || '0',
        expense_cost: expenseCost.value || '0',
        target_margin_pct: targetMargin.value || '30',
      },
      requestKey(),
    )
    result.value = res
    editableLines.value = ((res.lines || []) as Row[]).map(row => ({ ...row, unit_price: row.unit_price ?? '' }))
  } catch (e) {
    error.value = message(e)
  } finally {
    loading.value = false
  }
}

async function saveToSale() {
  if (!targetSale.value || !editableLines.value.length || saving.value) return
  saving.value = true
  error.value = ''
  try {
    const res = await write(
      `/business/sales/${targetSale.value}/save-estimate-bom/`,
      {
        estimate_labor: laborCost.value || '0',
        estimate_expenses: expenseCost.value || '0',
        lines: editableLines.value.map(row => ({
          item: row.item,
          assembly_unit: row.assembly_unit || '',
          quantity: row.quantity,
          unit_price: row.unit_price === '' ? null : row.unit_price,
          price_source: row.price_source || 'manual',
        })),
      },
      requestKey(),
    )
    ElMessage.success(`已将 ${res.line_count} 行估算 BOM 写入报价测算（材料测算 ¥ ${res.estimate_materials}）。`)
    emit('saved')
  } catch (e) {
    error.value = message(e)
  } finally {
    saving.value = false
  }
}

const sourceTagType = (src: string) =>
  src === 'agreement' ? 'success' : src === 'last_purchase' ? 'primary' : src === 'stock_avg' ? 'info' : src === 'unpriced' ? 'warning' : 'info'
</script>
<template>
  <section class="rollup-panel" aria-label="报价成本卷算">
    <p class="muted" style="margin: 0">
      售前报价阶段可组合「标准单元模板」或「历史相似项目 BOM」，系统自动按 <strong>协议价 → 最近采购价 → 库存均价</strong> 卷算材料参考成本，并按目标毛利率反推建议报价；写入销售单后签约即可一键导入项目首版 BOM。
    </p>

    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />

    <div class="panel rollup-builder">
      <div class="rollup-sources">
        <div>
          <h4>1. 选择标准单元积木</h4>
          <div v-if="templates.length" class="rollup-chips">
            <button v-for="tpl in templates" :key="tpl.id" type="button" class="rollup-chip" @click="addTemplate(tpl)">+ {{ tpl.name }}（{{ tpl.line_count }}行）</button>
          </div>
          <p v-else class="muted" style="font-size: 12px">暂无标准单元模板，可在项目 BOM 页「标准单元库」中沉淀。</p>
          <ul v-if="pickedTemplates.length" class="rollup-picked">
            <li v-for="(item, idx) in pickedTemplates" :key="item.template">
              <span>{{ item.name }}</span>
              <label>套数 <input v-model="item.sets" class="r-small-num" inputmode="decimal" :aria-label="`${item.name} 套数`" /></label>
              <el-button text size="small" @click="removeTemplate(idx)">移除</el-button>
            </li>
          </ul>
        </div>

        <div>
          <div class="rollup-subhead">
            <h4>2. 或引用历史相似项目 BOM</h4>
            <el-button size="small" @click="addProjectRef">+ 添加参考项目</el-button>
          </div>
          <ul v-if="pickedProjects.length" class="rollup-picked">
            <li v-for="(proj, idx) in pickedProjects" :key="idx">
              <RemoteSelect v-model="proj.project" path="/business/projects/" label="历史参考项目" />
              <label>倍数 <input v-model="proj.multiplier" class="r-small-num" inputmode="decimal" aria-label="参考项目倍数" /></label>
              <el-button text size="small" @click="removeProjectRef(idx)">移除</el-button>
            </li>
          </ul>
          <p v-else class="muted" style="font-size: 12px">可直接按历史项目整机 BOM 乘倍数卷算参考成本。</p>
        </div>
      </div>

      <div class="rollup-params">
        <label>预估人工（元）<input v-model="laborCost" inputmode="decimal" aria-label="预估人工" /></label>
        <label>预估费用（元）<input v-model="expenseCost" inputmode="decimal" aria-label="预估费用" /></label>
        <label>目标毛利率（%）<input v-model="targetMargin" inputmode="decimal" aria-label="目标毛利率" /></label>
        <el-button type="primary" :loading="loading" @click="runRollup">一键卷算成本</el-button>
      </div>
    </div>

    <template v-if="result">
      <div class="rollup-kpis" role="group" aria-label="卷算汇总">
        <div class="panel r-kpi"><span>参考材料成本</span><strong>{{ money(liveMaterialsTotal, { currency: true }) }}</strong><small>共 {{ editableLines.length }} 行 · 待询价 {{ liveUnpriced }} 行</small></div>
        <div class="panel r-kpi"><span>预估总成本</span><strong>{{ money(liveTotalCost.toFixed(2), { currency: true }) }}</strong><small>含人工 {{ money(laborCost, { currency: true }) }} + 费用 {{ money(expenseCost, { currency: true }) }}</small></div>
        <div class="panel r-kpi is-highlight"><span>建议含税报价（目标毛利 {{ targetMargin }}%）</span><strong>{{ money(liveSuggestedQuote.toFixed(2), { currency: true }) }}</strong><small>仅供参考，可结合商务策略调整</small></div>
      </div>

      <div class="panel rollup-save-bar">
        <label>关联销售单（需求中 / 已报价）<RemoteSelect v-model="targetSale" path="/business/sales/" :accept="row => ['draft', 'quoted'].includes(row.status)" label="目标销售单" /></label>
        <el-button type="primary" :loading="saving" :disabled="!targetSale || !editableLines.length" @click="saveToSale">写入销售报价测算与估算 BOM</el-button>
      </div>

      <div class="panel">
        <BusinessTable label="报价成本卷算明细" :data="editableLines" :numbered="true">
          <el-table-column label="物料" min-width="190">
            <template #default="{ row }">
              <strong>{{ row.item_name }}</strong>
              <small class="r-code">{{ [row.item_code, row.specification, row.brand].filter(Boolean).join(' · ') }}</small>
            </template>
          </el-table-column>
          <el-table-column prop="assembly_unit" label="单元" min-width="110" />
          <el-table-column label="数量" width="95" align="right">
            <template #default="{ row }">{{ qty(row.quantity) }} {{ row.unit }}</template>
          </el-table-column>
          <el-table-column label="价格来源" width="100">
            <template #default="{ row }"><el-tag size="small" :type="sourceTagType(row.price_source)">{{ row.price_source_label }}</el-tag></template>
          </el-table-column>
          <el-table-column label="参考单价（元）" width="135" align="right">
            <template #default="{ row }">
              <input v-model="row.unit_price" class="r-price-input" inputmode="decimal" :aria-label="`${row.item_code} 估算单价`" placeholder="待询价" @input="row.price_source = 'manual'; row.price_source_label = '手工核价'" />
            </template>
          </el-table-column>
          <el-table-column label="小计（元）" width="115" align="right">
            <template #default="{ row }">
              <strong>{{ lineAmount(row) }}</strong>
            </template>
          </el-table-column>
        </BusinessTable>
      </div>
    </template>
  </section>
</template>
<style scoped>
.rollup-panel { display: grid; gap: 12px; }
.rollup-builder { margin: 0; padding: 14px 16px; display: grid; gap: 14px; }
.rollup-sources { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
.rollup-sources h4 { margin: 0 0 8px; font-size: 14px; }
.rollup-subhead { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
.rollup-subhead h4 { margin: 0; }
.rollup-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
.rollup-chip { padding: 4px 10px; border: 1px solid var(--field-line); border-radius: 6px; background: var(--surface); color: var(--ink-2); font-size: 12px; cursor: pointer; }
.rollup-chip:hover { border-color: var(--brand-line); background: var(--brand-wash-2); }
.rollup-picked { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
.rollup-picked li { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 6px 8px; border: 1px solid var(--surface-border); border-radius: 6px; background: var(--surface); font-size: 12px; }
.rollup-picked li :deep(.remote-select) { flex: 1 1 220px; min-width: 180px; }
.rollup-picked li label { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.r-small-num { width: 68px; flex: none; min-height: 28px; padding: 2px 6px; text-align: right; }
.rollup-params { display: flex; flex-wrap: wrap; gap: 10px 14px; align-items: flex-end; padding-top: 10px; border-top: 1px solid var(--surface-border); }
.rollup-params label { display: grid; gap: 4px; font-size: 12px; min-width: 120px; }
.rollup-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
.r-kpi { margin: 0; padding: 12px 16px; display: grid; gap: 4px; }
.r-kpi span { font-size: 12px; color: var(--ink-4); }
.r-kpi strong { font-size: 20px; color: var(--brand-ink); font-variant-numeric: tabular-nums; }
.r-kpi.is-highlight { border-color: var(--brand-line); background: var(--brand-wash-2); }
.r-kpi small { font-size: 12px; color: var(--mute); }
.rollup-save-bar { margin: 0; padding: 12px 16px; display: flex; flex-wrap: wrap; gap: 12px; align-items: flex-end; }
.rollup-save-bar label { display: grid; gap: 5px; font-size: 13px; min-width: 260px; flex: 1 1 260px; max-width: 420px; }
.r-code { display: block; color: var(--mute); font-size: 12px; }
.r-price-input { width: 96px; min-height: 28px; padding: 2px 6px; text-align: right; font-variant-numeric: tabular-nums; }
@media (max-width: 820px) { .rollup-sources { grid-template-columns: 1fr; } }
</style>
