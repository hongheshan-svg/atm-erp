<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

// 审批与管控规则：总经理审批金额、二级审批金额线、付款前发票校验、长周期件预留、审付分离、重要改动、代缴流水识别关键词。管理员和总经理修改，采购和财务可查看。
const form = ref<Row | null>(null)
const saving = ref(false)
// 一个人就能改掉的重要事项，勾选后要总经理批准，批准后自动生效。
const changes = [
  ['boss_people', '调薪、年假额度和调休调账', '人事或财务改谁的都要批，包括自己的。'],
  ['boss_due_date', '应收到期日往后延', '包括调整到期日、合同延期顺延和更正发货日期。提前不用批。'],
  ['boss_price_agreement', '新增协议价', ''],
  ['boss_budget', '调高项目预算', '第一次设预算和调低不用批。'],
  ['boss_reversal', '冲销收付款、作废发票和流水', '包括收件目录的整份撤销。'],
  ['boss_admin', '管理员的重要操作', '解锁月份、删除和清空数据、恢复备份、给人加审批或财务岗位、改总经理账号、改这一页的审批规则。启用前请先给总经理绑定企业微信，密码被重设时才收得到提醒。'],
] as const
const error = ref('')
// 社保、公积金、个税代缴的识别关键词：页面上用顿号分隔编辑，保存时后端拆分去重。
const parts = [
  { key: 'social_security', label: '社保' },
  { key: 'housing_fund', label: '公积金' },
  { key: 'income_tax', label: '个税' },
]
function toForm(data: Row): Row {
  const words = (data.remittance_keywords || {}) as Record<string, string[]>
  return {
    ...data,
    second_approval_amount: data.second_approval_amount ?? '',
    boss_purchase_amount: data.boss_purchase_amount ?? '',
    boss_payment_amount: data.boss_payment_amount ?? '',
    boss_sale_amount: data.boss_sale_amount ?? '',
    boss_sale_margin: data.boss_sale_margin ?? '',
    stock_review_amount: data.stock_review_amount ?? '',
    payment_separation_amount: data.payment_separation_amount ?? '',
    keywords: Object.fromEntries(parts.map(part => [part.key, (words[part.key] || []).join('、')])),
  }
}
async function load() {
  error.value = ''
  try {
    const data = await read('/business/procurement-rules/')
    form.value = toForm(data)
  } catch (e) { error.value = message(e) }
}
async function save() {
  if (!form.value) return
  saving.value = true
  try {
    const { boss_purchase_amount, boss_purchase_days, boss_payment_amount, boss_sale_amount, boss_sale_margin, boss_overdue_ship, stock_review_amount, verify_new_accounts, second_approval_amount, invoice_match, invoice_tolerance, reserve_lead_days, payment_separation_amount, keywords } = form.value
    const switches = Object.fromEntries(changes.map(([key]) => [key, Boolean(form.value![key])]))
    const saved = await write('/business/procurement-rules/', { boss_purchase_amount, boss_purchase_days, boss_payment_amount, boss_sale_amount, boss_sale_margin, boss_overdue_ship, stock_review_amount, verify_new_accounts, ...switches, second_approval_amount, invoice_match, invoice_tolerance, reserve_lead_days, payment_separation_amount, remittance_keywords: keywords }, requestKey())
    form.value = toForm(saved)
    ElMessage.success('规则已保存。')
  } catch (e) { ElMessage.error(message(e)) }
  finally { saving.value = false }
}
onMounted(load)
</script>

