import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import type { Component } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import ElementPlus from 'element-plus'
import InventoryPage from './InventoryPage.vue'
import ProjectPage from './ProjectPage.vue'
import BOMPage from './BOMPage.vue'
import SettingsPage from './SettingsPage.vue'
import ResourcePanel from '../components/ResourcePanel.vue'
import ActionDialog from '../components/ActionDialog.vue'
import { user } from '../session'
import { read } from '../api'
import { primaryActions } from '../row-actions'

vi.mock('../api', () => ({ read: vi.fn(), all: vi.fn(), write: vi.fn(), download: vi.fn() }))
const project = { id: 7, code: 'PRJ-7', name: '装配线', status: 'active', can_manage: true, equipment_quantity: 2, can_edit_bom: true }
async function render(component: Component, path: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/projects/:id', component: { template: '<div />' } }, { path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
  await router.push(path)
  const wrapper = mount(component, { global: {
    plugins: [ElementPlus, router],
    stubs: { ResourcePanel: true, ActionDialog: true, ProjectAttention: true, ProcessSteps: true, BOMDemand: true, BudgetPanel: true, CodingRules: true, RemoteSelect: true },
  } })
  await flushPromises()
  return { wrapper, router }
}
beforeEach(() => {
  vi.clearAllMocks(); localStorage.clear(); sessionStorage.clear()
  user.value = { id: 11, roles: ['warehouse'] }
  vi.mocked(read).mockImplementation(async path => {
    if (path.endsWith('/locations/')) return ['主仓']
    if (path === '/business/projects/') return { results: [], count: 0 }
    return project
  })
})
it('库存从日常入口进入原采购收货，保留项目并覆盖部分收货状态', async () => {
  const { wrapper, router } = await render(InventoryPage, '/inventory?section=receipts&project=7')
  let panel = wrapper.findComponent(ResourcePanel)
  expect(panel.props()).toMatchObject({ resource: 'purchases', params: { project: 7, status: 'approved' }, allowCreate: false })
  await wrapper.get('[aria-label="收货进度"]').findAll('a')[1]!.trigger('click')
  await flushPromises()
  panel = wrapper.findComponent(ResourcePanel)
  expect(panel.props('params')).toEqual({ project: 7, status: 'partial' })
  // 「采购收货」已是下方页签，日常入口不再重复：保留领料、退料、按 BOM 领料与扫码作业台。
  expect(wrapper.get('[aria-label="日常库存操作"]').findAll('a').map(link => link.text())).toEqual(['项目领料', '项目退料', '按 BOM 领料', '扫码作业台'])
  await wrapper.get('[aria-label="日常库存操作"]').findAll('a')[1]!.trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.query).toMatchObject({ project: '7', intent: 'return', section: 'moves' })
  expect(wrapper.findComponent(ResourcePanel).props()).toMatchObject({ resource: 'moves', params: { project: 7, kind: 'issue' } })
  expect(wrapper.text()).toContain('选择原领料流水')
  wrapper.unmount()
})
it('日常库存不显示新建期初，领料与退料成为行内主动作', async () => {
  user.value = { id: 1, roles: ['admin'] }
  const { wrapper } = await render(InventoryPage, '/inventory?section=stocks')
  expect(wrapper.findComponent(ResourcePanel).props('allowCreate')).toBe(false)
  expect(wrapper.findAll('a').some(link => link.attributes('href') === '/settings?section=initialization')).toBe(true)
  expect(primaryActions).toContain('领料')
  expect(primaryActions).toContain('退料')
  wrapper.unmount()
})
it('采购读者不获得仓管日常动作入口', async () => {
  user.value = { id: 2, roles: ['purchaser'] }
  const { wrapper } = await render(InventoryPage, '/inventory?section=receipts')
  expect(wrapper.find('[aria-label="日常库存操作"]').exists()).toBe(false)
  expect(wrapper.find('#tab-receipts').exists()).toBe(false)
  wrapper.unmount()
})
it('项目摘要进入任务和采购时带状态筛选，可清除恢复当前项目完整列表', async () => {
  user.value = { id: 1, roles: ['admin'] }
  const { wrapper, router } = await render(ProjectPage, '/projects/7?tab=tasks&section=tasks&attention=open-tasks')
  expect(wrapper.findComponent(ResourcePanel).props('params')).toEqual({ project: 7, status: 'open' })
  await router.push('/projects/7?tab=purchases&attention=submitted')
  await flushPromises()
  expect(wrapper.findComponent(ResourcePanel).props('params')).toEqual({ project: 7, status: 'submitted' })
  await wrapper.get('.attention-filter button').trigger('click')
  await flushPromises()
  expect(wrapper.findComponent(ResourcePanel).props('params')).toEqual({ project: 7 })
  expect(router.currentRoute.value.path).toBe('/projects/7')
  wrapper.unmount()
})
it('工程师直接访问采购摘要地址仍不会加载采购页签，也不获得验收按钮', async () => {
  user.value = { id: 2, roles: ['mechanical_engineer'] }
  const { wrapper, router } = await render(ProjectPage, '/projects/7?tab=purchases&attention=submitted')
  expect(wrapper.find('#tab-purchases').exists()).toBe(false)
  expect(wrapper.findAllComponents(ResourcePanel).some(panel => panel.props('resource') === 'purchases')).toBe(false)
  await router.push('/projects/7?tab=tasks&section=tasks&attention=acceptance')
  await flushPromises()
  expect(wrapper.findComponent(ResourcePanel).props('params')).toEqual({ project: 7, kind: 'acceptance', status: 'open' })
  expect(wrapper.text()).not.toContain('前往交付批次登记验收')
  wrapper.unmount()
})
it('BOM 的继续查看入口重新校验权限并切换项目上下文', async () => {
  user.value = { id: 2, roles: ['mechanical_engineer'] }
  sessionStorage.setItem('current-project-2', '7')
  const { wrapper, router } = await render(BOMPage, '/bom')
  expect(read).toHaveBeenCalledWith('/business/projects/7/')
  const link = wrapper.findAll('a').find(item => item.text().includes('继续查看当前项目'))!
  expect(link.text()).toContain('装配线')
  await link.trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.query.project).toBe('7')
  expect(wrapper.findComponent({ name: 'BOMDemand' }).props('projectId')).toBe(7)
  wrapper.unmount()
})
it('BOM 不显示已失去权限的上次项目名称', async () => {
  sessionStorage.setItem('current-project-11', '7')
  vi.mocked(read).mockRejectedValue(new Error('无权限'))
  const { wrapper } = await render(BOMPage, '/bom')
  expect(wrapper.text()).not.toContain('装配线')
  expect(wrapper.text()).not.toContain('继续查看当前项目')
  wrapper.unmount()
})
it('管理员初始化复用原期初命令，完成后给出库存去向', async () => {
  user.value = { id: 1, roles: ['admin'] }
  const { wrapper } = await render(SettingsPage, '/settings?section=initialization')
  await wrapper.get('[aria-label="管理员初始化"]').findAll('button').find(button => button.text() === '期初入库')!.trigger('click')
  await flushPromises()
  const dialog = wrapper.findComponent(ActionDialog)
  expect(dialog.props('command')).toMatchObject({ title: '期初入库', path: '/business/stocks/opening/' })
  dialog.vm.$emit('saved')
  await flushPromises()
  expect(wrapper.text()).toContain('期初库存已登记')
  expect(user.value?.id).toBe(1)
  wrapper.unmount()
})
it('非管理员不能进入期初初始化；设置仍提供再次查看岗位指引', async () => {
  const { wrapper } = await render(SettingsPage, '/settings?section=initialization')
  expect(wrapper.find('[aria-label="管理员初始化"]').exists()).toBe(false)
  expect(wrapper.findAll('a').some(link => link.attributes('href') === '/workbench?guide=show')).toBe(true)
  wrapper.unmount()
})
it('BOM 默认列出所有状态及第十个以后的项目，点击卡片进入相应 BOM', async () => {
  user.value = { id: 2, roles: ['mechanical_engineer'] }
  const results = [
    ...Array.from({ length: 10 }, (_, id) => ({ id: id + 20, code: `P${id}`, name: '同名项目', status: 'active' })),
    project,
    { id: 8, code: 'PRJ-8', name: '已结项目', status: 'closed' },
    { id: 9, code: 'PRJ-9', name: '新需求', status: 'draft', customer_name: '甲客户', due_date: '2026-12-01' },
    { id: 10, code: 'PRJ-10', name: '交付项目', status: 'delivering' },
    { id: 11, code: 'PRJ-11', name: '验收项目', status: 'warranty' },
    { id: 12, code: 'PRJ-12', name: '取消项目', status: 'cancelled' },
  ]
  vi.mocked(read).mockResolvedValueOnce({ results, count: results.length })
  const { wrapper, router } = await render(BOMPage, '/bom')
  const links = wrapper.get('.bom-landing').findAll('a')
  expect(links).toHaveLength(results.length)
  expect(links.slice(10).map(link => link.get('.status-badge').text())).toEqual(['执行中', '已结项', '需求中', '交付中', '已验收', '已取消'])
  expect(links[12]!.text()).toContain('甲客户')
  expect(links[12]!.text()).toContain('交期 2026-12-01')
  await links[10]!.trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.query.project).toBe('7')
  expect(wrapper.findComponent({ name: 'BOMDemand' }).props('projectId')).toBe(7)
  wrapper.unmount()
})
it('BOM 按组翻页，查看已完成项目返回时保留进度，切换分组回到第一页', async () => {
  const closed = { ...project, status: 'closed' }
  vi.mocked(read).mockImplementation(async (path, params) => {
    if (path.endsWith('/7/')) return closed
    return params?.phase === 'completed' ? { count: 51, results: [closed] } : { count: 0, results: [] }
  })
  const { wrapper } = await render(BOMPage, '/bom')
  const choose = async (label: string) => {
    await wrapper.findAll('[aria-label="项目进度"] button').find(b => b.text() === label)!.trigger('click')
    await flushPromises()
  }
  await choose('已完成')
  await wrapper.get('.pager-compact button:last-child').trigger('click')
  await flushPromises()
  const query = { ordering: 'phase', phase: 'completed', page: 2, page_size: 50 }
  expect(read).toHaveBeenLastCalledWith('/business/projects/', query)
  await wrapper.get('.bom-landing a').trigger('click')
  await flushPromises()
  expect(wrapper.findComponent({ name: 'BOMDemand' }).props('status')).toBe('closed')
  await wrapper.get('.module-toolbar-target button').trigger('click')
  await flushPromises()
  expect(read).toHaveBeenLastCalledWith('/business/projects/', query)
  await choose('进行中')
  expect(read).toHaveBeenLastCalledWith('/business/projects/', { ...query, phase: 'ongoing', page: 1 })
  expect(wrapper.text()).toContain('当前分组暂无项目')
  wrapper.unmount()
})
it('BOM 切换分组时忽略过期结果，读取失败可重试', async () => {
  let resolveOld!: (data: unknown) => void
  vi.mocked(read).mockReturnValueOnce(new Promise(resolve => { resolveOld = resolve }))
    .mockRejectedValueOnce(new Error('未能读取项目'))
    .mockResolvedValueOnce({ count: 1, results: [{ ...project, name: '已终止', status: 'cancelled' }] })
  const { wrapper } = await render(BOMPage, '/bom')
  await wrapper.get('[aria-label="项目进度"] button:last-child').trigger('click')
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('项目加载失败')
  await wrapper.get('[role="alert"] button').trigger('click')
  await flushPromises()
  resolveOld({ count: 1, results: [project] })
  await flushPromises()
  expect(wrapper.get('.bom-landing a').text()).toContain('已终止')
  expect(wrapper.text()).not.toContain('装配线')
  wrapper.unmount()
})
it('设置页将 AI 识别、岗位助手与助手技能合并为单一「AI 与助手」页签并兼容旧链接跳转', async () => {
  user.value = { id: 1, roles: ['admin'] }
  vi.mocked(read).mockImplementation(async (path: string) => {
    if (path === '/business/agents/settings/') return { agents: [] }
    if (path === '/business/auto-rules/') return { rules: [], gaps: [] }
    if (path === '/business/assistant/skills/') return { chapters: 0, built_in: [], company: [], terms: [], unanswered: [] }
    if (path === '/core/ai/settings/') return { enabled: false, provider: '', base_url: '', model: '', documents: false, tested: null, providers: [], key_configured: false, document: null }
    if (path === '/core/ai/usage/') return { month: '2026-12', priced: false, unpriced_calls: 0, limit: null, near: false, reached: false, total: { calls: 0, failed: 0, tokens_in: 0, tokens_out: 0, cost: '0.00' }, by_purpose: [], by_model: [], by_person: [] }
    return { results: [], count: 0 }
  })
  const { wrapper, router } = await render(SettingsPage, '/settings?section=agents')
  await flushPromises()
  expect(router.currentRoute.value.query).toMatchObject({ section: 'ai', sub: 'agents' })
  const tabLabels = wrapper.findAll('[role="tab"]').map(node => node.text())
  expect(tabLabels).toContain('AI 与助手')
  expect(tabLabels).not.toContain('AI 识别')
  expect(tabLabels).not.toContain('岗位助手')
  expect(tabLabels).not.toContain('助手技能')
  expect(wrapper.find('[aria-label="AI 与助手分类"] [aria-selected="true"]').text()).toContain('岗位助手与自动规则')
  await wrapper.findAll('[aria-label="AI 与助手分类"] button').find(b => b.text().includes('助手技能'))!.trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.query).toMatchObject({ section: 'ai', sub: 'skills' })
  await wrapper.findAll('[aria-label="AI 与助手分类"] button').find(b => b.text().includes('模型与识别'))!.trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.query.section).toBe('ai')
  expect(router.currentRoute.value.query.sub).toBeUndefined()
  wrapper.unmount()
})
