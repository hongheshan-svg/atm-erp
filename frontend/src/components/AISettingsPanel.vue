<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { read, write } from '../api'
import type { Row } from '../types'
import { dateTimeText } from '../utils/datetime'
import { message, requestKey } from '../utils/request'
import SettingRow from './SettingRow.vue'

// AI 识别设置：服务商、地址、模型和密钥都由管理员选；密钥加密保存，接口不回显。
type Provider = { key: string; name: string; region: string; base_url: string; models: string[]; docs: string; note: string }
const regions: [string, string][] = [['cn', '国内服务商'], ['global', '境外服务商'], ['custom', '自己填写']]

const saved = ref<Row | null>(null)
const form = ref({ enabled: false, provider: '', base_url: '', model: '', documents: false, report_polish: false, agent_priority: false, price_in: '', price_out: '', monthly_limit: '', api_key: '' })
const models = ref<string[]>([])
// 整页文件（PDF、照片、Word、OFD）可以另选一个模型；不选就和上面用同一个。
const other = ref({ on: false, provider: '', base_url: '', model: '', price_in: '', price_out: '', api_key: '' })
const otherModels = ref<string[]>([])
// 高频轻任务（小岗对话意图、问数据转查询、填表单、认表头）可另选便宜快速的模型；不选就沿用主模型。
const fast = ref({ on: false, provider: '', base_url: '', model: '', price_in: '', price_out: '', api_key: '' })
const fastModels = ref<string[]>([])
const busy = ref('')
const error = ref('')
const note = ref('')

const providers = computed<Provider[]>(() => saved.value?.providers || [])
const groups = computed(() => regions.map(([key, label]) => ({
  label,
  items: providers.value.filter(item => (item.key === 'custom' ? 'custom' : item.region === 'cn' ? 'cn' : 'global') === key),
})).filter(group => group.items.length))
const provider = computed(() => providers.value.find(item => item.key === form.value.provider))
// 换了服务商或地址，原来的密钥不会发给新地址，要重新填写。
const samePlace = computed(() => form.value.provider === saved.value?.provider && form.value.base_url.trim() === saved.value?.base_url)
const keyKept = computed(() => samePlace.value && saved.value?.key_configured)
const otherProvider = computed(() => providers.value.find(item => item.key === other.value.provider))
const otherKeyKept = computed(() => !!saved.value?.document?.key_configured && other.value.provider === saved.value.document.provider && other.value.base_url.trim() === saved.value.document.base_url)
// 服务商和地址都与主设置相同，留空就沿用主设置的密钥。
const otherKeyShared = computed(() => !!other.value.provider && other.value.provider === form.value.provider && other.value.base_url.trim() === form.value.base_url.trim())
const otherSuggestions = computed(() => otherModels.value.length ? otherModels.value : otherProvider.value?.models || [])
const otherDirty = computed(() => {
  const before = saved.value?.document
  if (other.value.on !== !!before) return true
  return other.value.on && (!!other.value.api_key || ['provider', 'base_url', 'model', 'price_in', 'price_out'].some(name => (other.value as Row)[name] !== (before[name] || '')))
})
const fastProvider = computed(() => providers.value.find(item => item.key === fast.value.provider))
const fastKeyKept = computed(() => !!saved.value?.fast?.key_configured && fast.value.provider === saved.value.fast.provider && fast.value.base_url.trim() === saved.value.fast.base_url)
const fastKeyShared = computed(() => !!fast.value.provider && fast.value.provider === form.value.provider && fast.value.base_url.trim() === form.value.base_url.trim())
const fastSuggestions = computed(() => fastModels.value.length ? fastModels.value : fastProvider.value?.models || [])
const fastDirty = computed(() => {
  const before = saved.value?.fast
  if (fast.value.on !== !!before) return true
  return fast.value.on && (!!fast.value.api_key || ['provider', 'base_url', 'model', 'price_in', 'price_out'].some(name => (fast.value as Row)[name] !== (before[name] || '')))
})
const suggestions = computed(() => models.value.length ? models.value : provider.value?.models || [])
const dirty = computed(() => !!saved.value && (otherDirty.value || fastDirty.value || !samePlace.value || !!form.value.api_key || ['enabled', 'model', 'documents', 'report_polish', 'price_in', 'price_out', 'monthly_limit'].some(name => ((form.value as Row)[name] || '') !== (saved.value![name] || ''))))
const tested = computed(() => saved.value?.tested)

