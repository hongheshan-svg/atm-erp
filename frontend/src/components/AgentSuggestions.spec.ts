import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import AgentSuggestions from './AgentSuggestions.vue'
import { read, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const item = (values: Record<string, unknown> = {}) => ({
  id: 1, agent: 'purchasing', agent_label: '采购助手', kind: 'order_shortage', kind_label: '缺料下单', title: '有缺料该下单了',
  reason: '最晚下单日已到', facts: [['I1 伺服电机', '缺 5 件']], link: '/bom?project=1', message: '', urgent: true, digest: 'd1', actionable: true,
  ...values,
})
const listing = (values: Record<string, unknown> = {}) => ({
  enabled: true, due: false, alerts: [], assistants: [{ name: 'purchasing', label: '采购助手', checked_at: null, error: '' }],
  items: [item(), item({ id: 2, kind: 'chase', title: '催货', message: '请回复发货日期', actionable: false, urgent: false })],
  ...values,
})

async function render() {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
  const wrapper = mount(AgentSuggestions, { global: { plugins: [ElementPlus, router] } })
  await flushPromises()
  return wrapper
}
const button = (scope: any, text: string) => scope.findAll('button').find((b: any) => b.text() === text)

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(read).mockResolvedValue(listing())
  vi.mocked(write).mockResolvedValue({ done: true, detail: '已办理' })
})

it('没有启用助手时不显示', async () => {
  vi.mocked(read).mockResolvedValue({ enabled: false, due: false, alerts: [], assistants: [], items: [] })
  const wrapper = await render()
  expect(wrapper.find('.agent-box').exists()).toBe(false)
  expect(write).not.toHaveBeenCalled()
})

it('写明原因和依据；只有可执行的建议有确认按钮，确认带上看到的版本', async () => {
  const wrapper = await render()
  const rows = wrapper.findAll('.agent-box li')
  expect(rows[0]!.text()).toContain('紧急')
  expect(rows[0]!.text()).toContain('缺 5 件')
  expect(button(rows[1], '确认')).toBeUndefined()
  expect(button(rows[1], '复制消息')).toBeDefined()
  await button(rows[0], '确认').trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/agents/suggestions/1/confirm/', { digest: 'd1' }, expect.any(String))
})

it('失败后重试沿用同一操作标识；已失效时给出提示', async () => {
  vi.mocked(write).mockRejectedValueOnce(new Error('断网')).mockResolvedValue({ done: false, detail: '这条建议已失效' })
  const warned = vi.spyOn(ElMessage, 'warning')
  const wrapper = await render()
  const confirm = () => button(wrapper.findAll('.agent-box li')[0], '确认').trigger('click')
  await confirm()
  await flushPromises()
  expect(wrapper.find('[role="alert"]').exists()).toBe(true)
  await confirm()
  await flushPromises()
  const calls = vi.mocked(write).mock.calls
  expect(calls[1]![2]).toBe(calls[0]![2])
  expect(warned).toHaveBeenCalledWith('这条建议已失效')
})

it('不用处理可以填原因', async () => {
  const wrapper = await render()
  await button(wrapper.findAll('.agent-box li')[1], '不用处理').trigger('click')
  await wrapper.get('input[aria-label="不用处理的原因"]').setValue(' 已电话确认 ')
  await wrapper.get('.agent-dismiss').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/agents/suggestions/2/dismiss/', { reason: '已电话确认' }, expect.any(String))
})

it('存量巡检只读取本人可查的记录，不启动办理', async () => {
  const wrapper = await render()
  vi.mocked(read).mockResolvedValueOnce({ sources: [{ label: '采购单', count: 3 }], checks: [{ label: '采购助手', summary: '低库存 1 项' }] })
  await button(wrapper, '存量巡检（只读）').trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('低库存 1 项')
  expect(wrapper.text()).toContain('采购单 · 3 条')
  expect(write).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('今天没查过时自动查一次，现在查一遍不带 auto', async () => {
  vi.mocked(read).mockResolvedValueOnce(listing({ due: true, items: [] }))
  const wrapper = await render()
  expect(write).toHaveBeenCalledWith('/business/agents/check/', { auto: true }, expect.any(String))
  expect(write).toHaveBeenCalledTimes(1)
  await button(wrapper, '现在查一遍').trigger('click')
  await flushPromises()
  expect(write).toHaveBeenLastCalledWith('/business/agents/check/', {}, expect.any(String))
})

it('负责人停摆的提示给管理员看', async () => {
  vi.mocked(read).mockResolvedValue({ enabled: false, due: false, alerts: ['采购助手已停止运行：负责人已停用或离职。'], assistants: [], items: [] })
  const wrapper = await render()
  expect(wrapper.text()).toContain('负责人已停用或离职')
})

it('列出助手已办的事，没办成的写明原因', async () => {
  vi.mocked(read).mockResolvedValue(listing({
    items: [item({ kind: 'chase', actionable: false, blocked: '没有自动发出：档案里没有填邮箱。' })],
    recent: [{ id: 9, title: '缺料该下单', detail: '已生成采购草稿 PO3', link: '/purchases', handled_at: '2026-12-22T08:00:00+08:00' }],
  }))
  const wrapper = await render()
  expect(wrapper.text()).toContain('没有填邮箱')
  expect(wrapper.get('.agent-recent').text()).toContain('已生成采购草稿 PO3')
})

it('展示优先跟进的分组和实际条数，查看时不提交办理', async () => {
  vi.mocked(read).mockResolvedValue(listing({
    focus: { ai: true, rows: [{ label: '发票关联复核', groups: 1, documents: 151, reason: '核对原始单据', link: '/finance' }] },
    items: [item({ documents: 151 })],
  }))
  const wrapper = await render()
  expect(wrapper.text()).toContain('AI 建议先处理')
  expect(wrapper.text()).toContain('1 组（151 条）')
  expect(wrapper.text()).toContain('本组 151 条')
  expect(write).not.toHaveBeenCalled()
})
