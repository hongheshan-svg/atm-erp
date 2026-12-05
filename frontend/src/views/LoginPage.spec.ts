import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import LoginPage from './LoginPage.vue'
import { read } from '../api'
import { login } from '../session'

vi.mock('../api', () => ({ read: vi.fn() }))
vi.mock('../session', () => ({ login: vi.fn(), wecomLogin: vi.fn() }))

const originalCredentials = navigator.credentials
const originalSecureContext = Object.getOwnPropertyDescriptor(window, 'isSecureContext')
const originalPasswordCredential = Object.getOwnPropertyDescriptor(window, 'PasswordCredential')

beforeEach(() => {
  localStorage.clear()
  vi.mocked(read).mockResolvedValue({ enabled: false })
  vi.mocked(login).mockResolvedValue(undefined)
})

afterEach(() => {
  vi.resetAllMocks()
  localStorage.clear()
  Object.defineProperty(navigator, 'credentials', { configurable: true, value: originalCredentials })
  if (originalSecureContext) Object.defineProperty(window, 'isSecureContext', originalSecureContext)
  if (originalPasswordCredential) Object.defineProperty(window, 'PasswordCredential', originalPasswordCredential)
  else delete (window as Window & { PasswordCredential?: unknown }).PasswordCredential
})

async function renderLogin() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/login', component: LoginPage },
      { path: '/workbench', component: { template: '<div>workbench</div>' } },
    ],
  })
  await router.push('/login')
  await router.isReady()
  const pushSpy = vi.spyOn(router, 'push')
  const replaceSpy = vi.spyOn(router, 'replace')
  const wrapper = mount(LoginPage, { global: { plugins: [ElementPlus, router] } })
  await flushPromises()
  return { wrapper, router, pushSpy, replaceSpy }
}

it('默认保持登录 30 天、回填记住的用户名，并在 HTTPS 下等待浏览器保存凭据后再 push 跳转', async () => {
  localStorage.setItem('remembered_username', 'buyer')
  const events: string[] = []
  let finishStore!: () => void
  const store = vi.fn((_credential: unknown) => new Promise<void>((resolve) => {
    events.push('store:start')
    finishStore = () => {
      events.push('store:done')
      resolve()
    }
  }))
  class FakePasswordCredential {
    id: string
    password: string
    constructor(data: { id: string; password: string }) {
      this.id = data.id
      this.password = data.password
    }
  }
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true })
  Object.defineProperty(window, 'PasswordCredential', { configurable: true, value: FakePasswordCredential })
  Object.defineProperty(navigator, 'credentials', { configurable: true, value: { store } })

  const { wrapper, pushSpy, replaceSpy } = await renderLogin()
  const form = wrapper.get('form')
  expect(form.attributes('method')).toBe('post')
  expect(form.attributes('action')).toBe('/erp/login')
  expect((wrapper.get('input[name="username"]').element as HTMLInputElement).value).toBe('buyer')
  expect((wrapper.get('input[type="checkbox"]').element as HTMLInputElement).checked).toBe(true)

  // 切到显示密码后提交，提交瞬间应恢复为 type="password" 便于浏览器密码管理器识别。
  await wrapper.get('input[name="password"]').setValue('Secret-123')
  await wrapper.get('button[aria-label="显示密码"]').trigger('click')
  expect(wrapper.get('input[name="password"]').attributes('type')).toBe('text')

  const submitting = form.trigger('submit')
  await flushPromises()
  expect(wrapper.get('input[name="password"]').attributes('type')).toBe('password')
  expect(login).toHaveBeenCalledWith('buyer', 'Secret-123', true)
  expect(store).toHaveBeenCalledTimes(1)
  expect(store.mock.calls[0]![0]).toMatchObject({ id: 'buyer', password: 'Secret-123' })
  // 必须等凭据保存完成再跳转，不提前销毁登录表单。
  expect(pushSpy).not.toHaveBeenCalled()

  finishStore()
  await submitting
  await flushPromises()
  expect(events).toEqual(['store:start', 'store:done'])
  expect(pushSpy).toHaveBeenCalledWith('/workbench')
  expect(replaceSpy).not.toHaveBeenCalled()
  expect(localStorage.getItem('remembered_username')).toBe('buyer')
  expect(localStorage.getItem('remember_login')).toBe('1')
  wrapper.unmount()
})

it('取消勾选保持登录时按普通会话登录并清除记住的用户名，内网 HTTP 不报错不阻断', async () => {
  localStorage.setItem('remembered_username', 'buyer')
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: false })

  const { wrapper, pushSpy } = await renderLogin()
  await wrapper.get('input[type="checkbox"]').setValue(false)
  await wrapper.get('input[name="username"]').setValue('sales')
  await wrapper.get('input[name="password"]').setValue('Secret-456')
  await wrapper.get('form').trigger('submit')
  await flushPromises()

  expect(login).toHaveBeenCalledWith('sales', 'Secret-456', false)
  expect(localStorage.getItem('remembered_username')).toBeNull()
  expect(localStorage.getItem('remember_login')).toBe('0')
  expect(pushSpy).toHaveBeenCalledWith('/workbench')
  wrapper.unmount()
})

it('登录失败时不记住用户名也不调用浏览器密码保存', async () => {
  const store = vi.fn()
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true })
  Object.defineProperty(navigator, 'credentials', { configurable: true, value: { store } })
  vi.mocked(login).mockRejectedValue(new Error('用户名或密码不正确，或账号已停用。'))

  const { wrapper, pushSpy } = await renderLogin()
  await wrapper.get('input[name="username"]').setValue('admin')
  await wrapper.get('input[name="password"]').setValue('wrong')
  await wrapper.get('form').trigger('submit')
  await flushPromises()

  expect(store).not.toHaveBeenCalled()
  expect(localStorage.getItem('remembered_username')).toBeNull()
  expect(pushSpy).not.toHaveBeenCalled()
  expect(wrapper.get('[role="alert"]').text()).toContain('用户名或密码不正确')
  wrapper.unmount()
})