const connected = computed(() => !!saved.value?.provider && (saved.value.key_configured || saved.value.provider === 'custom'))
const status = computed(() => {
  if (!connected.value) return '还没有接入服务商'
  return `${providers.value.find(item => item.key === saved.value!.provider)?.name || ''} · ${saved.value!.model}`
})
function apply(data: Row) {
  saved.value = data
  form.value = { enabled: data.enabled, provider: data.provider, base_url: data.base_url, model: data.model, documents: data.documents, report_polish: !!data.report_polish, agent_priority: !!data.agent_priority, price_in: data.price_in || '', price_out: data.price_out || '', monthly_limit: data.monthly_limit || '', api_key: '' }
  const whole = data.document
  other.value = { on: !!whole, provider: whole?.provider || '', base_url: whole?.base_url || '', model: whole?.model || '', price_in: whole?.price_in || '', price_out: whole?.price_out || '', api_key: '' }
  const quick = data.fast
  fast.value = { on: !!quick, provider: quick?.provider || '', base_url: quick?.base_url || '', model: quick?.model || '', price_in: quick?.price_in || '', price_out: quick?.price_out || '', api_key: '' }
}
function chooseOther() {
  Object.assign(other.value, { base_url: otherProvider.value?.base_url || '', model: '', price_in: '', price_out: '', api_key: '' })
  otherModels.value = []
}
function chooseFast() {
  Object.assign(fast.value, { base_url: fastProvider.value?.base_url || '', model: fastProvider.value?.models[0] || '', price_in: '', price_out: '', api_key: '' })
  fastModels.value = []
}
function documentBody() {
  const { on, api_key, ...body } = other.value
  return on ? { ...body, base_url: body.base_url.trim(), model: body.model.trim(), ...(api_key.trim() ? { api_key: api_key.trim() } : {}) } : null
}
function fastBody() {
  const { on, api_key, ...body } = fast.value
  return on ? { ...body, base_url: body.base_url.trim(), model: body.model.trim(), ...(api_key.trim() ? { api_key: api_key.trim() } : {}) } : null
}
function choose() {
  form.value.base_url = provider.value?.base_url || ''
  form.value.model = provider.value?.models[0] || ''
  form.value.api_key = ''
  models.value = []
}
async function run(name: string, work: () => Promise<void>) {
  if (busy.value) return
  busy.value = name
  error.value = note.value = ''
  try { await work() } catch (e) { error.value = message(e) } finally { busy.value = '' }
}
const load = () => run('load', async () => apply(await read('/core/ai/settings/')))
const save = () => run('save', async () => {
  const { api_key, ...body } = form.value
  const fastPatch = fast.value.on ? { fast: fastBody() } : saved.value?.fast ? { fast: null } : {}
  apply(await write('/core/ai/settings/', { ...body, base_url: body.base_url.trim(), model: body.model.trim(), document: documentBody(), ...fastPatch, ...(api_key.trim() ? { api_key: api_key.trim() } : {}) }, requestKey()))
  ElMessage.success('AI 识别设置已保存。')
})
const undo = () => apply(saved.value!)
const clearKey = () => run('clear', async () => {
  try { await ElMessageBox.confirm('清除后 AI 识别停用；确认过的表格格式仍能照常导入。', '清除密钥', { confirmButtonText: '清除', cancelButtonText: '取消' }) } catch { return }
  apply(await write('/core/ai/settings/', { enabled: false, clear_key: true }, requestKey()))
})
const fetchModels = () => run('models', async () => {
  const data = await write('/core/ai/models/', { provider: form.value.provider, base_url: form.value.base_url.trim(), ...(form.value.api_key.trim() ? { api_key: form.value.api_key.trim() } : {}) }, requestKey())
  models.value = data.models
  note.value = `取到 ${data.models.length} 个模型，可在“模型”里选择。要识别 PDF 和照片，请选能看图的模型。`
})
const fetchOtherModels = () => run('other-models', async () => {
  const { provider, base_url, api_key } = documentBody()!
  otherModels.value = (await write('/core/ai/models/', { document: true, provider, base_url, ...(api_key ? { api_key } : {}) }, requestKey())).models
  note.value = `取到 ${otherModels.value.length} 个模型，请选能看图的模型。`
})
const fetchFastModels = () => run('fast-models', async () => {
  const { provider, base_url, api_key } = fastBody()!
  fastModels.value = (await write('/core/ai/models/', { fast: true, provider, base_url, ...(api_key ? { api_key } : {}) }, requestKey())).models
  note.value = `取到 ${fastModels.value.length} 个模型，建议选择响应快、价格低的轻量模型。`
})
const test = () => run('test', async () => {
  const result = await write('/core/ai/test/', {}, requestKey())
  apply(await read('/core/ai/settings/'))
  if (result.error) error.value = result.error
})
const months = Array.from({ length: 12 }, (_, back) => {
  const day = new Date()
  day.setDate(1)
  day.setMonth(day.getMonth() - back)
  return `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, '0')}`
})
const month = ref(months[0]!)
const usage = ref<Row | null>(null)
const usageError = ref('')
async function loadUsage() {
  const wanted = month.value
  usageError.value = ''
  try {
    const result = await read('/core/ai/usage/', { month: wanted })
    if (wanted === month.value) usage.value = result
  } catch (e) { usageError.value = message(e) }
}
const count = (value: number) => value.toLocaleString('zh-CN')
const cost = computed(() => usage.value && (usage.value.priced || Number(usage.value.total.cost)) ? `估算 ${yuan(usage.value.total.cost)}` : '填了单价才能估算费用')
const yuan = (value: string) => `¥${Number(value).toFixed(2)}`
const breakdowns = computed(() => usage.value ? [['用途', usage.value.by_purpose], ['模型', usage.value.by_model], ['使用人', usage.value.by_person]] as [string, Row[]][] : [])
onMounted(() => { void load(); void loadUsage() })
</script>

