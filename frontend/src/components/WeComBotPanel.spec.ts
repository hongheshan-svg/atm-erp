import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import WeComBotPanel from './WeComBotPanel.vue'
import { read, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
const saved = { enabled: true, bot_id: 'bot-1', secret_configured: true, connected: false, message: '密钥错误', unbound: ['张三', '李四'] }

beforeEach(() => { vi.clearAllMocks(); vi.mocked(read).mockResolvedValue(saved); vi.mocked(write).mockResolvedValue({ ...saved, connected: true }) })

it('显示连不上的原因和还没绑定的人，密钥留空不提交', async () => {
  const wrapper = mount(WeComBotPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  expect(wrapper.get('[role="status"]').text()).toBe('密钥错误')
  expect(wrapper.text()).toContain('还没绑定企业微信：张三、李四')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]![1]).toEqual({ enabled: true, bot_id: 'bot-1' })
  expect(wrapper.get('[role="status"]').text()).toBe('已连上')
  wrapper.unmount()
})

it('自动更新状态时不冲掉正在填的内容', async () => {
  vi.useFakeTimers()
  const wrapper = mount(WeComBotPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  await wrapper.get('input[type="password"]').setValue('new-secret')
  vi.mocked(read).mockResolvedValue({ ...saved, connected: true })
  await vi.advanceTimersByTimeAsync(10_000)
  expect(wrapper.get('[role="status"]').text()).toBe('已连上')
  expect((wrapper.get('input[type="password"]').element as HTMLInputElement).value).toBe('new-secret')
  wrapper.unmount()
  vi.useRealTimers()
})
