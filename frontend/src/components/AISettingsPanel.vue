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
const form = ref({ enabled: false, provider: '', base_url: '', model: '', documents: false, report_polish: false, api_key: '' })
const models = ref<string[]>([])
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
const suggestions = computed(() => models.value.length ? models.value : provider.value?.models || [])
const dirty = computed(() => !!saved.value && (!samePlace.value || !!form.value.api_key || ['enabled', 'model', 'documents', 'report_polish'].some(name => (form.value as Row)[name] !== saved.value![name])))
const tested = computed(() => saved.value?.tested)

function apply(data: Row) {
  saved.value = data
  form.value = { enabled: data.enabled, provider: data.provider, base_url: data.base_url, model: data.model, documents: data.documents, report_polish: !!data.report_polish, api_key: '' }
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
  apply(await write('/core/ai/settings/', { ...body, base_url: body.base_url.trim(), model: body.model.trim(), ...(api_key.trim() ? { api_key: api_key.trim() } : {}) }, requestKey()))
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
const test = () => run('test', async () => {
  const result = await write('/core/ai/test/', {}, requestKey())
  apply(await read('/core/ai/settings/'))
  if (result.error) error.value = result.error
})
onMounted(load)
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
        <legend>发给服务商的内容</legend>
        <p><strong>表格（Excel、CSV）：</strong>只发表头和前面约 12 行样例，金额由系统从原文件直接读取。考勤和个税表格发送前会遮掉数字和已登记员工的姓名、账号。</p>
        <p><strong>PDF 和照片（包括送货单、报销票据、签署的合同）：</strong>整页发送，数字也由 AI 读出。页面上的客户名称、银行账号、金额都会传到所选的服务商；考勤、个税的 PDF 和照片还包括员工姓名和收入，不会遮盖。带文字的 PDF 会用原文核对数字；扫描件和照片没有原文可核对，不会自动入账，要等人确认。</p>
        <p><strong>问数据：</strong>只发送提问的文字和系统里的字段名称，不发送业务数据；问题里写到的客户、项目名称会一起发出。启用后所有岗位都能用，各自只能查到有权看的数据。</p>
        <label class="ai-check"><input v-model="form.documents" type="checkbox" :disabled="!!busy" /><span>允许把 PDF 和照片整页发给服务商（不勾选时，表格识别照常可用）</span></label>
        <p><strong>周报润色：</strong>默认关闭。周报不用 AI 也能生成和复制。开启后，点“AI 润色”会把项目名称、客户名称、金额和日期发给所选的服务商；名称先换成代号再发送，金额和日期照原样发送。</p>
        <label class="ai-check"><input v-model="form.report_polish" type="checkbox" aria-label="允许 AI 润色周报" :disabled="!!busy" /><span>允许 AI 润色经营周报和项目周报（会发送项目名称、客户名称和金额）</span></label>
      </fieldset>
      <div class="toolbar">
        <el-button type="primary" native-type="submit" :loading="busy === 'save'" :disabled="!!busy || !form.provider">保存</el-button>
        <el-button :loading="busy === 'models'" :disabled="!!busy || !form.provider" @click="fetchModels">获取模型列表</el-button>
        <el-button :loading="busy === 'test'" :disabled="!!busy || dirty || !saved.key_configured && saved.provider !== 'custom'" :title="dirty ? '请先保存' : ''" @click="test">测试连接</el-button>
        <el-button v-if="saved.key_configured" text type="danger" :disabled="!!busy" @click="clearKey">清除密钥</el-button>
      </div>
      <p v-if="tested" role="status">上次测试 {{ dateTimeText(tested.at) }}：表格识别{{ tested.text ? '可用' : '不可用' }}，PDF 和照片识别{{ tested.vision ? '可用' : '不可用（该模型可能不能看图）' }}。</p>
    </form>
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
</style>
