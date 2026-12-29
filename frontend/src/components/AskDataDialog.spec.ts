import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import { user } from '../session'
import AskDataDialog from './AskDataDialog.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
beforeEach(() => { vi.resetAllMocks(); user.value = { id: 1, roles: ['finance'] } })
const open = async (ready: boolean) => {
  vi.mocked(read).mockResolvedValue({ ai: { ready }, datasets: [{ label: '采购单', about: '每张一行' }] })
  const wrapper = mount(AskDataDialog, { global: { plugins: [ElementPlus], stubs: { teleport: true, 'router-link': true } } })
  await flushPromises()
  return wrapper
}

it('没有启用 AI 时说明找谁启用', async () => {
  const wrapper = await open(false)
  expect(wrapper.text()).toContain('请联系管理员')
  expect(wrapper.find('form').exists()).toBe(false)
})

it('结果和查询条件一起显示，接着问时带上一次的条件', async () => {
  const wrapper = await open(true)
  const plan = { question: 'q', query: {} }
  const answer = { answered: true, title: '采购金额', dataset: '采购单', conditions: ['状态等于待收货'], matched: 3, count: 3, plan, notices: [], columns: [{ label: '供应商', kind: 'text' }, { label: '金额', kind: 'm' }], rows: [['甲', '1234.50'], ['乙', null]], totals: [{ label: '金额合计', kind: 'm', value: '1234.50' }] }
  vi.mocked(write).mockResolvedValue(answer)
  const send = async (text: string) => { await wrapper.get('input').setValue(text); await wrapper.get('form').trigger('submit'); await flushPromises() }
  await send('采购了多少')
  expect(wrapper.text()).toContain('状态等于待收货')
  expect(wrapper.text()).toContain('1,234.50')
  expect(wrapper.text()).toContain('只显示前 2 行，共 3 行')
  await send('只看甲的')
  expect(vi.mocked(write).mock.calls[1]![1]).toEqual({ question: '只看甲的', previous: plan })
})

it('可按需点击 AI 提炼异动要点并展示脱敏归因结论', async () => {
  const wrapper = await open(true)
  const plan = { question: '四流缺口', query: { dataset: 'four_flow' } }
  const baseAnswer = {
    answered: true,
    title: '四流缺口',
    dataset: '四流合一进度与缺口',
    conditions: [],
    matched: 2,
    count: 2,
    plan,
    insight: '',
    notices: [],
    columns: [{ label: '项目编号', kind: 'text' }, { label: '四流缺口合计', kind: 'm' }],
    rows: [['A2610', '50000.00']],
    totals: [],
  }
  vi.mocked(write)
    .mockResolvedValueOnce(baseAnswer)
    .mockResolvedValueOnce({ ...baseAnswer, insight: '缺口集中在 A2610，建议优先催收供应商欠票。' })
  await wrapper.get('input').setValue('四流缺口')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  const btn = wrapper.findAll('button').find(b => b.text().includes('AI 提炼异动要点'))
  expect(btn).toBeTruthy()
  await btn!.trigger('click')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[1]![1]).toEqual({ question: '四流缺口', previous: plan, summarize: true })
  expect(wrapper.text()).toContain('建议优先催收供应商欠票')
})
