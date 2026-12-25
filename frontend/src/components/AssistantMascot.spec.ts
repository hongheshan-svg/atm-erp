import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import AssistantMascot from './AssistantMascot.vue'
import { read, saveBlob, write } from '../api'
import { begin } from '../doing'
import { sort } from '../utils/dropped'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), saveBlob: vi.fn() }))
const card = { id: 7, round: 2, title: '填工时：5 小时', detail: '任务：<img src=x>', link: '/projects/3', info: false, buttons: [{ key: 'ok', text: '确认', main: true }, { key: 'no', text: '取消', main: false }] }
vi.mock('../doing', () => ({ begin: vi.fn() }))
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

it('要填表的事：说不准时列出来选，选定后打开表单由本人提交，保存后回到对话', async () => {
  await render()
  const run = vi.fn().mockResolvedValue({ text: '已打开“编辑”。', command: { title: '编辑', subject: 'C2', path: '/business/partners/2/', fields: [{ key: 'name', label: '名称' }], initial: { name: '乙' } } })
  vi.mocked(begin).mockResolvedValueOnce({ text: '是哪一条？', choices: [{ label: '乙精机', run }] })
  vi.mocked(write).mockResolvedValueOnce(state({ reply: '我来打开对应的表单。', form: '改精机资料' }))
  await wrapper.get('textarea').setValue('改精机资料')
  await wrapper.get('form').trigger('submit')
  await vi.waitFor(() => expect(wrapper.find('.mascot-choices button').exists()).toBe(true))
  expect(begin).toHaveBeenCalledWith('改精机资料')
  await wrapper.get('.mascot-choices button').trigger('click')
  await vi.waitFor(() => expect(wrapper.findComponent({ name: 'ActionDialog' }).exists()).toBe(true))
  expect(wrapper.find('.mascot-panel').exists()).toBe(false)
  wrapper.findComponent({ name: 'ActionDialog' }).vm.$emit('saved', { code: 'C2' })
  await flushPromises()
  expect(wrapper.text()).toContain('办好了：编辑 · C2')
})

it('只把站内路径变成链接', async () => {
  vi.mocked(write).mockResolvedValue(state({ intro: '[打开甲](/projects/3) [坏的](//evil.test) [外链](https://evil.test)' }))
  await render()
  expect(wrapper.findAll('.bubble a').map(link => link.attributes('href'))).toEqual(['/projects/3'])
})

it('一次拖进来很多文件：逐份识别，没成的留下重发且不会办两次', async () => {
  await render()
  vi.mocked(write).mockClear()
  const files = [new File(['a'], '送货单.jpg'), new File(['b'], '供应商名单.xlsx'), new File(['c'], '说明.exe')]
  vi.mocked(write).mockResolvedValueOnce(state({ reply: '请核对卡片' })).mockRejectedValueOnce(new Error('网络断开'))
  await wrapper.get('.mascot-panel').trigger('drop', { dataTransfer: { items: [], files } })
  await flushPromises()
  expect(wrapper.get('.mascot-error').text()).toContain('说明.exe')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write)).toHaveBeenCalledTimes(2)
  expect(wrapper.text()).toContain('2 份都看过了，1 份没有办成')
  expect(wrapper.get('.mascot-picked').text()).toContain('供应商名单.xlsx')
  const key = vi.mocked(write).mock.calls[1]![2]
  expect(key).not.toBe(vi.mocked(write).mock.calls[0]![2])
  expect(sort([new File([''], '.DS_Store'), new File([''], '~$表.xlsx'), new File([''], '表.xlsx')])).toMatchObject({ files: [{ name: '表.xlsx' }], skipped: [] })
})
