<script setup lang="ts">
import ModulePage from '../components/ModulePage.vue'
import BOMDemand from '../components/BOMDemand.vue'
import BOMProjectList from '../components/BOMProjectList.vue'
import { ref, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import { read } from '../api'
import { user } from '../session'
import { sessionStore } from '../utils/storage'
import type { Row } from '../types'
const route = useRoute()
const currentProject = ref<Row | null>(null)
// 查看明细后返回，保留刚才浏览的分组和页码。
const phase = ref('')
const kind = ref('')
const page = ref(1)
onMounted(async () => {
  const id = Number(sessionStore.get(`current-project-${user.value?.id}`))
  if (!Number.isSafeInteger(id) || id <= 0) return
  try { currentProject.value = await read(`/business/projects/${id}/`) }
  catch { sessionStore.remove(`current-project-${user.value?.id}`) }
})
</script>
<template>
  <ModulePage
    :key="String(route.query.project || '')"
    title="BOM"
    project-filter
    require-project
    compact
    v-slot="{ revision, projectId, refresh, projects }"
  >
    <p v-if="currentProject && projectId !== currentProject.id"><router-link :to="{ path: '/bom', query: { project: currentProject.id } }">继续查看当前项目：{{ currentProject.name }}</router-link></p>
    <BOMDemand
      v-if="projectId"
      :project-id="projectId"
      :status="projects.find((p) => p.id === projectId)?.status"
      :can-edit-bom="projects.find((p) => p.id === projectId)?.can_edit_bom"
      :can-edit-purchase="projects.find((p) => p.id === projectId)?.can_edit_purchase"
      :initial-view="route.query.view === 'purchase' ? 'purchase' : undefined"
      :revision="revision"
      @changed="refresh"
    />
    <BOMProjectList v-else v-model:kind="kind" v-model:phase="phase" v-model:page="page" />
  </ModulePage>
</template>
