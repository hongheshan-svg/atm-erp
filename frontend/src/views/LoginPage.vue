<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useNarrow } from '../utils/media'
import { useRoute, useRouter } from 'vue-router'
import { read } from '../api'
import { login, wecomLogin } from '../session'
import { message } from '../utils/request'
import { localStore, sessionStore } from '../utils/storage'
import { View, Hide } from '@element-plus/icons-vue'
import automation from '../assets/login-automation.jpg'
import { version } from '../../package.json'
// 与下方 760px 断点一致：上下堆叠（手机）时插图本就隐藏，不渲染 <img> 才不会白白下载；窗口变宽后再加载。
const stacked = useNarrow('(max-width: 760px)')
const router = useRouter()
const route = useRoute()
const REMEMBERED_USERNAME = 'remembered_username'
const REMEMBER_LOGIN = 'remember_login'
const username = ref(localStore.get(REMEMBERED_USERNAME) || '')
const password = ref('')
const error = ref('')
const busy = ref(false)
const passwordVisible = ref(false)
const keepSignedIn = ref(localStore.get(REMEMBER_LOGIN) !== '0')

// Chromium（Chrome / Edge）在 HTTPS 下支持 PasswordCredential 显式写入密码管理器；
// 内网 HTTP 下依赖标准登录表单（autocomplete + pushState 跳转）触发浏览器自带保存密码提示。
type BrowserPassword = new (data: { id: string; password: string }) => Credential
async function offerBrowserPasswordSave(id: string, secret: string) {
  const Password = (window as Window & { PasswordCredential?: BrowserPassword }).PasswordCredential
  if (!window.isSecureContext || !Password || !navigator.credentials?.store) return
  try {
    await Promise.race([
      navigator.credentials.store(new Password({ id, password: secret })),
      new Promise<void>((resolve) => setTimeout(resolve, 1500)),
    ])
  } catch {
    // 浏览器密码管理器受用户设置或策略控制，保存失败不阻断正常登录。
  }
}
const wecomEnabled = ref(false)
const wecomAuthorizeUrl = ref('')

async function submit(event?: Event) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  // 提交前恢复 type="password"，确保 Chrome / Edge 能按密码字段识别本次登录。
  passwordVisible.value = false
  const form = event?.currentTarget instanceof HTMLFormElement ? event.currentTarget : null
  const domUser = (form?.elements.namedItem('username') as HTMLInputElement | null)?.value || ''
  const domPass = (form?.elements.namedItem('password') as HTMLInputElement | null)?.value || ''
  const id = (username.value || domUser).trim()
  const secret = password.value || domPass
  const remember = keepSignedIn.value
  try {
    await login(id, secret, remember)
    localStore.set(REMEMBER_LOGIN, remember ? '1' : '0')
    if (remember && id) localStore.set(REMEMBERED_USERNAME, id)
    else localStore.remove(REMEMBERED_USERNAME)
    await offerBrowserPasswordSave(id, secret)
    await router.push('/workbench')
  } catch (e) {
    error.value = message(e)
  } finally {
    busy.value = false
  }
}

// 企业微信回调的 state 必须是本浏览器发起扫码时生成的一次性随机值：防止他人把自己账号的授权码链接
// 发给同事，同事一点就以对方身份登录（登录 CSRF）。
const WECOM_STATE_KEY = 'erp_wecom_state'
const WECOM_STATE_PREFIX = 'erp_wecom_sso'

function newWecomState() {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return `${WECOM_STATE_PREFIX}_${Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')}`
}

function startWecomLogin() {
  if (!wecomAuthorizeUrl.value) return
  const state = newWecomState()
  sessionStore.set(WECOM_STATE_KEY, state)
  const url = new URL(wecomAuthorizeUrl.value)
  url.searchParams.set('state', state)
  window.location.href = url.toString()
}

onMounted(async () => {
  const code = typeof route.query.code === 'string' ? route.query.code.trim() : ''
  const state = typeof route.query.state === 'string' ? route.query.state : ''
  if (code && state.startsWith(WECOM_STATE_PREFIX)) {
    const expected = sessionStore.get(WECOM_STATE_KEY)
    sessionStore.remove(WECOM_STATE_KEY)
    if (expected && state === expected) {
      busy.value = true
      error.value = ''
      try {
        await wecomLogin(code)
        await router.replace('/workbench')
        return
      } catch (e) {
        error.value = message(e)
      } finally {
        busy.value = false
      }
    } else {
      error.value = '企业微信登录校验未通过，请在本页重新点击「企业微信扫码登录」。'
    }
    // 授权码只能用一次：清掉地址栏里的 code，刷新页面不再重复提交。
    await router.replace({ query: {} })
  }
  try {
    const redirectUri = `${window.location.origin}${window.location.pathname}`
    const cfg = await read('/auth/wecom/config/', { redirect_uri: redirectUri })
    if (cfg?.enabled && cfg.authorize_url) {
      wecomEnabled.value = true
      wecomAuthorizeUrl.value = String(cfg.authorize_url)
    }
  } catch {
    // 企微未配置或不可用时静默回退到标准账号密码登录。
  }
})
</script>
<template>
  <main class="login-page">
    <section class="login-brand" aria-label="项目 ERP">
      <div class="brand"><span class="brand-mark">P</span><div>项目 ERP<small>v{{ version }}</small></div></div>
      <h1>以项目为中心，<br /><span>让协作简单一些</span></h1>
      <p>从需求到交付，协作有序。</p>
      <img v-if="!stacked" :src="automation" alt="自动化装配工作站线稿" width="720" height="460" />
    </section>
    <section class="login-card">
      <h1>欢迎登录</h1>
      <p class="muted">使用管理员分配的账号登录</p>
      <el-alert v-if="route.query.setup === 'complete'" title="首次配置完成，请使用新密码登录。" type="success" :closable="false" />
      <form method="post" action="/erp/login" @submit.prevent="submit($event)">
        <el-alert v-if="error" :title="error" type="error" role="alert" :closable="false" /><label
          class="field"
          ><span>用户名</span><input v-model="username" type="text" name="username" required autocomplete="username" placeholder="请输入用户名" /></label
        ><label class="field"
          ><span>密码</span
          ><span class="password-control"><input
            v-model="password"
            name="password"
            aria-label="密码"
            required
            :type="passwordVisible ? 'text' : 'password'"
            placeholder="请输入密码"
            autocomplete="current-password" /><button type="button" :aria-label="passwordVisible ? '隐藏密码' : '显示密码'" :aria-pressed="passwordVisible" @click="passwordVisible = !passwordVisible"><el-icon><component :is="passwordVisible ? Hide : View" /></el-icon></button></span></label
        >
        <label class="remember-password"><input v-model="keepSignedIn" type="checkbox" />保持登录（30 天）</label>
        <el-button type="primary" native-type="submit" :loading="busy">登录</el-button>
        <el-button v-if="wecomEnabled" plain style="margin-left: 0; margin-top: 10px" :disabled="busy" @click="startWecomLogin">企业微信扫码登录</el-button>
      </form>
      <p class="login-help">账号由管理员分配，如需帮助请联系管理员。</p>
    </section>
  </main>
