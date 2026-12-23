import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import WeComBotPanel from './WeComBotPanel.vue'
import { read, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
const saved = { enabled: true, bot_id: 'bot-1', secret_configured: true, connected: false, message: '密钥错误', unbound: ['张三', '李四'] }

const waiting = { waiting: [{ account: 'wx-1', said: '张三', suggested: 7 }], people: [{ id: 7, name: '张三' }] }
const answer = (bot: object) => vi.mocked(read).mockImplementation(async (path: string) => (path.includes('bindings') ? waiting : bot) as never)

beforeEach(() => { vi.clearAllMocks(); answer(saved); vi.mocked(write).mockResolvedValue({ ...saved, connected: true }) })

it('显示连不上的原因和还没绑定的人，密钥留空不提交', async () => {
  const wrapper = mount(WeComBotPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  expect(wrapper.get('[role="status"]').text()).toBe('密钥错误')
  expect(wrapper.text()).toContain('还没绑定企业微信：张三、李四')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]![1]).toEqual({ enabled: true, bot_id: 'bot-1', reports: false })
  expect(wrapper.get('[role="status"]').text()).toBe('已连上')
  wrapper.unmount()
})

it('自动更新状态时不冲掉正在填的内容', async () => {
  vi.useFakeTimers()
  const wrapper = mount(WeComBotPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  await wrapper.get('input[type="password"]').setValue('new-secret')
  answer({ ...saved, connected: true })
  await vi.advanceTimersByTimeAsync(10_000)
  expect(wrapper.get('[role="status"]').text()).toBe('已连上')
  expect((wrapper.get('input[type="password"]').element as HTMLInputElement).value).toBe('new-secret')
  wrapper.unmount()
  vi.useRealTimers()
})

it('同名的预选好，点一下就绑定', async () => {
  const wrapper = mount(WeComBotPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  expect(wrapper.get('[aria-label="等待绑定"]').text()).toContain('对方自称“张三”')
  await wrapper.findAll('button').find(b => b.text() === '绑定')!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/chat/bindings/', { account: 'wx-1', user: 7 }, expect.any(String))
  wrapper.unmount()
})
