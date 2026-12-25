import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, expect, it, vi } from 'vitest'
import AssistantSkills from './AssistantSkills.vue'
import { read, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
const own = { id: 4, title: '急料找谁', when: '急料', body: '找老王', roles: ['purchaser'], enabled: true, updated_at: 't1' }
const listing = { company: [own], built_in: [{ title: '登记发货', when: '发货', say: 'A 项目今天发货', manual: ['发货时三个日期怎么填'], link: '', acts: true }], unanswered: [{ text: '食堂几点开饭', count: 2 }], terms: [{ id: 8, phrase: '老厂线', kind: '项目', label: 'P1 甲线' }], chapters: 120 }
const render = async () => {
  const wrapper = mount(AssistantSkills, { global: { plugins: [ElementPlus], stubs: { teleport: true, transition: false } } })
  await flushPromises()
  return wrapper
}
const button = (wrapper: Awaited<ReturnType<typeof render>>, text: string) => wrapper.findAll('button').find(item => item.text() === text)!
beforeEach(() => { vi.clearAllMocks(); vi.mocked(read).mockResolvedValue(listing); vi.mocked(write).mockResolvedValue({}) })

it('答不上来的问题可以直接写成技能；修改带上原来的版本', async () => {
  const wrapper = await render()
  expect(wrapper.text()).toContain('问了 2 次')
  await button(wrapper, '写成技能').trigger('click')
  await wrapper.get('#skill-form input').setValue('午餐时间')
  await wrapper.get('#skill-form textarea').setValue('12:00 开饭')
  await wrapper.get('#skill-form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]!.slice(0, 2)).toEqual(['/business/assistant/skills/', { title: '午餐时间', when: '食堂几点开饭', body: '12:00 开饭', roles: [], enabled: true, updated_at: undefined }].map(value => typeof value === 'string' ? value : JSON.parse(JSON.stringify(value))))
  await button(wrapper, '修改').trigger('click')
  await wrapper.get('#skill-form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[1]!.slice(0, 2)).toEqual(['/business/assistant/skills/4/', { title: '急料找谁', when: '急料', body: '找老王', roles: ['purchaser'], enabled: true, updated_at: 't1' }])
})

it('AI 整理出来的是草稿，逐条核对才保存', async () => {
  const wrapper = await render()
  await button(wrapper, '让 AI 学公司文件').trigger('click')
  await wrapper.get('.skill-source').setValue('住宿每晚 300 元')
  vi.mocked(write).mockResolvedValueOnce({ skills: [{ title: '住宿标准', when: '住宿', body: '每晚 300 元', exists: false }] })
  await button(wrapper, '整理').trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('待核对的草稿（1）')
  expect(vi.mocked(write)).toHaveBeenCalledTimes(1)
  await button(wrapper, '核对并保存').trigger('click')
  await wrapper.get('#skill-form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[1]![0]).toBe('/business/assistant/skills/')
  expect(wrapper.text()).not.toContain('待核对的草稿')
})

it('上传公司文件交给 AI 拆成草稿；记错的叫法可以删', async () => {
  const wrapper = await render()
  expect(wrapper.get('.known').text()).toContain('120 节')
  await button(wrapper, '让 AI 学公司文件').trigger('click')
  const chooser = wrapper.get('input[type=file]')
  const file = new File(['x'], '制度.pdf')
  Object.defineProperty(chooser.element, 'files', { value: [file] })
  await chooser.trigger('change')
  vi.mocked(write).mockResolvedValueOnce({ skills: [{ title: '住宿标准', when: '', body: '300 元', exists: false }] })
  await button(wrapper, '整理').trigger('click')
  await flushPromises()
  expect((vi.mocked(write).mock.calls[0]![1] as FormData).get('file')).toBeTruthy()
  await wrapper.findAll('details button').find(item => item.text() === '删除')!.trigger('click')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[1]![0]).toBe('/business/assistant/terms/8/delete/')
})
