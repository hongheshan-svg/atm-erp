<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElConfigProvider } from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { useRoute, useRouter } from 'vue-router'
import { user, logout } from './session'
import { navigation } from './navigation'
import SystemUpgrade from './components/SystemUpgrade.vue'
import { documentPreview, closeDocumentPreview } from './document-preview'
const DocumentPreview = defineAsyncComponent(() => import('./components/DocumentPreview.vue'))
const GlobalSearchDialog = defineAsyncComponent(() => import('./components/GlobalSearchDialog.vue'))
const menuOpen = ref(false)
const searchOpen = ref(false)
const route = useRoute()
watch(() => route.fullPath, () => { menuOpen.value = false; closeDocumentPreview() })
const router = useRouter()
const currentModule = computed(() => navigation().find(item => route.path.startsWith('/' + item.key))?.label || '工作台')
watch(user, (value) => {
  closeDocumentPreview()
  searchOpen.value = false
  if (!value && route.path !== '/login') void router.replace('/login')
})
function onGlobalKeydown(e: KeyboardEvent) {
  if (!user.value) return
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    searchOpen.value = !searchOpen.value
  }
}
onMounted(() => window.addEventListener('keydown', onGlobalKeydown))
onBeforeUnmount(() => window.removeEventListener('keydown', onGlobalKeydown))
</script>
<template>
  <ElConfigProvider :locale="zhCn">
    <DocumentPreview v-if="user && documentPreview" :document="documentPreview" @close="closeDocumentPreview" />
    <GlobalSearchDialog v-if="user && searchOpen" :open="searchOpen" @close="searchOpen = false" />
    <router-view v-if="['/login', '/setup'].includes(route.path)" />
    <!-- 登录资料到手之前不画带导航的外壳：未登录打开 /erp/ 时不会先闪一下工作台再跳到登录页。 -->
    <div v-else-if="user" class="shell">
      <button v-if="menuOpen" class="nav-backdrop" aria-label="关闭导航" @click="menuOpen = false" />
      <aside class="sidebar" :class="{ 'mobile-open': menuOpen }">
        <div class="sidebar-navigation">
        <div class="brand">
          <span class="brand-mark">P</span>
          <div>项目 ERP<small>从需求到交付</small></div>
        </div>
        <SystemUpgrade @opened="menuOpen = false" />
        <nav aria-label="主导航">
          <router-link
            v-for="item in navigation()"
            :key="item.key"
            :to="'/' + item.key"
            :class="{ selected: route.path.startsWith('/' + item.key) }"
            ><el-icon><component :is="item.icon" /></el-icon>{{ item.label }}</router-link
          >
        </nav>
        </div>
        <div class="sidebar-note">以项目为中心<br />让协作简单一些</div>
      </aside>
      <main>
        <header class="topbar">
          <el-button class="mobile-menu-toggle" :aria-expanded="menuOpen" @click="menuOpen = !menuOpen">菜单</el-button>
          <div class="breadcrumb"><span>工作空间</span><span aria-hidden="true">/</span><strong>{{ currentModule }}</strong></div>
          <div class="account-menu">
            <el-button size="small" plain aria-label="全局快捷检索" @click="searchOpen = true">检索 ⌘K</el-button>
            <router-link v-if="route.path !== '/feedback'" class="topbar-feedback" :to="{ path: '/feedback', query: { from: route.fullPath } }">反馈问题</router-link>
            <span class="account-avatar" aria-hidden="true">{{ (user?.display_name || user?.username || 'P').slice(0, 1).toUpperCase() }}</span>
            <span class="account-name">{{ user?.display_name || user?.username }}</span><el-button text @click="logout">退出登录</el-button>
          </div>
        </header>
        <div class="content"><router-view :key="route.path" /></div>
      </main>
    </div>
  </ElConfigProvider>
</template>
