<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'
import AmountSwitch from './AmountSwitch.vue'
import ApprovalFlowDesigner, { type FlowConfig, type FlowMeta } from './ApprovalFlowDesigner.vue'
import SettingRow from './SettingRow.vue'

// 审批与管控规则：总经理审批金额、二级审批金额线、付款前发票校验、长周期件预留、审付分离、重要改动、代缴流水识别关键词。管理员和总经理修改，采购和财务可查看。
const form = ref<Row | null>(null)
const saving = ref(false)
// 载入时的样子，用来判断有没有改过；version 让开关按载入的值重新显示。
const before = ref('')
const version = ref(0)
const dirty = computed(() => !!form.value && JSON.stringify(form.value) !== before.value)
// 一个人就能改掉的重要事项，勾选后要总经理批准，批准后自动生效。
const changes = [
  ['boss_people', '调薪、年假额度和调休调账', '人事或财务改谁的都要批，包括自己的。'],
  ['boss_due_date', '应收到期日往后延', '包括合同延期顺延、更正发货日期，以及撤销发货或验收后重新起算。提前不用批。'],
  ['boss_price_agreement', '新增协议价', ''],
  ['boss_budget', '调高项目预算', '第一次设预算和调低不用批。'],
  ['boss_reversal', '冲销收付款、作废发票和流水', '包括收件目录的整份撤销。'],
  ['boss_admin', '管理员的重要操作', '解锁月份、删除和清空数据、恢复备份、给人加审批或财务岗位、改总经理账号、改这一页。先给总经理绑定企业微信，密码被重设时才收得到提醒。'],
] as const
const error = ref('')
// 社保、公积金、个税代缴的识别关键词：页面上用顿号分隔编辑，保存时后端拆分去重。
const parts = [
  { key: 'social_security', label: '社保' },
  { key: 'housing_fund', label: '公积金' },
  { key: 'income_tax', label: '个税' },
]
const flowMeta = ref<FlowMeta[]>([])
function toForm(data: Row): Row {
  const words = (data.remittance_keywords || {}) as Record<string, string[]>
  const flows = (data.approval_flows || {}) as Record<string, FlowConfig>
  return {
    ...data,
    second_approval_amount: data.second_approval_amount ?? '',
    boss_purchase_amount: data.boss_purchase_amount ?? '',
    boss_payment_amount: data.boss_payment_amount ?? '',
    boss_sale_amount: data.boss_sale_amount ?? '',
    boss_sale_margin: data.boss_sale_margin ?? '',
    stock_review_amount: data.stock_review_amount ?? '',
    payment_separation_amount: data.payment_separation_amount ?? '',
    approval_flows: JSON.parse(JSON.stringify(flows)),
    keywords: Object.fromEntries(parts.map(part => [part.key, (words[part.key] || []).join('、')])),
  }
}
function show(data: Row) {
  flowMeta.value = Array.isArray(data.flow_meta) ? (data.flow_meta as FlowMeta[]) : []
  form.value = toForm(data)
  before.value = JSON.stringify(form.value)
  version.value++
}
function undo() {
  form.value = JSON.parse(before.value)
  version.value++
}
async function load() {
  error.value = ''
  try {
    const data = await read('/business/procurement-rules/')
    show(data)
  } catch (e) { error.value = message(e) }
}
async function save() {
  if (!form.value) return
  saving.value = true
  try {
    const { boss_purchase_amount, boss_purchase_days, boss_payment_amount, boss_sale_amount, boss_sale_margin, boss_overdue_ship, stock_review_amount, verify_new_accounts, second_approval_amount, invoice_match, invoice_tolerance, reserve_lead_days, payment_separation_amount, keywords, approval_flows } = form.value
    const switches = Object.fromEntries(changes.map(([key]) => [key, Boolean(form.value![key])]))
    const saved = await write('/business/procurement-rules/', { boss_purchase_amount, boss_purchase_days, boss_payment_amount, boss_sale_amount, boss_sale_margin, boss_overdue_ship, stock_review_amount, verify_new_accounts, ...switches, second_approval_amount, invoice_match, invoice_tolerance, reserve_lead_days, payment_separation_amount, remittance_keywords: keywords, approval_flows }, requestKey())
    show(saved)
    ElMessage.success('规则已保存。')
  } catch (e) { ElMessage.error(message(e)) }
  finally { saving.value = false }
}
const opened = computed(() => changes.filter(([key]) => form.value?.[key]).length)
onMounted(load)
</script>