<template>
  <section class="settings-page" aria-label="AI 识别设置">
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <el-alert v-if="note" :title="note" type="info" :closable="false" role="status" />
    <form v-if="saved" class="settings-page" @submit.prevent="save">
      <section class="panel">
        <SettingRow class="ai-top" title="启用 AI 识别" :note="status">
          <input v-model="form.enabled" class="switch" type="checkbox" role="switch" aria-label="启用 AI 识别" :disabled="!!busy" />
        </SettingRow>
        <p class="settings-lead">格式和模板不一样的文件，由 AI 认出每一列是什么。同一种格式核对过一次，以后直接处理，不再调用 AI。</p>
        <p v-if="tested" class="ai-tested" role="status">
          <span :class="{ ok: tested.text }">{{ tested.text ? '✓' : '✕' }} 表格识别{{ tested.text ? '可用' : '不可用' }}</span>
          <span :class="{ ok: tested.vision }">{{ tested.vision ? '✓' : '✕' }} PDF 和照片{{ tested.vision ? '可用' : '不可用（该模型可能不能看图）' }}</span>
          <small>{{ dateTimeText(tested.at) }} 测试</small>
        </p>
      </section>

      <section class="panel">
        <div class="settings-head"><h2>服务商和模型</h2><div><el-button size="small" :loading="busy === 'test'" :disabled="!!busy || dirty || !connected" :title="dirty ? '请先保存' : ''" @click="test">测试连接</el-button><el-button v-if="saved.key_configured" size="small" text type="danger" :disabled="!!busy" @click="clearKey">清除密钥</el-button></div></div>
        <div class="ai-grid">
          <label class="field"><span>服务商</span>
            <select v-model="form.provider" :disabled="!!busy" @change="choose">
              <option value="" disabled>请选择</option>
              <optgroup v-for="group in groups" :key="group.label" :label="group.label"><option v-for="item in group.items" :key="item.key" :value="item.key">{{ item.name }}</option></optgroup>
            </select>
          </label>
          <label class="field"><span>密钥（API Key）{{ keyKept ? '：已加密保存，留空不修改' : '' }}</span><input v-model="form.api_key" type="password" autocomplete="new-password" :placeholder="keyKept ? '••••••••' : '在服务商控制台创建后填到这里'" :disabled="!!busy || !form.provider" /></label>
          <label class="field"><span>模型</span><span class="ai-model"><input v-model="form.model" list="ai-models" placeholder="选择或填写模型名称" aria-label="模型" :disabled="!!busy || !form.provider" /><el-button :loading="busy === 'models'" :disabled="!!busy || !form.provider" @click.prevent="fetchModels">获取列表</el-button></span><datalist id="ai-models"><option v-for="name in suggestions" :key="name" :value="name" /></datalist></label>
          <label class="field"><span>接口地址<small v-if="form.provider !== 'custom'">（一般不用改）</small></span><input v-model="form.base_url" placeholder="https://" :disabled="!!busy || !form.provider" /></label>
        </div>
        <p v-if="provider && (provider.note || provider.docs)" class="settings-lead">{{ provider.note }} <a v-if="provider.docs" :href="provider.docs" target="_blank" rel="noopener noreferrer">查看该服务商的接口说明</a></p>
        <SettingRow title="PDF 和照片另用一个模型" note="上面的模型不能看图，或者想让表格用便宜的模型时再打开" help="打开后，PDF、照片、Word 和 OFD 只发给下面选的服务商。">
          <input v-model="other.on" class="switch" type="checkbox" role="switch" aria-label="文件识别另选模型" :disabled="!!busy" />
          <template v-if="other.on" #below>
            <div class="ai-grid">
              <label class="field"><span>服务商</span>
                <select v-model="other.provider" aria-label="文件识别服务商" required :disabled="!!busy" @change="chooseOther">
              <option value="" disabled>请选择</option>
              <optgroup v-for="group in groups" :key="group.label" :label="group.label"><option v-for="item in group.items" :key="item.key" :value="item.key">{{ item.name }}</option></optgroup>
                </select>
              </label>
              <label class="field"><span>密钥（API Key）{{ otherKeyKept ? '：已加密保存，留空不修改' : otherKeyShared ? '：留空就沿用上面的' : '' }}</span><input v-model="other.api_key" type="password" aria-label="文件识别密钥" autocomplete="new-password" :placeholder="otherKeyKept ? '••••••••' : ''" :disabled="!!busy || !other.provider" /></label>
              <label class="field"><span>模型（要能看图）</span><span class="ai-model"><input v-model="other.model" aria-label="文件识别模型" list="ai-document-models" required placeholder="选择或填写模型名称" :disabled="!!busy || !other.provider" /><el-button :loading="busy === 'other-models'" :disabled="!!busy || !other.provider" @click.prevent="fetchOtherModels">获取列表</el-button></span><datalist id="ai-document-models"><option v-for="name in otherSuggestions" :key="name" :value="name" /></datalist></label>
              <label class="field"><span>接口地址<small v-if="other.provider !== 'custom'">（一般不用改）</small></span><input v-model="other.base_url" aria-label="文件识别接口地址" placeholder="https://" :disabled="!!busy || !other.provider" /></label>
            </div>
            <p v-if="otherProvider?.note || otherProvider?.docs" class="settings-lead">{{ otherProvider.note }} <a v-if="otherProvider.docs" :href="otherProvider.docs" target="_blank" rel="noopener noreferrer">查看该服务商的接口说明</a></p>
          </template>
        </SettingRow>
        <SettingRow title="快速轻任务另用一个模型" note="小岗对话意图、问数据转查询、填表单、认表头改走轻量模型，响应更快、成本更低" help="打开后，高频短文本任务优先发给下面的快速模型；财务对账研判、预算草案与跨单复杂推理仍走上面的主模型。">
          <input v-model="fast.on" class="switch" type="checkbox" role="switch" aria-label="快速轻任务另选模型" :disabled="!!busy" />
          <template v-if="fast.on" #below>
            <div class="ai-grid">
              <label class="field"><span>服务商</span>
                <select v-model="fast.provider" aria-label="快速模型服务商" required :disabled="!!busy" @change="chooseFast">
                  <option value="" disabled>请选择</option>
                  <optgroup v-for="group in groups" :key="group.label" :label="group.label"><option v-for="item in group.items" :key="item.key" :value="item.key">{{ item.name }}</option></optgroup>
                </select>
              </label>
              <label class="field"><span>密钥（API Key）{{ fastKeyKept ? '：已加密保存，留空不修改' : fastKeyShared ? '：留空就沿用上面的' : '' }}</span><input v-model="fast.api_key" type="password" aria-label="快速模型密钥" autocomplete="new-password" :placeholder="fastKeyKept ? '••••••••' : ''" :disabled="!!busy || !fast.provider" /></label>
              <label class="field"><span>快速模型</span><span class="ai-model"><input v-model="fast.model" aria-label="快速模型名称" list="ai-fast-models" required placeholder="例如轻量 Flash / Mini 模型" :disabled="!!busy || !fast.provider" /><el-button :loading="busy === 'fast-models'" :disabled="!!busy || !fast.provider" @click.prevent="fetchFastModels">获取列表</el-button></span><datalist id="ai-fast-models"><option v-for="name in fastSuggestions" :key="name" :value="name" /></datalist></label>
              <label class="field"><span>接口地址<small v-if="fast.provider !== 'custom'">（一般不用改）</small></span><input v-model="fast.base_url" aria-label="快速模型接口地址" placeholder="https://" :disabled="!!busy || !fast.provider" /></label>
            </div>
          </template>
        </SettingRow>
      </section>

      <section class="panel">
        <h2>哪些内容可以发给服务商</h2>
        <SettingRow title="表格（Excel、CSV）" note="只发表头和前面约 12 行样例，金额由系统从原文件直接读取" help="考勤和个税表格发送前会遮掉数字和已登记员工的姓名、账号。"><span>启用就会发</span></SettingRow>
        <SettingRow title="小岗对话和问数据" note="发送提问的文字和系统里的字段名称，不发查到的业务数据" help="问题里写到的客户、项目名称会一起发出；问怎么操作时，相关的手册片段和公司技能也会发出。所有岗位都能用，各自只能查到有权看的数据。"><span>启用就会发</span></SettingRow>
        <SettingRow title="PDF、照片、Word 和 OFD" note="整页发送，客户名称、银行账号、金额都会传到所选的服务商" help="包括送货单、报销票据和签署的合同；考勤、个税文件还包括员工姓名和收入，不会遮盖。带文字的 PDF、Word 和 OFD 用原文核对数字；扫描件和照片没有原文可核对，不会自动入账，要等人确认。Word 和 OFD 只发文字，不发图片。关掉时表格识别照常可用。">
          <input v-model="form.documents" class="switch" type="checkbox" role="switch" aria-label="允许发送 PDF 和照片" :disabled="!!busy" />
        </SettingRow>
        <SettingRow title="主动风险研判" note="工作日巡查后，按本人待办推荐优先处理项" help="每人每天最多请求一次主模型，只发岗位风险类别、分组和数量、紧急、受阻和重复风险标记。可能产生模型费用。结果在工作台和已接通的企业微信展示，不能自动授权、发信或入账。">
          <input v-model="form.agent_priority" class="switch" type="checkbox" role="switch" aria-label="启用主动风险研判" :disabled="!!busy" />
        </SettingRow>
        <SettingRow title="润色周报" note="会发送项目名称、客户名称和金额" help="不开也能生成和复制周报。打开后，点“AI 润色”时名称先换成代号再发送，金额和日期照原样发送。">
          <input v-model="form.report_polish" class="switch" type="checkbox" role="switch" aria-label="允许 AI 润色周报" :disabled="!!busy" />
        </SettingRow>
      </section>

      <section class="panel ai-usage" aria-label="AI 用量">
        <div class="settings-head"><h2>用量和费用</h2><select v-model="month" aria-label="月份" @change="loadUsage"><option v-for="value in months" :key="value" :value="value">{{ value }}</option></select></div>
        <el-alert v-if="usageError" :title="usageError" type="error" :closable="false" role="alert" />
        <template v-if="usage">
          <el-alert v-if="usage.reached" :title="`已到每月上限 ${usage.limit} 元，AI 识别暂停。`" type="error" :closable="false" />
          <el-alert v-else-if="usage.near" :title="`已用到每月上限 ${usage.limit} 元的八成以上。`" type="warning" :closable="false" />
          <p class="ai-total"><strong>{{ count(usage.total.calls) }}</strong> 次<template v-if="usage.total.failed">（{{ count(usage.total.failed) }} 次没成功）</template><span>{{ cost }}</span></p>
        </template>
        <SettingRow title="每月上限" note="到了就暂停识别，下个月自动恢复；留空不限制">
          <input v-model.trim="form.monthly_limit" inputmode="decimal" aria-label="每月上限" placeholder="不限制" :disabled="!!busy" /><span>元</span>
        </SettingRow>
        <details class="settings-fold">
          <summary>单价和明细<small>单价按服务商官网填，只用来估算</small></summary>
          <SettingRow title="单价" note="元／每百万 token">
            <span>输入</span><input v-model.trim="form.price_in" inputmode="decimal" aria-label="输入单价" placeholder="选填" :disabled="!!busy" /><span>输出</span><input v-model.trim="form.price_out" inputmode="decimal" aria-label="输出单价" placeholder="选填" :disabled="!!busy" />
          </SettingRow>
          <SettingRow v-if="other.on" title="PDF 和照片模型的单价" note="元／每百万 token">
            <span>输入</span><input v-model.trim="other.price_in" aria-label="文件识别输入单价" inputmode="decimal" placeholder="选填" :disabled="!!busy" /><span>输出</span><input v-model.trim="other.price_out" aria-label="文件识别输出单价" inputmode="decimal" placeholder="选填" :disabled="!!busy" />
          </SettingRow>
          <SettingRow v-if="fast.on" title="快速轻任务模型的单价" note="元／每百万 token">
            <span>输入</span><input v-model.trim="fast.price_in" aria-label="快速模型输入单价" inputmode="decimal" placeholder="选填" :disabled="!!busy" /><span>输出</span><input v-model.trim="fast.price_out" aria-label="快速模型输出单价" inputmode="decimal" placeholder="选填" :disabled="!!busy" />
          </SettingRow>
          <template v-if="usage">
            <p class="settings-lead">输入 {{ count(usage.total.tokens_in) }}、输出 {{ count(usage.total.tokens_out) }} token。<template v-if="usage.unpriced_calls">其中 {{ count(usage.unpriced_calls) }} 次调用时还没填单价，没有计入费用。</template></p>
            <div v-if="usage.total.calls" class="ai-usage-tables">
              <table v-for="[name, rows] in breakdowns" :key="name">
                <thead><tr><th>{{ name }}</th><th>次数</th><th>token</th><th>估算费用</th></tr></thead>
                <tbody><tr v-for="row in rows" :key="row.label"><td>{{ row.label || '—' }}</td><td>{{ count(row.calls) }}</td><td>{{ count(row.tokens_in + row.tokens_out) }}</td><td>{{ yuan(row.cost) }}</td></tr></tbody>
              </table>
            </div>
          </template>
        </details>
      </section>

      <div v-if="dirty" class="settings-save" role="status"><span>有改动还没保存</span><el-button :disabled="!!busy" @click="undo">撤销</el-button><el-button type="primary" native-type="submit" :loading="busy === 'save'" :disabled="!!busy || !form.provider">保存</el-button></div>
    </form>
  </section>
