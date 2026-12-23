<script setup lang="ts">
import { onBeforeUnmount, reactive, ref } from 'vue'
import { read, write } from '../api'
import type { Row } from '../types'
import { message, requestKey } from '../utils/request'
import { shrinkPhoto } from '../utils/photo'

// 现场速记：一段话或一张照片拆成几张卡片，逐条核对后走任务、整改项、工时草稿原有接口保存。
const emit = defineEmits<{ changed: [] }>()
const KINDS = [['task', '任务'], ['punch', '整改项'], ['time', '工时'], ['other', '归不了类']]
const PHASES: Record<string, string> = { design: '设计', purchase: '采购', assembly: '装配', test: '调试', shipping: '发货', site: '客户终验收' }
const status = ref<Row | null>(null)
const open = ref(false)
const text = ref('')
const photo = ref<File | null>(null)
const busy = ref(false)
const error = ref('')
const cards = ref<Row[]>([])
const projects = ref<Row[]>([])
const notices = ref<string[]>([])
const options = reactive<Record<number, Row>>({})
let generation = 0
onBeforeUnmount(() => { generation++ })
read('/business/field-notes/').then(value => { status.value = value }).catch(() => {})

const projectOf = (card: Row) => projects.value.find(p => p.id === card.project)
const optionsOf = (card: Row): Row => options[card.project] || { members: [], tasks: [], deliveries: [] }

async function loadOptions(id: number | null) {
  if (!id || options[id]) return
  try { options[id] = await read('/business/field-notes/', { project: id }) }
  catch (e) { error.value = message(e) }
}
function projectChanged(card: Row) {
  card.task = card.delivery = card.assignee = null
  card.error = ''
  kindChanged(card)
  void loadOptions(card.project)
}
function kindChanged(card: Row) {
  card.error = ''
  const allowed: string[] = projectOf(card)?.task_kinds || []
  if (card.kind === 'task' && !allowed.includes(card.task_kind)) card.task_kind = allowed.length === 1 ? allowed[0] : ''
}
// 现在这张卡为什么不能保存；空字符串表示可以点保存（原接口仍会再核对权限和内容）。
function blocked(card: Row) {
  if (card.kind === 'other') return '请先选择类型；不需要记录就点“忽略”。'
  if (card.kind === 'time' && card.other_person) return `不能替“${card.other_person}”报工时。请本人填报，或找项目经理、专业主管登记。`
  const project = projectOf(card)
  if (!project) return ''
  if (card.kind === 'task' && !project.task_kinds.length) {
    return ['active', 'delivering'].includes(project.status)
      ? `你不能在这个项目安排任务，请找项目经理 ${project.manager_name}。`
      : `项目已验收，不能再建普通任务；售后请到项目页登记，或找项目经理 ${project.manager_name}。`
  }
  if (card.kind === 'punch' && !project.punch) return `你不能记整改项，请找项目经理 ${project.manager_name} 或生产主管。`
  return ''
}
function missing(card: Row) {
  if (!card.project) return '请选择项目'
  if (card.kind === 'task') return !card.task_kind ? '请选择阶段' : !card.title.trim() ? '请填写任务名称' : !card.assignee ? '请选择执行人' : ''
  if (card.kind === 'punch') return !card.delivery ? '请选择交付批次' : !card.title.trim() ? '请填写问题' : ''
  return !card.task ? '请选择任务' : !card.date ? '请选择日期' : !(Number(card.hours) > 0) ? '请填写小时数' : ''
}
function choosePhoto(event: Event) {
  photo.value = (event.target as HTMLInputElement).files?.[0] || null
}
async function organise() {
  if (busy.value || (!text.value.trim() && !photo.value)) return
  if (cards.value.some(card => !card.saved) && !window.confirm('还有没保存的条目，重新整理会丢掉它们。继续吗？')) return
  const current = ++generation
  busy.value = true
  error.value = ''
  try {
    const body = new FormData()
    body.append('text', text.value.trim())
    if (photo.value) body.append('file', await shrinkPhoto(photo.value))
    const result = await write('/business/field-notes/', body, requestKey())
    if (current !== generation) return
    projects.value = result.projects
    notices.value = result.notices
    // 每张卡固定一个操作标识：重复点击、超时后重试都只会生成一条记录。
    cards.value = result.items.map((item: Row) => ({ ...item, key: requestKey(), saving: false, saved: false, error: '' }))
    cards.value.forEach(card => { kindChanged(card); void loadOptions(card.project) })
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) busy.value = false
  }
}
function payload(card: Row): [string, Row] {
  if (card.kind === 'task') {
    return ['/business/tasks/', { project: card.project, kind: card.task_kind, title: card.title.trim(), description: card.detail, assignee: card.assignee, due_date: card.date }]
  }
  if (card.kind === 'punch') {
    return [`/business/deliveries/${card.delivery}/punch-items/`, { stage: card.stage, title: card.title.trim(), note: card.detail.slice(0, 500), ...(card.assignee ? { owner: card.assignee } : {}) }]
  }
  return ['/business/time/self-drafts/', { task: card.task, date: card.date, hours: String(card.hours).trim(), reason: (card.detail || card.title).slice(0, 500) }]
}
async function save(card: Row) {
  if (card.saving || card.saved || blocked(card) || missing(card)) return
  card.saving = true
  card.error = ''
  try {
    const [path, data] = payload(card)
    await write(path, data, card.key)
    card.saved = true
    emit('changed')
  } catch (e) {
    card.error = message(e)
  } finally {
    card.saving = false
  }
}
const drop = (card: Row) => { cards.value = cards.value.filter(item => item !== card) }
</script>

