import { ref } from 'vue'
import { read, write } from './api'
import { requestKey } from './utils/request'
import { localStore } from './utils/storage'
import { user } from './session'
import type { Row } from './types'

// 个人界面偏好：存在服务端（换电脑、换浏览器跟着人走），本机缓存一份让主题在加载前就生效、不闪白。
export const preferences = ref<Row>({})
// 服务端偏好已读到：列表据此应用默认视图。
export const preferencesReady = ref(false)
let loadedFor: unknown = null
const timers = new Map<string, ReturnType<typeof setTimeout>>()

export type Theme = { mode: 'light' | 'dark' | 'system'; density: 'comfortable' | 'compact' }
export const defaultTheme: Theme = { mode: 'light', density: 'comfortable' }

export function preference<T>(key: string, fallback: T): T {
  const value = preferences.value?.[key]
  return (value === undefined || value === null ? fallback : value) as T
}

export async function loadPreferences() {
  if (!user.value || loadedFor === user.value.id) return
  loadedFor = user.value.id
  try {
    const loaded = await read('/auth/preferences/')
    preferences.value = loaded && typeof loaded === 'object' && !Array.isArray(loaded) ? loaded : {}
  } catch {
    preferences.value = {}
  }
  preferencesReady.value = true
  applyTheme()
}

export function resetPreferences() {
  loadedFor = null
  preferencesReady.value = false
  preferences.value = { theme: preferences.value?.theme }
}

export function setPreference(key: string, value: unknown, delay = 400) {
  preferences.value = { ...preferences.value, [key]: value }
  if (key === 'theme') applyTheme()
  clearTimeout(timers.get(key))
  // 连续拖动排序、切换列时合并成一次保存。
  timers.set(key, setTimeout(() => {
    timers.delete(key)
    void write(`/auth/preferences/${encodeURIComponent(key)}/`, { value }, requestKey(), 'put').catch(() => undefined)
  }, delay))
}

const media = typeof window !== 'undefined' && window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null
export function resolvedMode(theme: Theme) {
  return theme.mode === 'system' ? (media?.matches ? 'dark' : 'light') : theme.mode
}
export function applyTheme() {
  const theme = { ...defaultTheme, ...preference<Partial<Theme>>('theme', {}) }
  const root = document.documentElement
  const mode = resolvedMode(theme)
  root.classList.toggle('dark', mode === 'dark')
  root.dataset.theme = mode
  root.dataset.density = theme.density
  localStore.set('theme-cache', JSON.stringify(theme))
}
// 登录前（或偏好还没读到）先用本机缓存的主题。
export function applyCachedTheme() {
  try { preferences.value = { ...preferences.value, theme: JSON.parse(localStore.get('theme-cache') || '{}') } } catch { /* 缓存损坏时用默认主题 */ }
  applyTheme()
}
media?.addEventListener?.('change', applyTheme)
