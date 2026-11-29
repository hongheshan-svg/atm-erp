import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import ElementPlus from 'element-plus'
import ProjectAttention from './ProjectAttention.vue'
import { user } from '../session'
import { read } from '../api'
vi.mock('../api', () => ({ read: vi.fn() }))
let cleanup: (() => void) | undefined
async function render(project: Record<string, unknown> = { id: 7, can_manage: false }) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
  const wrapper = mount(ProjectAttention, { attachTo: document.body, props: { project, revision: 1 }, global: { plugins: [ElementPlus, router] } })
  cleanup = () => wrapper.unmount()
  await flushPromises()
  return wrapper
}
// 组件按 matchMedia 判断窄屏：这里让媒体查询跟随 innerWidth，窗口 resize 时发出 change。
function followInnerWidth() {
  vi.stubGlobal('matchMedia', (query: string) => {
    const max = Number(/max-width:\s*(\d+)px/.exec(query)?.[1] ?? Infinity)
    return {
      get matches() { return window.innerWidth <= max },
      addEventListener: (_: string, listener: () => void) => window.addEventListener('resize', listener),
      removeEventListener: (_: string, listener: () => void) => window.removeEventListener('resize', listener),
    }
  })
}
beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('innerWidth', 1440)
  followInnerWidth()
  user.value = { id: 9, roles: ['mechanical_engineer'] }
  vi.mocked(read).mockResolvedValue({
    tasks: 3, shortage: 2, acceptance: 1, drafts: 3, approvals: 3, receipts: 3, partial: 3,
  })
})
afterEach(() => { cleanup?.(); cleanup = undefined; vi.unstubAllGlobals() })
it('工程师摘要通过单次聚合接口查询，仅展示当前项目技术事项', async () => {
  const wrapper = await render()
  expect(read).toHaveBeenCalledTimes(1)
  expect(read).toHaveBeenCalledWith('/business/projects/7/attention/')
  expect(wrapper.findAll('a').map(link => link.text())).toEqual(['未完成任务3 项', '缺料明细2 行', '待验收任务1 项'])
  expect(wrapper.get('.attention-details').isVisible()).toBe(true)
  expect(wrapper.find('.attention-toggle').exists()).toBe(false)
  expect(wrapper.findAll('a')[0]!.attributes('href')).toBe('/projects/7?tab=tasks&section=tasks&attention=open-tasks')
})
it('手机默认紧凑摘要，明确展开收起入口保留七类事项和项目链接，不重复查询', async () => {
  vi.stubGlobal('innerWidth', 390)
  user.value = { roles: ['admin'] }
  const wrapper = await render()
  expect(read).toHaveBeenCalledTimes(1)
  const button = wrapper.get('.attention-toggle')
  expect(button.attributes('aria-label')).toBe('展开项目待办')
  expect(button.text()).toBe('展开 ▾')
  expect(button.attributes('aria-expanded')).toBe('false')
  expect(button.attributes('aria-controls')).toBe(wrapper.get('.attention-details').attributes('id'))
  expect(wrapper.get('.attention-details').isVisible()).toBe(false)
  expect(wrapper.get('.compact-summary').text()).toBe('任务 3 项 · 缺料 2 行 · 验收 1 项')
  expect(button.attributes('title')).toBe('展开查看 7 类事项及入口')
  expect(wrapper.find('.attention-help').exists()).toBe(false)
  const calls = vi.mocked(read).mock.calls.length
  await button.trigger('click')
  expect(button.attributes('aria-label')).toBe('收起项目待办')
  expect(button.attributes('aria-expanded')).toBe('true')
  expect(wrapper.findAll('a')).toHaveLength(7)
  expect(wrapper.findAll('a').every(link => link.isVisible() && link.attributes('href')?.startsWith('/projects/7?'))).toBe(true)
  await button.trigger('click')
  expect(wrapper.get('.attention-details').isVisible()).toBe(false)
  expect(read).toHaveBeenCalledTimes(calls)
})
it('手机收起后切换桌面宽度仍完整展开', async () => {
  vi.stubGlobal('innerWidth', 390)
  const wrapper = await render()
  expect(wrapper.get('.attention-details').isVisible()).toBe(false)
  vi.stubGlobal('innerWidth', 1440)
  window.dispatchEvent(new Event('resize'))
  await flushPromises()
  expect(wrapper.get('.attention-details').isVisible()).toBe(true)
  expect(wrapper.find('.attention-toggle').exists()).toBe(false)
})
it('手机收起时也提示摘要加载失败，不把未知缺料数量显示为零', async () => {
  vi.stubGlobal('innerWidth', 390)
  vi.mocked(read).mockRejectedValue(new Error('读取缺料失败'))
  const wrapper = await render()
  expect(wrapper.get('.compact-error').isVisible()).toBe(true)
  expect(wrapper.get('.compact-summary').text()).toContain('缺料 — 行')
  await wrapper.get('.attention-toggle').trigger('click')
  expect(wrapper.get('[role="alert"]').text()).toContain('读取缺料失败')
})
it('兼采购增加收货进度；兼采购经理才增加待批准，链接继续携带项目与状态', async () => {
  user.value = { roles: ['mechanical_engineer', 'purchaser'] }
  const wrapper = await render()
  expect(wrapper.text()).toContain('待收货采购')
  expect(wrapper.text()).not.toContain('待批准采购')
  user.value = { roles: ['mechanical_engineer', 'purchase_manager'] }
  await flushPromises()
  expect(read).toHaveBeenLastCalledWith('/business/projects/7/attention/')
  expect(wrapper.findAll('a').find(link => link.text().includes('待批准采购'))!.attributes('href')).toBe('/projects/7?tab=purchases&attention=submitted')
  // 采购读者额外看到未提交的采购草稿，点击进入项目采购页签的草稿筛选。
  expect(wrapper.findAll('a').find(link => link.text().includes('采购草稿'))!.attributes('href')).toBe('/projects/7?tab=purchases&attention=draft')
  expect(wrapper.text()).not.toContain('金额')
})
it('失败显示未加载和错误，不把失败伪装成零', async () => {
  vi.mocked(read).mockRejectedValue(new Error('读取缺料失败'))
  const wrapper = await render()
  expect(wrapper.get('[role="alert"]').text()).toContain('读取缺料失败')
  expect(wrapper.findAll('a').map(link => link.text())).toEqual(['未完成任务— 项', '缺料明细— 行', '待验收任务— 项'])
})
it('项目切换期间过期请求不能覆盖新项目摘要', async () => {
  const finish: (() => void)[] = []
  vi.mocked(read).mockImplementation(path => path.includes('/7/')
    ? new Promise(resolve => { finish.push(() => resolve({ tasks: 999, shortage: 999, acceptance: 999 })) })
    : Promise.resolve({ tasks: 8, shortage: 0, acceptance: 8 }))
  const wrapper = await render()
  await wrapper.setProps({ project: { id: 8 }, revision: 2 })
  await flushPromises()
  finish.forEach(resolve => resolve())
  await flushPromises()
  expect(wrapper.text()).not.toContain('999')
  expect(wrapper.findAll('a')[0]!.attributes('href')).toContain('/projects/8?')
})
it('各类待办全为 0 时只留一行「无待办事项」，手机也不再给展开按钮', async () => {
  vi.mocked(read).mockResolvedValue({ tasks: 0, shortage: 0, acceptance: 0 })
  const wrapper = await render()
  expect(wrapper.text()).toBe('项目待办无待办事项')
  expect(wrapper.findAll('a')).toHaveLength(0)
  wrapper.unmount()
  vi.stubGlobal('innerWidth', 390)
  const phone = await render()
  expect(phone.find('.attention-toggle').exists()).toBe(false)
  expect(phone.get('.attention-empty').text()).toBe('无待办事项')
})
it('计数为 0 的类别不显示胶囊，只提示其余几类无待办', async () => {
  vi.mocked(read).mockResolvedValue({ tasks: 2, shortage: 0, acceptance: 0 })
  const wrapper = await render()
  expect(wrapper.findAll('a').map(link => link.text())).toEqual(['未完成任务2 项'])
  expect(wrapper.get('.attention-zero').text()).toBe('其余 2 类无待办')
})