</template>

<style scoped>
.ai-top { border-top: 0; padding: 0 0 4px; }
.ai-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 14px 16px; margin: 12px 0; }
.field { display: grid; gap: 6px; align-content: start; font-size: 13px; }
.ai-model { display: flex; gap: 8px; }
.ai-model input { flex: 1; min-width: 0; }
.ai-tested { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 0 0 12px; font-size: 13px; }
.ai-tested span { padding: 3px 10px; border-radius: 999px; background: var(--el-color-danger-light-9); color: var(--el-color-danger); }
.ai-tested span.ok { background: var(--el-color-success-light-9); color: var(--el-color-success-dark-2, #15803d); }
.ai-tested small { color: var(--ink-4); }
.ai-usage .settings-head select { width: auto; }
.ai-total { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px; margin: 10px 0 12px; font-size: 14px; }
.ai-total strong { font-size: 24px; font-variant-numeric: tabular-nums; }
.ai-total span { margin-left: 12px; color: var(--ink-3); }
.ai-usage .setting-control input { width: 90px; }
.ai-usage-tables { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; align-items: start; overflow-x: auto; margin-bottom: 12px; }
.ai-usage table { width: 100%; border-collapse: collapse; font-size: 13px; }
.ai-usage th, .ai-usage td { padding: 6px 8px; border-bottom: 1px solid var(--surface-border); text-align: right; font-variant-numeric: tabular-nums; }
.ai-usage th:first-child, .ai-usage td:first-child { text-align: left; }
</style>
