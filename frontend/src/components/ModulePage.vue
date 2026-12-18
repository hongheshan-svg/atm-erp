<script setup lang="ts">
import { provide, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { user } from '../session'
import { read } from '../api'
import RemoteSelect from './RemoteSelect.vue'
import { message } from '../utils/request'
import { sessionStore } from '../utils/storage'
import type { Row } from '../types'
// compact：标题、说明与项目筛选在桌面端并成一行（BOM 页用，首屏留给明细表）；不传时布局与原来一致。
const props = defineProps<{ title: string; projectFilter?: boolean; requireProject?: boolean; compact?: boolean }>()
const descriptions: Record<string, string> = {
  销售: '从需求确认到签约交接。', 项目: '围绕交期推进设计、装配、调试与交付。',
  BOM: '按项目维护物料需求，跟进缺料与采购。',
  物料跟踪: '跨项目查看每种物料的需求、采购、到货与领料。',
  采购: '按项目缺料下单用「从 BOM 多选下单」，无 BOM 的零星采购用「新建采购」；随后跟进合同、收货与结算。',
  库存: '共享库存统一维护，出入库有据可查。', 收付款: '核清业务款项，跟进收付与银行到账。',
  人力行政: '承接企业微信月度考勤导入核对、员工年假与调休额度自动查询及月度薪资核算发放。',
  基础资料: '统一物料与往来单位，减少重复维护。',
}
const projects = ref<Row[]>([])
const route = useRoute()
const router = useRouter()
const projectKey = `module-project-${user.value?.id}-${props.title}`
function projectFrom(value: unknown) {
  const id = Number(value)
  return Number.isSafeInteger(id) && id > 0 ? id : undefined
}
const projectId = ref(projectFrom(route.query.project ?? sessionStore.get(projectKey)))
// 同一路由的结果链接也能改变项目；此时路由守卫已经处理过未保存内容。
watch(() => route.query.project, value => { projectId.value = projectFrom(value) })
watch(projectId, value => { if (value) sessionStore.set(projectKey, String(value)); else sessionStore.remove(projectKey) })
const revision = ref(0)
const toolbarTarget = ref<HTMLElement | null>(null)
provide('moduleToolbar', toolbarTarget)
const focusedFlow = ref(false)
provide('moduleFocusedFlow', focusedFlow)
const error = ref('')
async function loadProjects() {
  error.value = ''
  const selected = projectId.value
  try {
    const result = selected ? await read(`/business/projects/${selected}/`) : null
    if (selected === projectId.value) projects.value = result ? [result] : []
  } catch (e) {
    // 已经切到别的项目时，旧项目的读取失败不能覆盖新项目的状态。
    if (selected === projectId.value) error.value = message(e)
  }
}
async function chooseProject(value: string | number | undefined) {
  const project = projectFrom(value)
  if (project === projectId.value) return
  const { focus: _focus, resource: _resource, ...query } = route.query
  // 仅在导航成功后由上面的 watch 更新范围，取消离开时保留原筛选和表单。
  await router.replace({ query: { ...query, project: project ?? 'all' } })
}
function refresh() { revision.value++ }
watch(projectId, loadProjects, { immediate: true })
</script>
<template>
  <!-- 非 compact 时外层为 display: contents，不改变原有排版。 -->
  <div class="module-heading" :class="{ 'is-compact': compact && !focusedFlow }">
  <header v-show="!focusedFlow" class="page-heading">
    <div>
      <p class="eyebrow">业务管理</p>
      <h1>{{ title }}</h1>
      <p class="muted">{{ descriptions[title] }}</p>
    </div>
    <div ref="toolbarTarget" class="module-toolbar-target">
      <el-button v-if="requireProject && projectId" link type="primary" @click="chooseProject(undefined)">返回项目列表</el-button>
    </div>
  </header>
  <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
  <label v-if="projectFilter" v-show="!focusedFlow" class="project-filter"
    >项目筛选<RemoteSelect :model-value="projectId" @update:model-value="chooseProject" path="/business/projects/" label="项目筛选" commit-on-select /><small>{{ projectId ? '仅显示所选项目' : requireProject ? '请选择项目' : '未选择时显示全部项目' }}</small></label
  >
  </div>
  <slot :project-id="projectId" :projects="projects" :revision="revision" :refresh="refresh" />
</template>

<style scoped>
.module-heading { display: contents; }
/* 桌面 compact：「BOM  说明 … [项目筛选]」一行，业务管理眉标不再单占一行。手机端仍按下方规则排版。 */
@media (min-width: 761px) {
  .module-heading.is-compact { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 20px; margin-bottom: 12px; }
  .is-compact > .page-heading { flex: 0 1 auto; min-width: 0; margin: 0; }
  .is-compact > .page-heading .eyebrow { display: none; }
  .is-compact > .page-heading > div:first-child { display: flex; align-items: baseline; gap: 12px; min-width: 0; }
  .is-compact > .page-heading h1 { margin: 0; font-size: 22px; white-space: nowrap; }
  .is-compact > .page-heading .muted { margin: 0; min-width: 0; font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .is-compact > .project-filter { flex: 1 1 560px; margin: 0; padding-top: 6px; padding-bottom: 6px; }
  .is-compact > .el-alert { flex: 1 1 100%; order: 3; }
}
/* 手机端（≤600px）压缩页头与项目筛选：列表表头尽量靠上，首屏能看到几行数据。 */
@media (max-width: 600px) {
  .page-heading { margin-bottom: 10px; gap: 8px; }
  .page-heading h1 { font-size: 22px; line-height: 1.25; }
  .module-toolbar-target :deep(.el-button),
  .module-toolbar-target :deep(.el-dropdown) .el-button { height: 36px; padding: 0 10px; font-size: 13px; }
  .module-toolbar-target { display: flex; flex-wrap: nowrap; gap: 6px; }
  .project-filter { font-size: 0; padding: 6px 10px; margin-bottom: 10px; gap: 0; }
  .project-filter > small { display: none; }
  .project-filter :deep(.remote-select) { font-size: 14px; }
}
</style>
