<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'
import SettingRow from './SettingRow.vue'

// 管理员决定哪些事在什么限额内不经人直接办，以及以谁的名义办；默认全部停用。
type Form = { enabled: boolean; actor: number | ''; options: Record<string, string | boolean> }
const rules = ref<Row[]>([])
const forms = ref<Record<string, Form>>({})
const gaps = ref<Row[]>([])
const activity = ref<Row>()
const error = ref('')
const saving = ref('')
const opened = ref('')
const chase = ref<Row[] | null>(null)
const checking = ref(false)
const filing = ref<Row | null>(null)
const groupInvoices = computed(() => forms.value.invoice_filing?.options.grouped === true)
const settledInvoices = computed(() => forms.value.invoice_filing?.options.settled === true)
const monthlyInvoices = computed(() => forms.value.invoice_filing?.options.monthly === true)
watch([groupInvoices, settledInvoices, monthlyInvoices], () => { filing.value = null })
async function previewFiling() {
  const grouped = groupInvoices.value
  const settled = settledInvoices.value
  const monthly = monthlyInvoices.value
  checking.value = true
  error.value = ''
  filing.value = null
  try {
    const result = await read('/business/auto-rules/', { preview: 'invoice_filing', ...(grouped ? { grouped: '1' } : {}), ...(settled ? { settled: '1' } : {}), ...(monthly ? { monthly: '1' } : {}) })
    if (opened.value === 'invoice_filing' && grouped === groupInvoices.value && settled === settledInvoices.value && monthly === monthlyInvoices.value) filing.value = result
  } catch (e) { error.value = message(e) }
  finally { checking.value = false }
}
async function previewChase() {
  checking.value = true
  error.value = ''
  chase.value = null
  try { chase.value = (await read('/business/auto-rules/', { preview: 'invoice' })).results }
  catch (e) { error.value = message(e) }
  finally { checking.value = false }
}

const fresh = (row: Row): Form => ({
  enabled: row.enabled, actor: row.actor ?? row.suggested ?? '',
  options: Object.fromEntries(row.options.map((option: Row) => [option.name, option.value])),
})
// 展开或收起都从已保存的值开始，没保存的改动不留着。
function open(rule: Row, show: boolean) {
  chase.value = null
  filing.value = null
  forms.value[rule.name] = fresh(rule)
  opened.value = show ? rule.name : ''
}
async function load() {
  error.value = ''
  try {
    const result = await read('/business/auto-rules/')
    rules.value = result.rules
    gaps.value = result.gaps || []
    activity.value = result.activity
    forms.value = Object.fromEntries(result.rules.map((row: Row) => [row.name, fresh(row)]))
  } catch (e) { error.value = message(e) }
}

// 打开时先选以谁的名义、核对限额，再点“启用”；关掉即时生效。
function flip(rule: Row, event: Event) {
  const box = event.target as HTMLInputElement
  box.checked = rule.enabled
  if (saving.value) return
  open(rule, !rule.enabled)
  if (rule.enabled) void save(rule, false)
}
async function save(rule: Row, enabled = true) {
  if (saving.value) return
  const form = forms.value[rule.name]!
  form.enabled = enabled
  saving.value = rule.name
  error.value = ''
  try {
    await write(`/business/auto-rules/${rule.name}/`, { enabled: form.enabled, actor: form.actor || null, options: form.options }, requestKey())
    if (rule.name === 'fund_review' && enabled) {
      ElMessage.success(form.options.history ? '已启用每日 AI 资金对账，包含历史未匹配记录。' : '已启用每日 AI 资金对账，仅分析启用后新增的资金记录。')
    } else {
      const history = rule.name === 'invoice_filing' && form.options.history
      ElMessage.success(history && enabled ? '已启用发票自动归单，包含历史未关联票。' : form.enabled ? `${rule.label}已启用，从现在起新来的才自动办。` : `${rule.label}已停用。`)
    }
    opened.value = ''
    await load()
  } catch (e) { error.value = message(e) } finally { saving.value = '' }
}