<template>
  <section class="settings-page" aria-label="审批与管控规则">
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <form v-if="form" :key="version" class="settings-page" @submit.prevent="save">
      <p class="muted rules-lead">打开要用的，填上金额，保存后对新的单据生效。{{ form.editable ? '' : '仅管理员和总经理可修改。' }}</p>

      <ApprovalFlowDesigner
        v-if="flowMeta.length"
        v-model="form.approval_flows"
        :meta="flowMeta"
        :editable="Boolean(form.editable)"
      />

      <section class="panel">
        <h2>要总经理批准</h2>
        <p class="settings-lead">别人批准后还要总经理点头；总经理自己办的不用再批。</p>
        <SettingRow title="采购超过" note="按采购单含税合计" help="其他人批准后，还要总经理批准才能下单。正好等于不算超过。">
          <AmountSwitch v-model="form.boss_purchase_amount" label="采购总经理审批金额" unit="元" :disabled="!form.editable" />
        </SettingRow>
        <SettingRow v-if="form.boss_purchase_amount !== ''" title="小单合起来算" note="同一供应商在这几天内的单加在一起，防止拆单" help="合计超过上面的金额也要总经理批。常用供应商下单多的，把天数改短；填 0 只看单张。">
          <input v-model="form.boss_purchase_days" :disabled="!form.editable" inputmode="numeric" aria-label="同一供应商合并计算天数" /><span>天</span>
        </SettingRow>
        <SettingRow title="付款超过" note="货款、报销、公司费用、退客户款、借款和押金" help="总经理批准后才能登记付款。总经理批过的采购单，付款不超过批准金额的不用再批。工资走工资表审批。系统里只是登记付款，拦不住网银转账。">
          <AmountSwitch v-model="form.boss_payment_amount" label="付款总经理审批金额" unit="元" :disabled="!form.editable" />
        </SettingRow>
        <SettingRow title="合同超过" note="批准后才能签约">
          <AmountSwitch v-model="form.boss_sale_amount" label="签约总经理审批金额" unit="元" :disabled="!form.editable" />
        </SettingRow>
        <SettingRow title="毛利低于" note="没填成本测算的也要批" help="按报价测算的毛利率。填 0 表示低于成本才要批。">
          <AmountSwitch v-model="form.boss_sale_margin" label="签约最低毛利率" unit="%" :disabled="!form.editable" />
        </SettingRow>
        <SettingRow title="客户欠款时发货" note="有逾期没收的款，要总经理放行" help="由项目经理申请，放行一次管一次发货。关掉就只提示，不拦。">
          <input v-model="form.boss_overdue_ship" class="switch" type="checkbox" role="switch" :disabled="!form.editable" aria-label="客户欠款时发货" />
        </SettingRow>
        <details class="settings-fold" aria-label="重要改动">
          <summary>重要改动<small>已打开 {{ opened }} / {{ changes.length }}</small></summary>
          <p class="settings-lead">改动先存成申请，总经理批准后自动生效。删除、清空、恢复备份和整份撤销，批准后要在 24 小时内再操作一次。</p>
          <SettingRow v-for="[key, label, hint] in changes" :key="key" :title="label" :note="hint">
            <input v-model="form[key]" class="switch" type="checkbox" role="switch" :disabled="!form.editable" :aria-label="label" />
          </SettingRow>
        </details>
      </section>

      <section class="panel">
        <h2>两个人互相核对</h2>
        <p class="settings-lead">同一件事不让一个人从头办到尾。</p>
        <SettingRow title="采购要两个人批" note="达到这个金额，由另一位经理再批一次" help="第一位审批人批准后单据仍是“待批准”，须另一位经理或总经理终审。">
          <AmountSwitch v-model="form.second_approval_amount" label="二级审批金额线" unit="元" :disabled="!form.editable" />
        </SettingRow>
        <SettingRow title="批准的人不能付款" note="达到这个金额，由另一位财务登记" help="采购单或报销单金额达到时，批准过它的人不能再登记付款或核付。">
          <AmountSwitch v-model="form.payment_separation_amount" label="审付分离金额" unit="元" :disabled="!form.editable" />
        </SettingRow>
        <SettingRow title="库存差异要经理办" note="盘点、登记实物、旧版报废超过这个金额" help="由经理或总经理办理。启用后经理也能盘点，盘点人不能审核自己的盘点单。">
          <AmountSwitch v-model="form.stock_review_amount" label="库存差异审核金额" unit="元" :disabled="!form.editable" />
        </SettingRow>
        <SettingRow title="新供应商的收款账号要核实" note="由另一位财务核实后才生效" help="修改已有账号一直要核实；打开后，新建供应商时填的账号也要核实。">
          <input v-model="form.verify_new_accounts" class="switch" type="checkbox" role="switch" :disabled="!form.editable" aria-label="新供应商收款账号" />
        </SettingRow>
      </section>

      <section class="panel">
        <h2>付款和备料</h2>
        <SettingRow title="付款前核对发票" note="对照采购、收货、发票和已付金额" help="选“拦截”时，付款不能超过已开票金额加容差；预付款不受限。">
          <select v-model="form.invoice_match" :disabled="!form.editable" aria-label="付款前发票校验"><option v-for="(label, value) in form.match_modes" :key="value" :value="value">{{ label }}</option></select>
        </SettingRow>
        <SettingRow v-if="form.invoice_match !== 'off'" title="允许的尾差" note="四舍五入造成的差额">
          <input v-model="form.invoice_tolerance" :disabled="!form.editable" inputmode="decimal" aria-label="发票容差" /><span>元</span>
        </SettingRow>
        <SettingRow title="长周期物料留给原项目" note="采购周期不少于这个天数的，不能随便挪用" help="其他项目已到货的部分，只能由采购经理或经理挪用。">
          <AmountSwitch v-model="form.reserve_lead_days" label="长周期件预留天数" unit="天" off="0" integer :disabled="!form.editable" />
        </SettingRow>
        <details class="settings-fold">
          <summary>社保、公积金、个税流水怎么认<small>一般不用改</small></summary>
          <p class="settings-lead">银行出账的对方户名或摘要含这些词，且金额正好等于某张已发工资表的待核销合计时，提示财务核销。用顿号分隔，留空就不识别。</p>
          <SettingRow v-for="part in parts" :key="part.key" class="stack" :title="part.label">
            <input v-model="form.keywords[part.key]" class="rules-words" :disabled="!form.editable" :aria-label="`${part.label}代缴流水关键词`" />
          </SettingRow>
        </details>
      </section>

      <div v-if="form.editable && dirty" class="settings-save" role="status"><span>有改动还没保存</span><el-button :disabled="saving" @click="undo">撤销</el-button><el-button type="primary" native-type="submit" :loading="saving">保存</el-button></div>
    </form>
  </section>
</template>

<style scoped>
.rules-lead { margin: 0; }
.setting-control input.rules-words { width: min(420px, 100%); text-align: left; }
</style>
