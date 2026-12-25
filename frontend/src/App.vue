<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElConfigProvider } from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { useRoute, useRouter } from 'vue-router'
import { user, logout } from './session'
import { defaultTheme, loadPreferences, preference, preferencesReady, resetPreferences, setPreference, type Theme } from './preferences'
import { handleGlobalKey } from './shortcuts'
import { navigation } from './navigation'
import SystemUpgrade from './components/SystemUpgrade.vue'
import { documentPreview, closeDocumentPreview } from './document-preview'
import { useCompanyLogo } from './utils/logo'
const DocumentPreview = defineAsyncComponent(() => import('./components/DocumentPreview.vue'))
const AskDataDialog = defineAsyncComponent(() => import('./components/AskDataDialog.vue'))
const GlobalSearchDialog = defineAsyncComponent(() => import('./components/GlobalSearchDialog.vue'))
const ShortcutHelp = defineAsyncComponent(() => import('./components/ShortcutHelp.vue'))
const AssistantMascot = defineAsyncComponent(() => import('./components/AssistantMascot.vue'))
const helpOpen = ref(false)
// 右下角的小岗可以收起来，跟着账号走。
const mascotShown = computed(() => !preference<boolean>('assistant-hidden', false))
// 左上角品牌用「设置 → 公司资料」里的名称和 Logo（随登录资料 /auth/me/ 返回）；未填写时仍显示产品名。
const { logoSrc, loadLogo } = useCompanyLogo()
const companyName = computed(() => String(user.value?.company?.name || '').trim())
const theme = computed<Theme>(() => ({ ...defaultTheme, ...preference<Partial<Theme>>('theme', {}) }))
function setTheme(patch: Partial<Theme>) { setPreference('theme', { ...theme.value, ...patch }, 0) }
function accountCommand(command: string) {
  if (command === 'logout') logout()
  else if (command === 'help') helpOpen.value = true
  else if (command === 'assistant') setPreference('assistant-hidden', mascotShown.value, 0)
  else if (command.startsWith('mode:')) setTheme({ mode: command.slice(5) as Theme['mode'] })
  else if (command.startsWith('density:')) setTheme({ density: command.slice(8) as Theme['density'] })
}
const menuOpen = ref(false)
const searchOpen = ref(false)
const askOpen = ref(false)
// 快捷键提示按系统显示（Mac ⌘K，其他 Ctrl K）；触屏设备没有键盘，只显示「检索」。
const searchHint = typeof navigator === 'undefined' || window.matchMedia?.('(pointer: coarse)').matches
  ? ''
  : /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent) ? ' ⌘K' : ' Ctrl K'
const route = useRoute()
// 换页后收起手机端菜单。首次进入时路由还没解析完（没有匹配的页面），那一次不算换页，否则刚点开的菜单会马上缩回去。
watch(() => [route.fullPath, route.matched.length] as const, (_, [, before]) => {
  if (before) menuOpen.value = false
  closeDocumentPreview()
})
const router = useRouter()
const currentModule = computed(() => navigation().find(item => route.path.startsWith('/' + item.key))?.label || '工作台')
watch(user, (value, previous) => {
  closeDocumentPreview()
  searchOpen.value = false
  askOpen.value = false
  if (!value) {
    resetPreferences()
    if (previous && route.path !== '/login') void router.replace('/login')
  } else {
    void loadPreferences()
    if (!previous || Boolean(previous.company?.has_logo) !== Boolean(value.company?.has_logo)) void loadLogo(Boolean(value.company?.has_logo))
  }
}, { immediate: true })
function onGlobalKeydown(e: KeyboardEvent) {
  if (!user.value || ['/login', '/setup'].includes(route.path)) return
  handleGlobalKey(e, router, { search: () => { searchOpen.value = !searchOpen.value }, help: () => { helpOpen.value = true } })
}
onMounted(() => window.addEventListener('keydown', onGlobalKeydown))
onBeforeUnmount(() => window.removeEventListener('keydown', onGlobalKeydown))
</script>
<template>
  <ElConfigProvider :locale="zhCn">
    <DocumentPreview v-if="user && documentPreview" :document="documentPreview" @close="closeDocumentPreview" />
    <GlobalSearchDialog v-if="user && searchOpen" :open="searchOpen" @close="searchOpen = false" />
    <AskDataDialog v-if="user && askOpen" @close="askOpen = false" />
    <ShortcutHelp v-if="user && helpOpen" @close="helpOpen = false" />
    <router-view v-if="['/login', '/setup'].includes(route.path)" />
    <!-- 登录资料到手之前不画带导航的外壳：未登录打开 /erp/ 时不会先闪一下工作台再跳到登录页。 -->
    <div v-else-if="user" class="shell">
      <button v-if="menuOpen" class="nav-backdrop" aria-label="关闭导航" @click="menuOpen = false" />
      <aside class="sidebar" :class="{ 'mobile-open': menuOpen }">
        <div class="sidebar-navigation">
        <div class="brand" :title="companyName || '项目 ERP'">
          <img v-if="logoSrc" :src="logoSrc" alt="" class="brand-logo" />
          <span v-else class="brand-mark">{{ (companyName || 'P').slice(0, 1) }}</span>
          <div class="brand-text">{{ companyName || '项目 ERP' }}<small>{{ companyName ? '项目 ERP' : '从需求到交付' }}</small></div>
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
            <el-button size="small" plain @click="askOpen = true">问数据</el-button>
            <el-button size="small" plain aria-label="全局快捷检索" @click="searchOpen = true">检索{{ searchHint }}</el-button>
            <el-dropdown trigger="click" @command="accountCommand">
              <button type="button" class="account-trigger" aria-label="个人设置与退出"><span class="account-avatar" aria-hidden="true">{{ (user?.display_name || user?.username || 'P').slice(0, 1).toUpperCase() }}</span><span class="account-name">{{ user?.display_name || user?.username }}</span><span aria-hidden="true">▾</span></button>
              <template #dropdown><el-dropdown-menu>
                <li class="action-group-label" role="presentation">外观</li>
                <el-dropdown-item command="mode:light" :class="{ 'is-chosen': theme.mode === 'light' }">{{ theme.mode === 'light' ? '✓ ' : '' }}浅色</el-dropdown-item>
                <el-dropdown-item command="mode:dark" :class="{ 'is-chosen': theme.mode === 'dark' }">{{ theme.mode === 'dark' ? '✓ ' : '' }}深色</el-dropdown-item>
                <el-dropdown-item command="mode:system" :class="{ 'is-chosen': theme.mode === 'system' }">{{ theme.mode === 'system' ? '✓ ' : '' }}跟随系统</el-dropdown-item>
                <li class="action-group-label" role="presentation">列表行高</li>
                <el-dropdown-item command="density:comfortable">{{ theme.density === 'comfortable' ? '✓ ' : '' }}舒适</el-dropdown-item>
                <el-dropdown-item command="density:compact">{{ theme.density === 'compact' ? '✓ ' : '' }}紧凑</el-dropdown-item>
                <el-dropdown-item command="assistant" divided>{{ mascotShown ? '隐藏右下角的小岗' : '显示右下角的小岗' }}</el-dropdown-item>
                <el-dropdown-item command="help">快捷键（?）</el-dropdown-item>
                <el-dropdown-item command="logout" divided>退出登录</el-dropdown-item>
              </el-dropdown-menu></template>
            </el-dropdown>
          </div>
        </header>
        <div class="content"><router-view :key="route.path" /></div>
      </main>
      <AssistantMascot v-if="mascotShown && preferencesReady" :key="user.id" />
    </div>
  </ElConfigProvider>
</template>