// 除管理员外只有一个人符合岗位的规则可以一次全开；有几个人可选的要管理员自己定。
const quick = computed(() => rules.value.filter(rule => !rule.enabled && rule.suggested))
async function enableAll() {
  const list = quick.value
  const lines = list.map(rule => `${rule.label}：${rule.candidates.find((person: Row) => person.id === rule.suggested)?.name}${rule.options.filter((o: Row) => o.kind !== 'bool').map((o: Row) => `，${o.label} ${o.value}`).join('')}`)
  try {
    await ElMessageBox.confirm(`将按默认限额启用：\n\n${lines.join('\n')}\n\n从现在起新来的才自动办。`, '一次启用', { customStyle: { whiteSpace: 'pre-line' }, confirmButtonText: '全部启用', cancelButtonText: '取消' })
  } catch { return }
  saving.value = 'all'
  error.value = ''
  try {
    for (const rule of list) {
      const options = Object.fromEntries(rule.options.map((option: Row) => [option.name, option.value]))
      await write(`/business/auto-rules/${rule.name}/`, { enabled: true, actor: rule.suggested, options }, requestKey())
    }
    ElMessage.success(`已启用 ${list.length} 条。`)
    await load()
  } catch (e) { const reason = message(e); await load(); error.value = reason } finally { saving.value = '' }
}

const on = computed(() => rules.value.filter(rule => rule.enabled).length)
function state(rule: Row) {
  if (!rule.enabled) return rule.brief
  const who = rule.candidates.find((person: Row) => person.id === rule.actor)?.name
  const limits = rule.options.filter((option: Row) => option.kind !== 'bool').map((option: Row) => `${option.label.replace('（元）', '')} ${option.value}${option.label.includes('（元）') ? ' 元' : ''}`)
  if (rule.name === 'fund_review') {
    limits.push(rule.options.find((option: Row) => option.name === 'history')?.value ? '含历史未匹配记录' : '仅新增记录', '确认后才入账')
  }
  if (rule.name === 'invoice_filing') {
    limits.push(rule.options.find((option: Row) => option.name === 'history')?.value ? '含历史未关联票' : '仅启用后新票')
    if (rule.options.find((option: Row) => option.name === 'grouped')?.value) limits.push('同单多票整组关联')
    if (rule.options.find((option: Row) => option.name === 'monthly')?.value) limits.push('按已复核采购账期归单')
    if (rule.options.find((option: Row) => option.name === 'settled')?.value) limits.push('按已核销凭证追溯')
    if (rule.options.find((option: Row) => option.name === 'assist')?.value) limits.push('AI 建议需确认')
  }
  return [who, ...limits, rule.sent ? '邮件已提交 ' + rule.sent + ' 件（送达待核实）' : '', rule.uncertain ? '发送结果待核实 ' + rule.uncertain + ' 件' : '', rule.done || rule.left ? `已自动办 ${rule.done} 件 · 留给人 ${rule.left} 件` : ''].filter(Boolean).join(' · ')
}
function trouble(rule: Row) {
  if (rule.problem) return `没有运行：${rule.problem}。`
  return rule.candidates.length ? (rule.warning || '') : '没有岗位符合的在职账号，请先到“用户管理”设置岗位。'
}
onMounted(load)
</script>

