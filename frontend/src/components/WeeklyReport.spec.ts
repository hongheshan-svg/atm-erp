import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, expect, it, vi } from 'vitest'
import { read, write } from '../api'
import WeeklyReport from './WeeklyReport.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
const report = (ai: object = {}, text = '经营周报\n【欠款】\n· 客户甲：逾期应收 ¥100.00。') => ({
  title: '经营周报', text, ai: { available: false, used: false, provider: '', note: '', ...ai },
})
const writeText = vi.fn()
beforeEach(() => {
  vi.resetAllMocks()
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
  vi.mocked(read).mockResolvedValue(report())
})
async function render(props: Record<string, unknown> = { scope: 'business' }) {
  const wrapper = mount(WeeklyReport, { props: props as any, global: { plugins: [ElementPlus], stubs: { teleport: true } } })
  await wrapper.get('button').trigger('click')
  await flushPromises()
  return wrapper
}
const button = (wrapper: Awaited<ReturnType<typeof render>>, label: string) =>
  wrapper.findAll('button').find(item => item.text() === label)
const text = (wrapper: Awaited<ReturnType<typeof render>>) => wrapper.get('textarea').element.value

it('没开启 AI 时给出可复制的程序稿，不显示润色按钮', async () => {
  const wrapper = await render()
  expect(read).toHaveBeenCalledWith('/business/reports/weekly/', { scope: 'business' })
  expect(text(wrapper)).toContain('客户甲：逾期应收 ¥100.00。')
  expect(button(wrapper, 'AI 润色')).toBeUndefined()
  await button(wrapper, '复制全文')!.trigger('click')
  await flushPromises()
  expect(writeText).toHaveBeenCalledWith(report().text)
  expect(wrapper.text()).toContain('已复制')
})

it('剪贴板不可用时提示手动复制', async () => {
  writeText.mockRejectedValue(new Error('denied'))
  const wrapper = await render()
  await button(wrapper, '复制全文')!.trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('请按复制键或长按复制')
})

it('开启后写明会发给谁，弃用 AI 稿时说明原因', async () => {
  vi.mocked(read).mockResolvedValue(report({ available: true, provider: '甲服务商' }))
  vi.mocked(write).mockResolvedValue(report({ available: true, provider: '甲服务商', note: '对不上，已弃用。' }))
  const wrapper = await render({ scope: 'project', projectId: 7 })
  expect(read).toHaveBeenCalledWith('/business/reports/weekly/', { scope: 'project', project: 7 })
  expect(wrapper.text()).toContain('项目名称、客户名称、金额、日期）发给甲服务商')
  await button(wrapper, 'AI 润色')!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/reports/weekly/', { scope: 'project', project: 7 }, expect.any(String))
  expect(wrapper.text()).toContain('对不上，已弃用。')
})

it('读取失败显示错误', async () => {
  vi.mocked(read).mockRejectedValue({ response: { data: { detail: '没有此操作权限。' } } })
  const wrapper = await render()
  expect(wrapper.get('[role=alert]').text()).toContain('没有此操作权限')
  expect(button(wrapper, '复制全文')!.attributes('disabled')).toBeDefined()
})
