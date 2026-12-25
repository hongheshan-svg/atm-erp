<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRouter } from 'vue-router'
import { read, write } from '../api'
import { user, logout, roleChoices } from '../session'
import { codeDateFormats, codeResetCycles, codeRuleNames as codeNames } from '../modules/settings'
import { message, requestKey } from '../utils/request'
import { today } from '../forms'
import type { Row } from '../types'
import { Document } from '@element-plus/icons-vue'
import { version } from '../../package.json'
import InitialPasswordInput from '../components/InitialPasswordInput.vue'
const router = useRouter()
const steps = ['管理员账号', '公司资料', '人员与兼岗', '编号规则', '确认启用']
const stepHelp = [
  '请妥善保存管理员账号与新密码。完成配置后，需要使用新密码重新登录。',
  '此处信息将用于采购合同等业务单据，可在设置中维护。',
  '岗位可兼任。总经理请选「总经理」：拥有项目经理的全部权限且不限项目，可办理销售单，默认可看经营报表。项目经理只管负责或参与的项目，不经手销售单；如需看经营报表可另勾选授权，日后可在用户管理中调整。',
  '可直接使用默认规则。物料支持手填编码，编号规则只影响之后新建的单据。',
  '请核对公司与人员信息。启用后即可维护客户、物料并创建销售单。',
]
const step = ref(0)
const loaded = ref(false)
const required = ref(true)
const busy = ref(false)
const error = ref('')
const confirmed = ref(false)
const heading = ref<HTMLElement>()
const formEl = ref<HTMLFormElement>()
const repeatPassword = ref('')
const form = reactive({ display_name: user.value?.display_name || '', old_password: '', new_password: '', company: { name: '', address: '', phone: '' } })
const team = ref<Row[]>([])
const rules = ref<Row[]>([])
let originalRules: Row[] = []
const roleNames = roleChoices()
const changedRules = computed(() => rules.value.filter((r, i) => ['prefix', 'date_format', 'padding', 'reset_cycle'].some(k => r[k] !== originalRules[i]?.[k])))
async function load() {
  error.value = ''
  try {
    const data = await read('/core/setup/')
    required.value = data.required
    if (user.value) user.value.setup_required = data.required
    Object.assign(form.company, data.company, { name: data.company.name === '我的公司' ? '' : data.company.name })
    rules.value = data.codes
    originalRules = structuredClone(data.codes)
    loaded.value = true
  } catch (e) { error.value = message(e) }
}
onMounted(load)
watch(step, async () => { await nextTick(); heading.value?.focus(); heading.value?.scrollIntoView({ block: 'start' }) })
function addMember() {
  team.value.push({ username: '', display_name: '', password: '', roles: ['member'], hourly_cost: '0.00', management_reports: false })
}
// 不用浏览器自带的英文/系统气泡：逐项检查当前步骤的必填与格式，标红字段并在页面上用中文列出，焦点落到第一项。
function fieldName(input: HTMLInputElement | HTMLSelectElement) {
  const label = input.closest('label')
  return (input.getAttribute('aria-label') || label?.querySelector('span')?.textContent || label?.textContent || '').replace(/（.*?）/g, '').trim()
}
function stepValid() {
  const inputs = Array.from(formEl.value?.querySelectorAll<HTMLInputElement | HTMLSelectElement>('.setup-fields input, .setup-fields select') || [])
  const invalid = inputs.filter(input => !input.disabled && !input.checkValidity())
  inputs.forEach(input => input.toggleAttribute('aria-invalid', invalid.includes(input)))
  if (!invalid.length) return true
  const names = [...new Set(invalid.map(input => input.type === 'checkbox' ? `请勾选「${fieldName(input)}」` : `${fieldName(input)}${input.validity.valueMissing ? '未填写' : '格式或范围不对'}`))]
  error.value = `请先完成以下 ${names.length} 项：${names.join('；')}。`
  invalid[0]!.focus()
  return false
}
function clearInvalid(event: Event) { (event.target as HTMLElement).removeAttribute?.('aria-invalid') }
function submit() {
  error.value = ''
  if (!stepValid()) return
  if (step.value < 4) next(); else void finish()
}
function next() {
  error.value = ''
  if (step.value === 0 && form.new_password !== repeatPassword.value) { error.value = '两次新密码不一致。'; return }
  if (step.value === 0 && form.new_password === form.old_password) { error.value = '新密码必须与初始密码不同。'; return }
  if (step.value === 0 && form.new_password.length < 12) { error.value = '密码至少需要 12 个字符。'; return }
  if (step.value === 2 && team.value.some(r => !r.roles.length)) { error.value = '每位人员至少选择一个岗位。'; return }
  step.value++
}
// 实际编号按服务器日期生成，示例同样取业务时区的今天。
function example(rule: Row) {
  const date = today().replaceAll('-', '')
  return `${rule.prefix}${rule.date_format === 'YY' ? date.slice(2, 4) : date.slice(0, rule.date_format.length)}${String(Number(rule.counter) + 1).padStart(Math.min(10, Math.max(1, Number(rule.padding))), '0')}`
}
async function finish() {
  error.value = ''
  busy.value = true
  try {
    await write('/core/setup/', { ...form, team: team.value, confirmed: confirmed.value, codes: changedRules.value.map(r => ({ id: r.id, prefix: r.prefix, date_format: r.date_format, padding: r.padding, reset_cycle: r.reset_cycle, expected_revision: r.revision, reason: '首次安装配置' })) }, requestKey())
    required.value = false
    clearPasswords()
    await router.replace('/login?setup=complete')
    logout()
  } catch (e) { error.value = message(e) + ' 如遇连接中断，请重新登录确认是否已完成；未完成时可重新填写。' }
  finally { busy.value = false }
}
function clearPasswords() { form.old_password = ''; form.new_password = ''; repeatPassword.value = ''; team.value.forEach(r => { r.password = '' }) }
onBeforeRouteLeave(() => { clearPasswords() })
</script>
<template>
  <header class="setup-topbar"><div class="brand"><span class="brand-mark">P</span><span>项目 ERP</span></div><span>初次安装</span><small>v{{ version }}</small></header>
  <main class="setup-page">
    <header class="setup-heading"><div><h1>{{ required ? '欢迎使用项目 ERP' : '配置已就绪' }}</h1><p class="muted">{{ required ? '完成基础配置，即可开始使用。' : '基础配置已完成，可以开始业务协作。' }}</p></div><el-button text @click="logout">退出登录</el-button></header>
    <el-alert v-if="error" :title="error" type="error" role="alert" :closable="false" />
    <section v-if="!loaded" class="panel"><p>正在读取安装状态…</p><el-button v-if="error" @click="load">重新加载</el-button></section>
    <template v-else-if="required">
      <ol class="setup-steps" aria-label="配置进度"><li v-for="(name, i) in steps" :key="name" :class="{ active: i === step, done: i < step }" :aria-current="i === step ? 'step' : undefined"><span>{{ i + 1 }}</span>{{ name }}</li></ol>
      <form ref="formEl" class="panel setup-form" novalidate @submit.prevent="submit" @input="clearInvalid" @change="clearInvalid">
        <h2 ref="heading" tabindex="-1">{{ steps[step] }}</h2>
        <div class="setup-form-layout">
        <fieldset :disabled="busy" class="setup-fields">
          <template v-if="step === 0">
            <p>当前账号：{{ user?.username }}。请将安装器生成的初始密码换成自己的密码。</p>
            <label class="field"><span>管理员姓名</span><input v-model="form.display_name" required maxlength="80" autocomplete="name" /></label>
            <label class="field"><span>初始密码（刚才登录用的密码）</span><input v-model="form.old_password" required type="password" autocomplete="current-password" /><small>为确认是你本人在操作，请再输入一次安装时生成、刚才用来登录的密码。</small></label>
            <label class="field"><span>新密码</span><input v-model="form.new_password" required type="password" autocomplete="new-password" /></label>
            <label class="field"><span>确认新密码</span><input v-model="repeatPassword" required type="password" autocomplete="new-password" /></label>
            <p class="muted">至少12位，避免常见密码和账号信息。填写内容仅保留在当前页面，刷新后密码需重新输入。</p>
          </template>
          <template v-else-if="step === 1">
            <p>这些资料将用于采购合同，请填写实际信息。</p>
            <label class="field"><span>公司名称</span><input v-model="form.company.name" aria-label="公司名称" required maxlength="150" autocomplete="organization" placeholder="营业执照上的完整公司名称" /><small>用于采购合同主体，请与正式签署资料一致。</small></label>
            <label class="field"><span>公司地址</span><input v-model="form.company.address" required maxlength="250" autocomplete="street-address" /></label>
            <label class="field"><span>联系电话</span><input v-model="form.company.phone" required maxlength="50" autocomplete="tel" /></label>
          </template>
          <template v-else-if="step === 2">
            <p>管理员可直接开始使用。其他人员可现在添加，也可稍后在“设置 → 用户管理”添加；一人可以兼任多个岗位。</p>
            <section v-for="(person, i) in team" :key="i" class="setup-person">
              <h3>人员 {{ i + 1 }}</h3>
              <label class="field"><span>用户名</span><input v-model="person.username" required maxlength="150" autocomplete="off" /></label>
              <label class="field"><span>姓名</span><input v-model="person.display_name" required maxlength="80" autocomplete="off" /></label>
              <label class="field"><span>登录密码</span><InitialPasswordInput v-model="person.password" label="登录密码" required :disabled="busy" /><small>可随机生成或自行设置，不限制长度和字符组合。请通知用户登录后在“设置 → 我的账户”修改密码。</small></label>
              <fieldset class="role-checks"><legend>岗位（可多选）</legend><label v-for="(name, role) in roleNames" :key="role"><input v-model="person.roles" type="checkbox" :value="role" @change="person.management_reports = person.roles.includes('manager') && person.management_reports" />{{ name }}</label></fieldset>
              <label v-if="person.roles.includes('manager')"><input v-model="person.management_reports" type="checkbox" />经营报表授权（项目经理）</label>
              <label class="field"><span>小时成本（元）</span><input v-model="person.hourly_cost" aria-label="小时成本（元）" required type="number" min="0" step="0.01" /><small>用于机械、电气、软件、装配及调试任务的人工成本核算；按企业统一口径填写。</small></label>
              <el-button type="danger" plain @click="team.splice(i, 1)">移除此人员</el-button>
            </section>
            <el-button :disabled="team.length >= 50" @click="addMember">添加人员</el-button>
            <p class="muted">项目经理的经营报表权限默认关闭，总经理默认可看。自己提交的采购、付款等仍要由别人审批，兼任多个岗位也不例外。</p>
          </template>
          <template v-else-if="step === 3">
            <p>直接使用默认规则即可。物料新增及导入也支持手填编码；实际合同编号在签约时填写。</p>
            <section v-for="rule in rules" :key="rule.id" class="setup-rule"><h3>{{ codeNames[rule.key] }}</h3>
              <div class="setup-grid">
                <label class="field"><span>{{ codeNames[rule.key] }}前缀</span><input v-model="rule.prefix" required pattern="[A-Za-z0-9_\-]{1,10}" maxlength="10" /></label>
                <label class="field"><span>日期格式</span><select v-model="rule.date_format"><option value="">无日期</option><option v-for="(label, value) in codeDateFormats" :key="value" :value="value">{{ label }}</option></select></label>
                <label class="field"><span>流水位数</span><input v-model.number="rule.padding" type="number" min="1" max="10" required /></label>
                <label class="field"><span>重置周期</span><select v-model="rule.reset_cycle"><option v-for="(label, value) in codeResetCycles" :key="value" :value="value">{{ label }}</option></select></label>
              </div><p class="muted">示例：{{ example(rule) }}（实际编号按服务器日期及已用流水生成）</p>
            </section>
          </template>
          <template v-else>
            <dl class="setup-summary"><dt>管理员</dt><dd>{{ user?.username }} · {{ form.display_name }}（使用新密码）</dd><dt>公司</dt><dd>{{ form.company.name }}<br />{{ form.company.address }}<br />{{ form.company.phone }}</dd><dt>新增人员</dt><dd>{{ team.length ? team.map(r => `${r.display_name}（${r.roles.map((s: string) => roleNames[s]).join('、')}）`).join('；') : '暂不添加，仅管理员开始使用' }}</dd><dt>编号</dt><dd>{{ changedRules.length ? `调整 ${changedRules.length} 项规则` : '使用默认编号规则' }}</dd></dl>
            <p>启用后可新增客户、物料并创建销售单。已有资料可从基础资料导入，不会自动生成示例订单或库存。</p>
            <label class="setup-confirm"><input v-model="confirmed" type="checkbox" required />我已核对以上资料，确认启用</label>
          </template>
        </fieldset>
        <aside class="setup-step-help"><el-icon aria-hidden="true"><Document /></el-icon><p>{{ stepHelp[step] }}</p></aside>
        </div>
        <footer class="setup-actions"><el-button v-if="step > 0" :disabled="busy" @click="step--; error = ''">上一步</el-button><span>第 {{ step + 1 }} / 5 步</span><el-button type="primary" native-type="submit" :loading="busy">{{ step === 4 ? '完成配置并启用' : '下一步' }}</el-button></footer>
      </form>
    </template>
    <section v-else class="panel"><h2>开始使用 ERP</h2><p>账号、公司和编号已可使用。按业务需要补充资料后即可开单。</p><div class="setup-links"><router-link to="/masterdata?section=partners">1. 添加客户与供应商</router-link><router-link to="/masterdata?section=items">2. 添加或导入物料</router-link><router-link to="/settings?section=users">3. 维护人员与岗位</router-link><router-link to="/settings?section=initialization">4. 登记期初库存（如有）</router-link><router-link to="/sales">5. 创建第一张销售单</router-link><router-link to="/workbench?guide=show">进入工作台，查看岗位首任务指引</router-link></div></section>
  </main>