<template>
  <section class="panel auto-rules" aria-label="自动办理规则">
    <div class="settings-head"><h2>自动办理规则</h2><span class="muted">已启用 {{ on }} / {{ rules.length }}</span></div>
    <p class="settings-lead">条件都满足的不经人直接办，差一条就留给人并写明原因。付款、改收款账号、选供应商、签约、收发货和验收不在这里，都要人办。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <details v-if="activity" class="settings-fold">
      <summary>近 30 天识别与办理记录 · 收件 {{ activity.files }} 份 · 仍待处理 {{ activity.pending }} 份</summary>
      <template v-if="activity.progress">
        <p>近 30 天岗位巡检成功 {{ activity.progress.scans }} 次，失败 {{ activity.progress.failures }} 次。收件中有识别结果 {{ activity.progress.recognized }} 份，整份未处理 {{ activity.progress.rejected }} 份。</p>
        <p>岗位助手自动处理 {{ activity.progress.handled }} 项（含提醒），规则办理完成 {{ activity.progress.rules_done }} 项。按各自记录统计，不相加计算入账笔数。</p>
        <p>当前全部未结 · 助手受阻 {{ activity.progress.blocked }} 项，其他待跟进 {{ activity.progress.waiting }} 项。规则发送待核实 {{ activity.progress.uncertain }} 项，其他待复核 {{ activity.progress.rules_waiting }} 项。</p>
      </template>
      <p v-if="activity.analyses">跨模块分析按请求统计（自启用结果记录起） · 完成 {{ activity.analyses.complete }} · 达到上限后汇总 {{ activity.analyses.bounded }} · 部分完成 {{ activity.analyses.partial }} · 未取得结果 {{ activity.analyses.failed }}。其中无效工具请求 {{ activity.analyses.invalid }} 次。一次分析可能多次调用模型。</p>
      <p>模型对账确认 {{ activity.reconciled }} 笔（从启用确认回执后统计），发票转费用 {{ activity.expense }} 张（含规则建议）。这里统计办理时的记录，撤销后仍保留。</p>
      <p>下列是模型调用次数。标准模板和已知表头可以通过规则读取，不需要调用模型。</p>
      <ul><li v-for="item in activity.calls" :key="item.label">{{ item.label }} · 调用 {{ item.count }} 次 · 失败 {{ item.failed }} 次</li></ul>
    </details>
    <details v-if="gaps.length" class="settings-fold" aria-label="还差什么">
      <summary>还差 {{ gaps.length }} 项，补上能再少用人</summary>
      <ul>
        <li v-for="gap in gaps" :key="gap.title">
          <router-link v-if="gap.link" :to="gap.link">{{ gap.title }}</router-link><span v-else>{{ gap.title }}</span>
          <span class="muted">（{{ gap.effect }}）</span>
        </li>
      </ul>
    </details>
    <p v-if="quick.length > 1"><el-button :loading="saving === 'all'" @click="enableAll">一次启用 {{ quick.length }} 条</el-button> <span class="muted">只有一个人符合岗位的，先给你看清单</span></p>
    <SettingRow v-for="rule in rules" :key="rule.name" :title="rule.label" :note="state(rule)" :help="rule.about" :warn="trouble(rule)">
      <el-button v-if="rule.enabled" text size="small" :aria-expanded="opened === rule.name" @click="open(rule, opened !== rule.name)">{{ opened === rule.name ? '收起' : '设置' }}</el-button>
      <input class="switch" type="checkbox" role="switch" :checked="rule.enabled" :disabled="Boolean(saving) || (!rule.enabled && !rule.candidates.length)" :aria-label="`启用${rule.label}`" @change="flip(rule, $event)" />
      <template v-if="opened === rule.name && forms[rule.name]" #below>
        <div v-if="rule.name === 'invoice' && rule.enabled">
          <el-button :loading="checking" @click="previewChase">预览本周催票名单</el-button>
          <div v-if="chase" style="max-height: 38vh; overflow: auto">
            <p>按已保存设置试算，共 {{ chase.length }} 家。本次不发信，不记账。</p>
            <p v-for="row in chase" :key="row.name">{{ row.name }} · {{ row.email || '缺邮箱' }} · ¥ {{ row.amount }} · {{ row.orders.join('、') }} · {{ row.reason }}</p>
          </div>
        </div>
        <div v-if="rule.name === 'fund_review'">
          <p>每天最多分析 15 笔。将对方户名、日期、金额、摘要、票据相关方、项目和候选单据发送给已配置的模型，可能产生费用。候选可含历史业务单据。财务确认后才入账。</p>
          <p>同一资金记录 90 天内不重复自动发送。有待处理的智能对账卡时暂停。</p>
          <p v-if="forms[rule.name]!.options.history">发送范围包含历史未匹配流水和承兑。</p>
          <p v-if="rule.last_analysis">最近一次主动分析 · {{ rule.last_analysis.time }} · 送审 {{ rule.last_analysis.requested }} 笔，通过校验 {{ rule.last_analysis.received }} 笔，列入核对卡 {{ rule.last_analysis.offered }} 笔。{{ rule.last_analysis.failed ? '本批调用失败，请查看模型调用记录。' : '列入卡片不代表已经入账。' }}</p>
        </div>
        <div v-if="rule.name === 'invoice_filing'">
          <p>只补原票关联，不发信、付款或转费用。启用后接管催票规则中的自动关联，原有催票邮件设置不变。</p>
          <p v-if="rule.last_analysis">最近一次主动分析 · {{ rule.last_analysis.time }} · 请求分析 {{ rule.last_analysis.requested }} 张，返回 {{ rule.last_analysis.received }} 张，列入核对卡 {{ rule.last_analysis.offered }} 张。{{ rule.last_analysis.failed ? '本批调用失败，请查看模型调用记录。' : '列入卡片不代表已经关联。' }}</p>
          <p v-if="groupInvoices">同单多票按整组试算。每张票须明确指向同一单据，合计正好等于可开收票余额。有一张不符，整组留给财务核对。</p>
          <p v-if="monthlyInvoices">例如“2026年9月货款”。仅处理写明完整年月的进项票，按已复核对账单逐笔核对净收货和可收票额。账期不明、同月多票或分批复核未完成时交财务核对。</p>
          <p v-if="settledInvoices">仅适用于备注为空的数电票。银行流水和收付款须一对一全额核销，其中一处明确写有完整的 20 位发票号。单位、项目、金额及原单额度须一致。只补关联，不再次收付款。</p>
          <el-button :loading="checking" @click="previewFiling">试算全部未关联票</el-button>
          <div v-if="filing" class="filing-sample" role="region" tabindex="0" aria-label="发票归单试算">
            <strong>含历史票共 {{ filing.count }} 张，符合条件 {{ filing.ready }} 张，待核对 {{ filing.count - filing.ready }} 张。</strong>
            <p v-if="filing.monthly">其中 {{ filing.by_month }} 张可按已复核采购账期归单。</p>
            <p v-if="filing.settled">其中 {{ filing.verified }} 张可按已核销凭证追溯原单。</p>
            <p v-if="filing.grouped">其中 {{ filing.batches }} 组同单多票符合条件。实际办理仅在指定范围内整组关联，不会拆开处理。</p>
            <p>只读试算，不调用模型。优先显示符合条件的前 30 张，实际处理时重新核对。</p>
            <p v-for="(row, index) in filing.results" :key="index">
              <strong>{{ row.ready ? '符合条件' : '待核对' }}</strong> · {{ row.direction_label }} {{ row.invoice_number }} · {{ row.partner_name }} · ¥{{ row.amount }}<br />
              {{ row.ready ? [row.parts?.join('、') || row.target_code, row.basis].join(' · ') : row.reason }}
            </p>
          </div>
          <p v-if="forms[rule.name]!.options.history">启用后也会处理以前登记的未关联票。已作废、已关联、已转费用的原票不处理。</p>
          <p v-if="forms[rule.name]!.options.assist">每天至多一批 5 张。往来单位、发票日期、金额、备注和候选单据会发送给已配置的模型，可能产生费用。建议由指定财务确认。{{ forms[rule.name]!.options.history ? '发送范围包含历史未关联票。' : '' }}</p>
        </div>
        <p v-if="rule.enabled && rule.last_scan" class="muted">最近扫描 {{ rule.last_scan }}（近 24 小时）</p>
        <form class="rule-form" @submit.prevent="save(rule)">
          <label><span>{{ rule.actor_label }}</span>
            <select v-model="forms[rule.name]!.actor" required :aria-label="`${rule.label}：${rule.actor_label}`">
              <option value="">请选择</option>
              <option v-for="person in rule.candidates" :key="person.id" :value="person.id">{{ person.name }}</option>
            </select>
          </label>
          <template v-for="option in rule.options" :key="option.name">
            <label v-if="option.kind === 'bool'"><span>{{ option.label }}</span><input v-model="forms[rule.name]!.options[option.name]" class="switch" type="checkbox" role="switch" /></label>
            <label v-else><span>{{ option.label }}</span><input v-model="forms[rule.name]!.options[option.name]" class="auto-amount" type="text" inputmode="decimal" /></label>
          </template>
          <div><el-button size="small" @click="open(rule, false)">取消</el-button><el-button size="small" native-type="submit" type="primary" :loading="saving === rule.name">{{ rule.enabled ? '保存' : '启用' }}</el-button></div>
        </form>
      </template>
    </SettingRow>
  </section>
</template>

<style scoped>
.auto-rules ul { margin: 0 0 12px; padding-left: 20px; display: grid; gap: 4px; font-size: 13px; }
.auto-rules > p { font-size: 13px; }
.rule-form { display: grid; gap: 10px; margin-top: 8px; padding: 14px; border-radius: 8px; background: var(--brand-wash-2); font-size: 13px; }
.rule-form p { margin: 0; }
.rule-form label { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.rule-form label > select { width: 180px; }
.rule-form label > .auto-amount { width: 130px; text-align: right; }
.rule-form > div { display: flex; justify-content: flex-end; }
</style>

<style scoped>
.filing-sample { max-height: 38vh; overflow: auto; margin: 10px 0; padding: 12px; background: var(--brand-wash-2); overflow-wrap: anywhere; }
.filing-sample p { padding-top: 8px; border-top: 1px solid var(--surface-border); }
</style>
