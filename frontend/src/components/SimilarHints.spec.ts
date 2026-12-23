import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import SimilarHints from './SimilarHints.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))
beforeEach(() => { vi.resetAllMocks() })
const candidate = (id: number, verdict: string) => ({ id, code: `M${id}`, name: '气缸', specification: 'SC50-100', verdict, reason: '型号一致' })
const open = async (candidates: unknown[], status = { ready: true, name: '测试AI' }) => {
  vi.mocked(read).mockResolvedValue(status)
  const wrapper = mount(SimilarHints, {
    props: { hints: [{ row: 2, target: { name: '气缸支架', specification: 'SC50x100', price: '9' }, candidates: candidates as never }] },
    global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' } } },
  })
  await flushPromises()
  return wrapper
}

it('程序能判断的直接提示，不读 AI 状态也不给 AI 按钮', async () => {
  const wrapper = await open([candidate(1, 'same')])
  expect(wrapper.text()).toContain('可能已有')
  expect(wrapper.text()).toContain('M1')
  expect(wrapper.find('button').exists()).toBe(false)
  expect(read).not.toHaveBeenCalled()
})

it('拿不准的点了才问 AI，只发物料字段和拿不准的候选', async () => {
  const wrapper = await open([candidate(1, 'same'), candidate(2, 'unsure')])
  expect(write).not.toHaveBeenCalled()
  expect(wrapper.text()).toContain('名称、规格、品牌发给 AI（测试AI）')
  vi.mocked(write).mockResolvedValue({ results: [{ id: 2, verdict: 'different', reason: '一个是支架' }] })
  await wrapper.get('button').trigger('click')
  await flushPromises()
  const body = vi.mocked(write).mock.calls[0]![1] as { target: object; candidates: number[] }
  expect(body.candidates).toEqual([2])
  expect(body.target).not.toHaveProperty('price')
  expect(wrapper.text()).toContain('AI：可能不同。一个是支架')
})

it('AI 没启用时提示照常显示', async () => {
  const wrapper = await open([candidate(2, 'unsure')], { ready: false, name: '' })
  expect(wrapper.text()).toContain('M2')
  expect(wrapper.find('button').exists()).toBe(false)
})