</template>
<style scoped>
.setup-topbar { display: flex; align-items: center; gap: 22px; height: 64px; background: var(--side); color: var(--side-text); padding: 0 32px; }
.setup-topbar .brand { padding: 0; color: #fff; }
.setup-topbar > small { margin-left: auto; color: var(--side-text); }
.setup-page { max-width: 1200px; margin: 36px auto; padding: 32px; border: 1px solid var(--surface-border); border-radius: 8px; background: #fff; }
.setup-heading { display: flex; align-items: center; gap: 16px; margin-bottom: 24px; }
.setup-heading h1, .setup-heading p { margin: 0 0 6px; }
.setup-heading > button { margin-left: auto; }
.setup-steps { display: flex; gap: 12px; list-style: none; padding: 0; margin: 32px 0; }
.setup-steps li { display: flex; flex: 1; flex-direction: column; align-items: center; gap: 10px; color: var(--mute); border-top: 2px solid var(--line); padding-top: 14px; text-align: center; }
.setup-form { box-shadow: none; margin-bottom: 0; }
.setup-confirm { display: flex; align-items: center; gap: 10px; padding: 14px 16px; border: 1px solid var(--brand-line); border-radius: var(--r-ctl); background: var(--brand-wash-2); color: var(--ink-1); font-weight: 600; cursor: pointer; }
.setup-confirm input { width: 18px; height: 18px; }
.setup-form :is(input, select)[aria-invalid] { border-color: var(--risk); box-shadow: 0 0 0 3px var(--risk-wash); }
.setup-confirm:has(input[aria-invalid]) { border-color: var(--risk); background: var(--risk-wash); }
.setup-form-layout { display: grid; grid-template-columns: minmax(0, 1fr) 250px; gap: 28px; }
.setup-step-help { background: var(--brand-wash-2); border-radius: 8px; padding: 28px 22px; color: var(--mute); line-height: 1.8; align-self: start; }
.setup-step-help .el-icon { font-size: 48px; color: var(--brand-soft); display: block; margin: 12px auto 26px; }
.setup-fields .field { margin: 18px 0; }
.setup-steps span { display: grid; place-items: center; border-radius: 50%; background: var(--step-line); width: 28px; height: 28px; }
.setup-steps .active { color: var(--brand-ink); font-weight: 700; }
.setup-steps .active span, .setup-steps .done span { background: var(--brand-ink); color: white; }
.setup-fields { border: 0; padding: 0; margin: 0; min-width: 0; }
.setup-fields > .field { max-width: 580px; }
.setup-person, .setup-rule { padding: 16px 0; border-bottom: 1px solid var(--step-line); }
.setup-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 16px; }
.setup-actions { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding-top: 20px; margin-top: 20px; border-top: 1px solid var(--step-line); }
.setup-summary dt { color: var(--mute); margin-top: 16px; }
.setup-summary dd { margin: 6px 0; overflow-wrap: anywhere; }
.setup-links { display: grid; gap: 20px; padding: 12px 0; }
@media(max-width: 600px) { .setup-page { padding: 20px 12px; } .setup-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } .setup-heading h1 { font-size: 24px; } .setup-steps { font-size: 12px; } }
@media(max-width: 850px) { .setup-page { margin: 16px 12px; padding: 20px 14px; } .setup-form-layout { grid-template-columns: minmax(0, 1fr); } .setup-step-help { padding: 12px 16px; } .setup-step-help .el-icon { display: none; } .setup-topbar { padding: 0 16px; gap: 14px; } .setup-steps { gap: 6px; } }
</style>