<template>
  <section class="panel" aria-label="审批与管控规则">
    <header class="panel-heading"><div><h2>审批与管控规则</h2><p class="muted">保存后对之后的审批、付款和领料生效，修改留审计。{{ form && !form.editable ? '仅管理员和总经理可修改。' : '' }}</p></div></header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <form v-if="form" class="rules" @submit.prevent="save">
      <label><span>总经理审批：采购超过（元）</span><input v-model="form.boss_purchase_amount" :disabled="!form.editable" inputmode="decimal" placeholder="留空为不启用" aria-label="采购总经理审批金额" /><small>采购单含税合计超过该金额：其他人批准后还要总经理批准才能下单；总经理可以直接批。正好等于不算超过。</small></label>
      <label><span>同一供应商合并计算（天）</span><input v-model="form.boss_purchase_days" :disabled="!form.editable" inputmode="numeric" aria-label="同一供应商合并计算天数" /><small>前后这么多天内给同一供应商下的小单合起来算，超过上面的金额也要总经理批，防止拆单。常用供应商下单多的，把天数改短；0 为只看单张。</small></label>
      <label><span>总经理审批：付款超过（元）</span><input v-model="form.boss_payment_amount" :disabled="!form.editable" inputmode="decimal" placeholder="留空为不启用" aria-label="付款总经理审批金额" /><small>货款、退客户款、项目费用、员工报销、公司日常费用、员工借款和押金超过该金额：总经理批准后才能登记付款。总经理批过的采购单，付款不超过批准金额的不用再批。工资走工资表审批。</small></label>
      <label><span>总经理审批：合同超过（元）</span><input v-model="form.boss_sale_amount" :disabled="!form.editable" inputmode="decimal" placeholder="留空为不启用" aria-label="签约总经理审批金额" /><small>报价超过该金额，总经理批准后才能签约。总经理自己签约不用再批。</small></label>
      <label><span>总经理审批：毛利低于（%）</span><input v-model="form.boss_sale_margin" :disabled="!form.editable" inputmode="decimal" placeholder="留空为不启用" aria-label="签约最低毛利率" /><small>按报价测算的毛利率低于该比例，或没有填成本测算的，总经理批准后才能签约。填 0 表示低于成本才要批。</small></label>
      <label><span>客户欠款时发货</span><select v-model="form.boss_overdue_ship" :disabled="!form.editable" aria-label="客户欠款时发货"><option :value="false">只提示，不拦</option><option :value="true">要总经理放行</option></select><small>项目有逾期没收的款时，由项目经理申请、总经理放行后才能登记发货；放行一次管一次发货。</small></label>
      <label><span>库存差异审核（元）</span><input v-model="form.stock_review_amount" :disabled="!form.editable" inputmode="decimal" placeholder="留空为不启用" aria-label="库存差异审核金额" /><small>盘点、登记实物或旧版报废涉及的库存金额超过该金额，由经理或总经理办理。启用后，经理也能盘点，盘点人不能审核自己的盘点单。</small></label>
      <label><span>新供应商收款账号</span><select v-model="form.verify_new_accounts" :disabled="!form.editable" aria-label="新供应商收款账号"><option :value="false">填了就生效</option><option :value="true">另一位财务核实后生效</option></select><small>修改已有账号一直要核实；选第二项后，新建供应商时填的账号也要核实。</small></label>
      <fieldset>
        <legend>这些改动要总经理批准</legend>
        <p class="muted">勾选后，改动先存成申请，总经理批准才生效，申请人不用再填。删除、清空、恢复备份和整份撤销，批准后要在 24 小时内再操作一次。总经理自己办理不用批。</p>
        <label v-for="[key, label, hint] in changes" :key="key" class="switch"><input v-model="form[key]" type="checkbox" :disabled="!form.editable" /><span>{{ label }}<small v-if="hint">{{ hint }}</small></span></label>
      </fieldset>
      <label><span>二级审批金额线（元）</span><input v-model="form.second_approval_amount" :disabled="!form.editable" inputmode="decimal" placeholder="留空为不启用" aria-label="二级审批金额线" /><small>采购单含税合计达到该金额：第一位审批人批准后仍待批准，须另一位经理（或管理员）终审。</small></label>
      <label><span>审付分离金额（元）</span><input v-model="form.payment_separation_amount" :disabled="!form.editable" inputmode="decimal" placeholder="留空为不启用" aria-label="审付分离金额" /><small>采购单或报销单金额达到该金额：批准过它的人不能再登记付款或核付，须由另一位财务人员办理。</small></label>
      <label v-for="part in parts" :key="part.key"><span>{{ part.label }}代缴流水关键词</span><input v-model="form.keywords[part.key]" :disabled="!form.editable" :placeholder="`用顿号分隔；留空为不识别${part.label}`" :aria-label="`${part.label}代缴流水关键词`" /><small>银行出账的对方户名或摘要含这些词，且金额正好等于某张已发工资表的{{ part.label }}待核销合计（单位加个人）时，给出核销建议，财务确认后入账。</small></label>
      <label><span>付款前发票校验</span><select v-model="form.invoice_match" :disabled="!form.editable" aria-label="付款前发票校验"><option v-for="(label, value) in form.match_modes" :key="value" :value="value">{{ label }}</option></select><small>结算付款对账时对照采购、收货、发票、已付（三单匹配）。「拦截」时付款不超过已开票金额加容差，预付款不受限。</small></label>
      <label><span>发票容差（元）</span><input v-model="form.invoice_tolerance" :disabled="!form.editable" inputmode="decimal" aria-label="发票容差" /><small>尾差、四舍五入允许的差额。</small></label>
      <label><span>长周期件预留（天）</span><input v-model.number="form.reserve_lead_days" :disabled="!form.editable" inputmode="numeric" aria-label="长周期件预留天数" /><small>物料采购周期不少于该天数时，其他项目已到货的部分只能由采购经理或经理挪用；0 为不启用。</small></label>
      <div v-if="form.editable"><el-button type="primary" native-type="submit" :loading="saving">保存规则</el-button></div>
    </form>
  </section>
</template>

<style scoped>
.rules { display: grid; gap: 14px; max-width: 720px; }
.rules label { display: grid; grid-template-columns: 180px minmax(0, 260px); gap: 4px 12px; align-items: center; }
.rules small { grid-column: 2 / span 1; color: var(--mute, #6b7280); font-size: 12px; }
.rules fieldset { margin: 0; padding: 12px; border: 1px solid var(--brand-line); border-radius: 8px; }
.rules legend { padding: 0 4px; font-weight: 600; }
.rules .switch { grid-template-columns: 20px minmax(0, 1fr); align-items: start; margin-top: 10px; }
.rules .switch input { width: 16px; height: 16px; margin: 3px 0 0; }
.rules .switch small { display: block; }
@media (max-width: 600px) { .rules label:not(.switch) { grid-template-columns: 1fr; } .rules small { grid-column: 1; } }
</style>
