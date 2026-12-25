import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import AssistantMascot from './AssistantMascot.vue'
import { read, saveBlob, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), saveBlob: vi.fn() }))
const card = { id: 7, round: 2, title: '填工时：5 小时', detail: '任务：<img src=x>', link: '/projects/3', info: false, buttons: [{ key: 'ok', text: '确认', main: true }, { key: 'no', text: '取消', main: false }] }
const state = (extra = {}) => ({ waiting: 1, cards: [card], messages: [], intro: '我是**小岗**', ideas: ['待办'], ...extra })
let wrapper: ReturnType<typeof mount>
const render = async () => {
  wrapper = mount(AssistantMascot, { attachTo: document.body, global: { plugins: [ElementPlus], stubs: { 'router-link': { props: ['to'], template: '<a :href="to"><slot /></a>' } } } })
  await flushPromises()
  await wrapper.get('.mascot-face').trigger('click')
  await flushPromises()
  return wrapper
}
beforeEach(() => { vi.clearAllMocks(); vi.mocked(read).mockResolvedValue({ waiting: 3 }); vi.mocked(write).mockResolvedValue(state()) })
afterEach(() => wrapper.unmount())

it('角标显示等本人处理的件数，点开看到说明和卡片，内容按文字显示', async () => {
  wrapper = mount(AssistantMascot, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  expect(wrapper.get('.mascot-face').attributes('aria-label')).toBe('打开小岗，有 3 件事等你处理')
  wrapper.unmount()
  await render()
  expect(wrapper.get('.bubble b').text()).toBe('小岗')
  expect(wrapper.get('.mascot-card').text()).toContain('<img src=x>')
  expect(wrapper.find('.mascot-card img').exists()).toBe(false)
  expect(wrapper.get('.mascot-card a').attributes('href')).toBe('/projects/3')
})

it('发送失败把话放回输入框，原样重发沿用同一个标识', async () => {
  await render()
  vi.mocked(write).mockRejectedValueOnce(new Error('网络断开'))
  await wrapper.get('textarea').setValue('今天装配 5 小时')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toBe('今天装配 5 小时')
  expect(wrapper.findAll('.bubble.mine')).toHaveLength(0)
  vi.mocked(write).mockResolvedValueOnce(state({ reply: '请核对卡片', file: { name: '日报.xlsx', data: btoa('PK') } }))
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  const sent = vi.mocked(write).mock.calls.filter(call => call[0].endsWith('/say/'))
  expect(sent).toHaveLength(2)
  expect(sent[0]![2]).toBe(sent[1]![2])
  expect(wrapper.text()).toContain('请核对卡片')
  expect(vi.mocked(saveBlob).mock.calls[0]![1]).toBe('日报.xlsx')
})

it('输入法选字时的回车不发送；点按钮带上卡片版本', async () => {
  await render()
  const box = wrapper.get('textarea')
  await box.setValue('ni hao')
  await box.trigger('keydown', { key: 'Enter', isComposing: true })
  expect(vi.mocked(write).mock.calls.some(call => call[0].endsWith('/say/'))).toBe(false)
  vi.mocked(write).mockResolvedValueOnce(state({ waiting: 0, cards: [], reply: '已登记', finished: true, file: null }))
  await wrapper.findAll('.mascot-actions button')[0]!.trigger('click')
  await flushPromises()
  expect(vi.mocked(write).mock.calls.at(-1)!.slice(0, 2)).toEqual(['/business/assistant/press/', { item: 7, round: 2, button: 'ok' }])
  expect(wrapper.find('.mascot-card').exists()).toBe(false)
  expect(wrapper.text()).toContain('已登记')
})