</template>
<style scoped>
.login-page { grid-template-columns: minmax(380px, 47%) 1fr; background: #fff; }
/* Capped to the screen so the decorative column can never make the page scroll; the illustration
   below absorbs whatever vertical space is left instead of dictating the page height. */
.login-brand { background: var(--side); color: #fff; align-self: stretch; max-height: 100dvh; padding: clamp(24px, 6vw, 86px); display: flex; flex-direction: column; justify-content: flex-start; overflow: hidden; }
.login-brand .brand { padding: 0; font-size: 26px; margin-bottom: clamp(18px, 6vh, 64px); }
.login-brand .brand-mark { width: 60px; height: 60px; font-size: 34px; }
.login-brand h1 { font-size: clamp(26px, min(4.2vw, 7vh), 64px); line-height: 1.3; letter-spacing: 0; margin: 8px 0; }
.login-brand h1 span { color: var(--side-cur); }
.login-brand > p { color: var(--side-text); font-size: 18px; }
.login-brand img { display: block; flex: 1 1 auto; min-height: 0; width: calc(100% + 160px); height: auto; object-fit: contain; object-position: center bottom; margin: 16px -80px -20px; mix-blend-mode: lighten; mask-image: radial-gradient(ellipse 60% 60%, #000 60%, transparent 100%); }
.login-card { width: min(460px, 80%); border: 0; padding: clamp(12px, 2vh, 24px) 0; border-radius: 0; box-shadow: none; }
.login-card h1 { font-size: clamp(26px, min(3.3vw, 6vh), 50px); margin-top: clamp(8px, 2vh, 22px); }
.login-card > .muted { font-size: 16px; margin-bottom: clamp(16px, 5vh, 48px); }
.login-card .field { margin: clamp(14px, 3vh, 28px) 0; font-size: 15px; gap: clamp(6px, 1.2vh, 12px); }
/* 44px floor keeps the touch target usable however short the viewport gets. */
.login-card .field input { min-height: clamp(44px, 6.5vh, 56px); }
.login-card form > .el-button { height: clamp(44px, 6.5vh, 56px); font-size: 18px; }
.remember-password { display: flex; align-items: center; gap: 8px; margin: 0 0 12px; cursor: pointer; }
.login-help { margin-top: clamp(12px, 2.4vh, 22px); text-align: center; font-size: 13px; color: var(--mute); line-height: 1.7; }
.password-control { position: relative; display: block; }
.password-control input { padding-right: 48px; }
/* Centred rather than offset from the top so it stays put as the input height adapts. */
.password-control button { position: absolute; right: 4px; top: 50%; transform: translateY(-50%); width: 40px; height: 40px; border: 0; background: transparent; color: var(--mute); cursor: pointer; }
@media (max-width: 760px) {
  .login-page { display: flex; flex-direction: column; }
  /* Stacked layout has no illustration to absorb slack, so the banner itself scales with height. */
  .login-brand { padding: clamp(14px, 3vh, 24px); width: 100%; }
  .login-brand .brand { margin-bottom: clamp(10px, 2.5vh, 18px); font-size: 20px; }
  .login-brand .brand-mark { width: 40px; height: 40px; font-size: 26px; }
  .login-brand h1 { font-size: clamp(20px, 3.8vh, 24px); margin: clamp(4px, 1vh, 8px) 0; }
  .login-brand > p { font-size: 14px; margin: clamp(6px, 1.6vh, 14px) 0 0; }
  .login-card .field { margin: 12px 0; }
  .login-help { margin: 10px 0; }
  .login-brand img { display: none; }
  .login-card { width: min(460px, calc(100% - 48px)); margin: clamp(4px, 1.5vh, 12px) auto; }
  .login-card h1 { font-size: clamp(22px, 4vh, 28px); }
  .login-card > .muted { margin-bottom: clamp(12px, 3vh, 24px); }
}
@media (max-width: 760px) and (max-height: 680px) {
  .login-brand > p { display: none; }
}
</style>
