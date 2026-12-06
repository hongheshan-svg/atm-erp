import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { applyCachedTheme, applyTheme, preferences, setPreference } from './preferences'
import { handleGlobalKey } from './shortcuts'
import { write } from './api'

vi.mock('./api', () => ({ read: vi.fn(), write: vi.fn().mockResolvedValue({}) }))
vi.mock('./navigation', () => ({ navigation: () => [{ key: 'workbench' }, { key: 'purchases' }, { key: 'finance' }] }))

beforeEach(() => {
  vi.useFakeTimers()
  localStorage.clear()
  preferences.value = {}
  document.documentElement.classList.remove('dark')
  delete document.documentElement.dataset.theme
  delete document.documentElement.dataset.density
})

afterEach(() => {
  vi.useRealTimers()
  vi.clearAllMocks()
})

it('切换深色主题与紧凑行高会立即生效并缓存到本机，同时防抖同步到服务端', async () => {
  setPreference('theme', { mode: 'dark', density: 'compact' }, 0)
  expect(document.documentElement.classList.contains('dark')).toBe(true)
  expect(document.documentElement.dataset.theme).toBe('dark')
  expect(document.documentElement.dataset.density).toBe('compact')
  expect(JSON.parse(localStorage.getItem('theme-cache') || '{}')).toEqual({ mode: 'dark', density: 'compact' })

  vi.runAllTimers()
  expect(write).toHaveBeenCalledWith('/auth/preferences/theme/', { value: { mode: 'dark', density: 'compact' } }, expect.any(String), 'put')

  // 重新载入页面时从本机缓存立即恢复外观，不闪白。
  preferences.value = {}
  document.documentElement.classList.remove('dark')
  applyCachedTheme()
  expect(document.documentElement.classList.contains('dark')).toBe(true)
  expect(document.documentElement.dataset.density).toBe('compact')

  // 切回浅色与舒适行高。
  preferences.value = { theme: { mode: 'light', density: 'comfortable' } }
  applyTheme()
  expect(document.documentElement.classList.contains('dark')).toBe(false)
  expect(document.documentElement.dataset.density).toBe('comfortable')
})

it('全局快捷键支持 ⌘K 检索、? 帮助和 G+字母模块跳转，输入框内不误触发单键', () => {
  const push = vi.fn()
  const search = vi.fn()
  const help = vi.fn()
  const router = { push } as unknown as Parameters<typeof handleGlobalKey>[1]

  const metaK = new KeyboardEvent('keydown', { key: 'k', metaKey: true, cancelable: true })
  handleGlobalKey(metaK, router, { search, help })
  expect(search).toHaveBeenCalledTimes(1)

  const question = new KeyboardEvent('keydown', { key: '?', cancelable: true })
  handleGlobalKey(question, router, { search, help })
  expect(help).toHaveBeenCalledTimes(1)

  handleGlobalKey(new KeyboardEvent('keydown', { key: 'g', cancelable: true }), router, { search, help })
  handleGlobalKey(new KeyboardEvent('keydown', { key: 'p', cancelable: true }), router, { search, help })
  expect(push).toHaveBeenCalledWith('/purchases')

  // 输入框内按 ? 不弹快捷键帮助。
  const input = document.createElement('input')
  document.body.appendChild(input)
  const insideInput = new KeyboardEvent('keydown', { key: '?', cancelable: true })
  Object.defineProperty(insideInput, 'target', { value: input })
  handleGlobalKey(insideInput, router, { search, help })
  expect(help).toHaveBeenCalledTimes(1)
  input.remove()
})
