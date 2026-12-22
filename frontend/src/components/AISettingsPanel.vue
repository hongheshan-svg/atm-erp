<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { read, write } from '../api'
import type { Row } from '../types'
import { dateTimeText } from '../utils/datetime'
import { message, requestKey } from '../utils/request'

// AI 识别设置：服务商、地址、模型和密钥都由管理员选；密钥加密保存，接口不回显。
type Provider = { key: string; name: string; region: string; base_url: string; models: string[]; docs: string; note: string }
const regions: [string, string][] = [['cn', '国内服务商'], ['global', '境外服务商'], ['custom', '自己填写']]

const saved = ref<Row | null>(null)
const form = ref({ enabled: false, provider: '', base_url: '', model: '', documents: false, report_polish: false, price_in: '', price_out: '', monthly_limit: '', api_key: '' })
const models = ref<string[]>([])
// 整页文件（PDF、照片、Word、OFD）可以另选一个模型；不选就和上面用同一个。
const other = ref({ on: false, provider: '', base_url: '', model: '', price_in: '', price_out: '', api_key: '' })
const otherModels = ref<string[]>([])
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
const suggestions = computed(() => models.value.length ? models.value : provider.value?.models || [])
const dirty = computed(() => !!saved.value && (otherDirty.value || !samePlace.value || !!form.value.api_key || ['enabled', 'model', 'documents', 'report_polish', 'price_in', 'price_out', 'monthly_limit'].some(name => ((form.value as Row)[name] || '') !== (saved.value![name] || ''))))
const tested = computed(() => saved.value?.tested)

function apply(data: Row) {
  saved.value = data
  form.value = { enabled: data.enabled, provider: data.provider, base_url: data.base_url, model: data.model, documents: data.documents, report_polish: !!data.report_polish, price_in: data.price_in || '', price_out: data.price_out || '', monthly_limit: data.monthly_limit || '', api_key: '' }
  const whole = data.document
  other.value = { on: !!whole, provider: whole?.provider || '', base_url: whole?.base_url || '', model: whole?.model || '', price_in: whole?.price_in || '', price_out: whole?.price_out || '', api_key: '' }
}
function chooseOther() {
  Object.assign(other.value, { base_url: otherProvider.value?.base_url || '', model: '', price_in: '', price_out: '', api_key: '' })
  otherModels.value = []
}
function documentBody() {
  const { on, api_key, ...body } = other.value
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
  apply(await write('/core/ai/settings/', { ...body, base_url: body.base_url.trim(), model: body.model.trim(), document: documentBody(), ...(api_key.trim() ? { api_key: api_key.trim() } : {}) }, requestKey()))
  ElMessage.success('AI 识别设置已保存。')
})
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
const yuan = (value: string) => `¥${Number(value).toFixed(2)}`
const breakdowns = computed(() => usage.value ? [['用途', usage.value.by_purpose], ['模型', usage.value.by_model], ['使用人', usage.value.by_person]] as [string, Row[]][] : [])
onMounted(() => { void load(); void loadUsage() })
</script>