<template>
  <div v-if="status?.ready" class="field-notes">
    <el-button type="primary" plain class="field-open" @click="open = true">现场速记</el-button>
    <el-dialog v-model="open" title="现场速记" width="min(720px, 96vw)" append-to-body>
      <form class="field-form" @submit.prevent="organise">
        <textarea v-model="text" rows="4" maxlength="2000" aria-label="现场情况" placeholder="例如：A 线昨天接线干了三个半小时；下周三让老王复查护罩。手机上可以点键盘的麦克风说话。" :disabled="busy" />
        <label v-if="status.documents" class="field-photo">附一张照片（选填）<input type="file" accept="image/*" aria-label="现场照片" :disabled="busy" @change="choosePhoto" /></label>
        <el-button type="primary" native-type="submit" :loading="busy" :disabled="!text.trim() && !photo">整理成条目</el-button>
        <p class="muted">这段话和照片会发给 {{ photo ? status.document_name || status.name : status.name }} 整理；项目、人员名单不发送。整理后逐条核对，点“保存”才会写入。</p>
      </form>
      <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
      <p v-for="notice in notices" :key="notice" class="field-warn">{{ notice }}</p>
      <article v-for="(card, index) in cards" :key="card.key" class="field-card" :aria-label="`第 ${index + 1} 条`">
        <p v-if="card.excerpt" class="muted">原话：{{ card.excerpt }}</p>
        <ul v-if="card.warnings.length && !card.saved" class="field-warn"><li v-for="warning in card.warnings" :key="warning">{{ warning }}</li></ul>
        <fieldset :disabled="card.saving || card.saved">
          <label>类型<select v-model="card.kind" data-field="kind" @change="kindChanged(card)"><option v-for="[value, label] in KINDS" :key="value" :value="value">{{ label }}</option></select></label>
          <template v-if="card.kind !== 'other'">
            <label>项目<select v-model="card.project" data-field="project" @change="projectChanged(card)">
              <option :value="null">请选择</option>
              <option v-for="project in projects" :key="project.id" :value="project.id">{{ card.project_candidates.includes(project.id) ? '★ ' : '' }}{{ project.code }} {{ project.name }}</option>
            </select></label>
            <template v-if="card.kind === 'task'">
              <label>任务名称<input v-model="card.title" data-field="title" maxlength="150" /></label>
              <label>阶段<select v-model="card.task_kind" data-field="task_kind"><option value="">请选择</option><option v-for="kind in projectOf(card)?.task_kinds || []" :key="kind" :value="kind">{{ PHASES[kind] }}</option></select></label>
              <label>执行人<select v-model="card.assignee" data-field="assignee"><option :value="null">请选择</option><option v-for="person in optionsOf(card).members" :key="person.id" :value="person.id">{{ person.name }}</option></select></label>
              <label>截止日期<input v-model="card.date" type="date" data-field="date" /></label>
              <label>说明<textarea v-model="card.detail" rows="2" data-field="detail" /></label>
            </template>
            <template v-else-if="card.kind === 'punch'">
              <label>交付批次<select v-model="card.delivery" data-field="delivery"><option :value="null">请选择</option><option v-for="delivery in optionsOf(card).deliveries" :key="delivery.id" :value="delivery.id">{{ delivery.label }}</option></select></label>
              <label>验收阶段<select v-model="card.stage" data-field="stage"><option value="fat">出厂预验收</option><option value="sat">现场终验收</option></select></label>
              <label>问题<input v-model="card.title" data-field="title" maxlength="200" /></label>
              <label>整改负责人（选填）<select v-model="card.assignee" data-field="assignee"><option :value="null">暂不指定</option><option v-for="person in optionsOf(card).members" :key="person.id" :value="person.id">{{ person.name }}</option></select></label>
              <label>备注<textarea v-model="card.detail" rows="2" maxlength="500" data-field="detail" /></label>
            </template>
            <template v-else>
              <label>任务<select v-model="card.task" data-field="task"><option :value="null">请选择</option><option v-for="task in optionsOf(card).tasks" :key="task.id" :value="task.id">{{ task.title }}（{{ task.assignee_name }}{{ task.mine ? '，我的' : '' }}）</option></select></label>
              <label>日期<input v-model="card.date" type="date" data-field="date" /></label>
              <label>小时<input v-model="card.hours" inputmode="decimal" data-field="hours" /></label>
              <label>工作内容<input v-model="card.detail" maxlength="500" data-field="detail" :placeholder="card.title" /></label>
            </template>
          </template>
        </fieldset>
        <p v-if="card.saved" class="field-done" role="status">已保存{{ card.kind === 'time' ? '为工时草稿，等主管确认' : '' }}。</p>
        <template v-else>
          <el-alert v-if="card.error" :title="card.error" type="error" :closable="false" role="alert" />
          <p v-if="blocked(card)" class="field-warn">{{ blocked(card) }}</p>
          <div class="field-actions">
            <span v-if="!blocked(card) && missing(card)" class="muted">{{ missing(card) }}</span>
            <el-button :disabled="card.saving" @click="drop(card)">忽略</el-button>
            <el-button v-if="!blocked(card)" type="primary" :loading="card.saving" :disabled="!!missing(card)" @click="save(card)">保存</el-button>
          </div>
        </template>
      </article>
    </el-dialog>
  </div>
</template>

<style scoped>
.field-notes { margin-bottom: 12px; }
.field-form { display: grid; gap: 8px; }
.field-form textarea { width: 100%; box-sizing: border-box; }
.field-form p { margin: 0; font-size: 12px; }
.field-photo input { display: block; max-width: 100%; }
.field-card { margin-top: 12px; padding: 12px; border: 1px solid var(--surface-border); border-radius: 8px; }
.field-card > p { margin: 0 0 6px; }
.field-card fieldset { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 8px; margin: 0; padding: 0; border: 0; min-width: 0; }
.field-card label { display: grid; gap: 2px; font-size: 13px; min-width: 0; }
.field-card input, .field-card select, .field-card textarea { width: 100%; min-width: 0; min-height: 32px; box-sizing: border-box; }
.field-warn { color: #a85d00; }
ul.field-warn { margin: 0 0 8px; padding-left: 18px; }
.field-done { margin: 8px 0 0; }
.field-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; align-items: center; gap: 8px; margin-top: 8px; }
@media (max-width: 600px) { .field-open { width: 100%; } }
</style>