<template>
  <section class="panel ai-panel" aria-label="AI 识别设置">
    <h2>AI 识别导入文件</h2>
    <p class="muted">导入的表格和系统模板不一样时，由 AI 认出每一列是什么，再走原有的核对和入账。同一种格式有人核对过一次，以后直接处理，不再调用 AI。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <el-alert v-if="note" :title="note" type="info" :closable="false" role="status" />
    <form v-if="saved" class="ai-form" @submit.prevent="save">
      <label class="ai-check"><input v-model="form.enabled" type="checkbox" :disabled="!!busy" /><span>启用 AI 识别</span></label>
      <div class="ai-grid">
        <label class="field"><span>服务商</span>
          <select v-model="form.provider" :disabled="!!busy" @change="choose">
            <option value="" disabled>请选择</option>
            <optgroup v-for="group in groups" :key="group.label" :label="group.label"><option v-for="item in group.items" :key="item.key" :value="item.key">{{ item.name }}</option></optgroup>
          </select>
        </label>
        <label class="field"><span>接口地址</span><input v-model="form.base_url" placeholder="https://" :disabled="!!busy || !form.provider" /></label>
        <label class="field"><span>模型</span><input v-model="form.model" list="ai-models" placeholder="选择或填写模型名称" :disabled="!!busy || !form.provider" /><datalist id="ai-models"><option v-for="name in suggestions" :key="name" :value="name" /></datalist></label>
        <label class="field"><span>密钥（API Key）{{ keyKept ? '：已加密保存，留空不修改' : '' }}</span><input v-model="form.api_key" type="password" autocomplete="new-password" :placeholder="keyKept ? '••••••••' : '在服务商控制台创建后填到这里'" :disabled="!!busy || !form.provider" /></label>
      </div>
      <p v-if="provider && (provider.note || provider.docs)" class="muted">{{ provider.note }} <a v-if="provider.docs" :href="provider.docs" target="_blank" rel="noopener noreferrer">查看该服务商的接口说明</a></p>
      <fieldset class="ai-scope">
        <legend>PDF 和照片用哪个模型</legend>
        <label class="ai-check"><input v-model="other.on" type="checkbox" aria-label="文件识别另选模型" :disabled="!!busy" /><span>PDF、照片、Word 和 OFD 另选一个模型（不勾选就用上面的模型）</span></label>
        <p class="muted">上面的模型不能看图，或者想让简单的表格用便宜的模型时再选。勾选后，这些文件只发给下面选的服务商。</p>
        <template v-if="other.on">
          <div class="ai-grid">
            <label class="field"><span>服务商</span>
              <select v-model="other.provider" aria-label="文件识别服务商" required :disabled="!!busy" @change="chooseOther">
                <option value="" disabled>请选择</option>
                <optgroup v-for="group in groups" :key="group.label" :label="group.label"><option v-for="item in group.items" :key="item.key" :value="item.key">{{ item.name }}</option></optgroup>
              </select>
            </label>
            <label class="field"><span>接口地址</span><input v-model="other.base_url" aria-label="文件识别接口地址" placeholder="https://" :disabled="!!busy || !other.provider" /></label>
            <label class="field"><span>模型（要能看图）</span><input v-model="other.model" aria-label="文件识别模型" list="ai-document-models" required placeholder="选择或填写模型名称" :disabled="!!busy || !other.provider" /><datalist id="ai-document-models"><option v-for="name in otherSuggestions" :key="name" :value="name" /></datalist></label>
            <label class="field"><span>密钥（API Key）{{ otherKeyKept ? '：已加密保存，留空不修改' : otherKeyShared ? '：留空就沿用上面的' : '' }}</span><input v-model="other.api_key" type="password" aria-label="文件识别密钥" autocomplete="new-password" :placeholder="otherKeyKept ? '••••••••' : ''" :disabled="!!busy || !other.provider" /></label>
            <label class="field"><span>输入单价（元／百万 token）</span><input v-model.trim="other.price_in" aria-label="文件识别输入单价" inputmode="decimal" placeholder="选填" :disabled="!!busy" /></label>
            <label class="field"><span>输出单价（元／百万 token）</span><input v-model.trim="other.price_out" aria-label="文件识别输出单价" inputmode="decimal" placeholder="选填" :disabled="!!busy" /></label>
          </div>
          <p v-if="otherProvider?.note || otherProvider?.docs" class="muted">{{ otherProvider.note }} <a v-if="otherProvider.docs" :href="otherProvider.docs" target="_blank" rel="noopener noreferrer">查看该服务商的接口说明</a></p>
          <el-button :loading="busy === 'other-models'" :disabled="!!busy || !other.provider" @click="fetchOtherModels">获取模型列表</el-button>
        </template>
      </fieldset>
      <fieldset class="ai-scope">
        <legend>发给服务商的内容</legend>
        <p><strong>表格（Excel、CSV）：</strong>只发表头和前面约 12 行样例，金额由系统从原文件直接读取。考勤和个税表格发送前会遮掉数字和已登记员工的姓名、账号。</p>
        <p><strong>PDF 和照片（包括送货单、报销票据、签署的合同）：</strong>整页发送，数字也由 AI 读出。页面上的客户名称、银行账号、金额都会传到所选的服务商；考勤、个税的 PDF 和照片还包括员工姓名和收入，不会遮盖。带文字的 PDF 会用原文核对数字；扫描件和照片没有原文可核对，不会自动入账，要等人确认。Word 和 OFD 发送里面的全部文字，不发图片，用原文核对数字。</p>
        <p><strong>问数据：</strong>只发送提问的文字和系统里的字段名称，不发送业务数据；问题里写到的客户、项目名称会一起发出。启用后所有岗位都能用，各自只能查到有权看的数据。</p>
        <label class="ai-check"><input v-model="form.documents" type="checkbox" :disabled="!!busy" /><span>允许把 PDF、照片、Word 和 OFD 的内容整页发给服务商（不勾选时，表格识别照常可用）</span></label>
        <p><strong>周报润色：</strong>默认关闭。周报不用 AI 也能生成和复制。开启后，点“AI 润色”会把项目名称、客户名称、金额和日期发给所选的服务商；名称先换成代号再发送，金额和日期照原样发送。</p>
        <label class="ai-check"><input v-model="form.report_polish" type="checkbox" aria-label="允许 AI 润色周报" :disabled="!!busy" /><span>允许 AI 润色经营周报和项目周报（会发送项目名称、客户名称和金额）</span></label>
      </fieldset>
      <fieldset class="ai-scope">
        <legend>费用和每月上限</legend>
        <p class="muted">单价按服务商官网的报价填写（元／每百万 token），用来估算费用；实际以服务商账单为准。到了上限就暂停识别，下个月自动恢复。</p>
        <div class="ai-grid">
          <label class="field"><span>输入单价</span><input v-model.trim="form.price_in" inputmode="decimal" placeholder="选填" :disabled="!!busy" /></label>
          <label class="field"><span>输出单价</span><input v-model.trim="form.price_out" inputmode="decimal" placeholder="选填" :disabled="!!busy" /></label>
          <label class="field"><span>每月上限（元）</span><input v-model.trim="form.monthly_limit" inputmode="decimal" placeholder="留空不限制" :disabled="!!busy" /></label>
        </div>
      </fieldset>
      <div class="toolbar">
        <el-button type="primary" native-type="submit" :loading="busy === 'save'" :disabled="!!busy || !form.provider">保存</el-button>
        <el-button :loading="busy === 'models'" :disabled="!!busy || !form.provider" @click="fetchModels">获取模型列表</el-button>
        <el-button :loading="busy === 'test'" :disabled="!!busy || dirty || !saved.key_configured && saved.provider !== 'custom'" :title="dirty ? '请先保存' : ''" @click="test">测试连接</el-button>
        <el-button v-if="saved.key_configured" text type="danger" :disabled="!!busy" @click="clearKey">清除密钥</el-button>
      </div>
      <p v-if="tested" role="status">上次测试 {{ dateTimeText(tested.at) }}：表格识别{{ tested.text ? '可用' : '不可用' }}，PDF 和照片识别{{ tested.vision ? '可用' : '不可用（该模型可能不能看图）' }}<template v-if="tested.document_model && tested.document_model !== tested.model">（{{ tested.document_model }}）</template>。</p>
    </form>
    <section class="ai-usage" aria-label="AI 用量">
      <header><h3>用量</h3><label>月份 <select v-model="month" @change="loadUsage"><option v-for="value in months" :key="value" :value="value">{{ value }}</option></select></label></header>
      <el-alert v-if="usageError" :title="usageError" type="error" :closable="false" role="alert" />
      <template v-if="usage">
        <el-alert v-if="usage.reached" :title="`已到每月上限 ${usage.limit} 元，AI 识别暂停。`" type="error" :closable="false" />
        <el-alert v-else-if="usage.near" :title="`已用到每月上限 ${usage.limit} 元的八成以上。`" type="warning" :closable="false" />
        <p>共 {{ count(usage.total.calls) }} 次<template v-if="usage.total.failed">（{{ count(usage.total.failed) }} 次没成功）</template>，输入 {{ count(usage.total.tokens_in) }}、输出 {{ count(usage.total.tokens_out) }} token<template v-if="usage.priced || Number(usage.total.cost)">，估算 {{ yuan(usage.total.cost) }}</template>。</p>
        <p v-if="usage.unpriced_calls" class="muted">其中 {{ count(usage.unpriced_calls) }} 次调用时还没填单价，没有计入费用。</p>
        <div v-if="usage.total.calls" class="ai-usage-tables">
          <table v-for="[name, rows] in breakdowns" :key="name">
            <thead><tr><th>{{ name }}</th><th>次数</th><th>token</th><th>估算费用</th></tr></thead>
            <tbody><tr v-for="row in rows" :key="row.label"><td>{{ row.label || '—' }}</td><td>{{ count(row.calls) }}</td><td>{{ count(row.tokens_in + row.tokens_out) }}</td><td>{{ yuan(row.cost) }}</td></tr></tbody>
          </table>
        </div>
      </template>
    </section>
  </section>
</template>

<style scoped>
.ai-panel { margin-top: 16px; }
.ai-form { display: grid; gap: 14px; margin-top: 12px; }
.ai-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
.field { display: grid; gap: 6px; font-size: 13px; }
.ai-check { display: flex; align-items: center; gap: 8px; }
.ai-check input { width: auto; min-height: 0; flex: none; }
.ai-scope { padding: 8px 14px 12px; border: 1px solid var(--brand-line); border-radius: 8px; }
.ai-scope p { margin: 6px 0; }
.ai-usage { margin-top: 20px; }
.ai-usage header { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.ai-usage-tables { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; align-items: start; }
.ai-usage table { width: 100%; border-collapse: collapse; font-size: 13px; }
.ai-usage th, .ai-usage td { padding: 6px 8px; border-bottom: 1px solid var(--surface-border); text-align: right; font-variant-numeric: tabular-nums; }
.ai-usage th:first-child, .ai-usage td:first-child { text-align: left; }
</style>
